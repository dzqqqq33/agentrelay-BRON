"""Synchronous MCP over UTF-8 stdio, using the same operations as relay's CLI."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import BinaryIO, Callable
from uuid import uuid4

from . import __version__, checkpoint, config, observe, panel, partner, runtime, store, weights
from .server import RUN_ID_RE


MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 4 * MAX_REQUEST
MAX_HEADER = 8192
VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
POST_KINDS = {
    "worker": ("NEED_DECISION", "READY_FOR_REVIEW", "BLOCKED"),
    "reviewer": ("ANSWER", "REVISE", "ACCEPT", "ESCALATE"),
}
ROLES = ("operator", "readonly", *POST_KINDS)


@dataclass(frozen=True)
class Context:
    root: Path
    role: str
    run_id: str | None


@contextmanager
def _state_environment(root: Path):
    # Some core operations resolve configuration again, including in child
    # processes. Pin them for the lifetime of this single-threaded server.
    keys = ("RELAY_HOME", "RELAY_ROOT", "RELAY_PARTNER_ROOT", "RELAY_PANELS_ROOT",
            "RELAY_WORKTREE_ROOT", "RELAY_BENCHMARKS_FILE", "RELAY_PROVIDERS_FILE",
            "RELAY_ROLES_FILE", "RELAY_TMPDIR")
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ.pop(key, None)
        os.environ["RELAY_HOME"] = str(root)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def safe(root: Path, path: Path) -> Path:
    """Check existing components, including the root itself, before core calls."""
    if not path.is_absolute() or not path.is_relative_to(root) or ".." in path.parts:
        raise PermissionError("Path outside state root")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise PermissionError("Symlinks and special files are forbidden")
    return path


def read_text(root: Path, path: Path, limit: int = MAX_RESPONSE) -> str:
    """Walk directory descriptors so renames cannot turn a checked parent into a link."""
    safe(root, path)
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        with os.fdopen(os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise PermissionError("Expected a regular file")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("State file too large")
            return data.decode("utf-8")
    finally:
        os.close(parent)


def obj(properties: dict, required=()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def validate(schema: dict, value, location: str = "arguments") -> None:
    """Enforce the subset of JSON Schema published by the tool registry."""
    if "oneOf" in schema:
        matches = 0
        for choice in schema["oneOf"]:
            try:
                validate(choice, value, location)
            except ValueError:
                continue
            matches += 1
        if matches != 1:
            raise ValueError(f"Invalid {location} variant")
    kind = schema.get("type")
    if kind:
        types = {"object": (dict,), "array": (list,), "string": (str,), "integer": (int,),
                 "number": (int, float), "boolean": (bool,), "null": (type(None),)}
        if type(value) not in types[kind]:
            raise ValueError(f"Expected {kind} at {location}")
    if "enum" in schema and not any(type(value) is type(option) and value == option
                                    for option in schema["enum"]):
        raise ValueError(f"Invalid choice at {location}")
    if kind == "object":
        for key in schema.get("required", ()):
            if key not in value:
                raise ValueError(f"Missing {location}.{key}")
        for key, item in value.items():
            child = schema["properties"].get(key)
            if child is None:
                raise ValueError(f"Unknown field in {location}")
            validate(child, item, f"{location}.{key}")
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_REQUEST):
            raise ValueError(f"Invalid array length at {location}")
        for index, item in enumerate(value):
            validate(schema["items"], item, f"{location}[{index}]")
    elif isinstance(value, str):
        if "\0" in value or not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_REQUEST):
            raise ValueError(f"Invalid string length or NUL at {location}")
        pattern = schema.get("pattern", "")
        match = re.fullmatch if pattern.startswith("^") and pattern.endswith("$") else re.search
        if pattern and not match(pattern, value):
            raise ValueError(f"Invalid format at {location}")
    elif type(value) in (float, int):
        if (isinstance(value, float) and not math.isfinite(value)
                or value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf)):
            raise ValueError(f"Invalid number at {location}")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict
    scope: str
    write: bool
    roles: tuple[str, ...]
    handler: Callable[[Context, dict], dict]


TOOLS: dict[str, ToolSpec] = {}


def tool(name, description, schema, *, scope="run", write=False):
    def register(handler):
        roles = ROLES if not write else ("operator",)
        if name == "relay_post":
            roles = ("operator", *POST_KINDS)
        if name in TOOLS or scope not in ("run", "global", "weights"):
            raise ValueError("Invalid tool registration")
        TOOLS[name] = ToolSpec(name, description, schema, scope, write, roles, handler)
        return handler
    return register


def _allowed(ctx: Context, scope: str, run_id=None, spec: ToolSpec | None = None) -> bool:
    if ctx.run_id and (scope == "global" or run_id not in (None, ctx.run_id)):
        return False
    return spec is None or ctx.role in spec.roles


def _describe(spec: ToolSpec) -> dict:
    return {"name": spec.name, "description": spec.description, "inputSchema": spec.schema,
            "annotations": {"readOnlyHint": not spec.write, "destructiveHint": spec.write}}


_PRIVATE = re.compile(
    r"(?i)(?:^|_)(?:env|environ|environment|credentials?|password|passwd|secret|token|"
    r"api_?key|private_key|authorization|cookie|argv|args|cmd|command|cwd|path|"
    r"repo|worktree|session_id)(?:_|$)"
)
_ASSIGNMENT = re.compile(
    r"""(?i)\b(?:[\w-]{0,100}(?:token|secret|password|passwd|api[_-]?key|private_key)|"""
    r"""authorization|cookie)["']?\s*[:=]\s*(?:bearer\s+)?(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)"""
)
_CREDENTIAL = re.compile(r"(?i)\bbearer\s+\S+|(?<=://)[^\s/@]+@|-----BEGIN [^-]*PRIVATE KEY-----.*?"
                         r"(?:-----END [^-]*PRIVATE KEY-----|\Z)", re.DOTALL)
_PATH = re.compile(r"""(?<![\w:/])/(?!/)[^\s,'"]+""")


def _secret_values() -> tuple[str, ...]:
    return tuple(value for key, value in os.environ.items()
                 if len(value) >= 6 and (config.SECRET_ENV_RE.search(key)
                                         or key.lower().endswith(("_token", "_key", "_password", "_secret"))))


def _clean(text: str, secrets=None) -> str:
    text = config.redact_secrets(text)
    text = _CREDENTIAL.sub("[REDACTED]", text)
    text = _ASSIGNMENT.sub("[REDACTED]", text)
    for secret in _secret_values() if secrets is None else secrets:
        text = text.replace(secret, "[REDACTED]")
    return text


def redact(data):
    secrets = _secret_values()

    def visit(item):
        if isinstance(item, dict):
            return {_clean(str(k), secrets): visit(v) for k, v in item.items()
                    if k != "config" and not _PRIVATE.search(str(k))}
        if isinstance(item, (list, tuple)):
            return [visit(v) for v in item]
        if isinstance(item, str):
            return _clean(item, secrets)
        return item
    return visit(data)


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _tool_result(ctx: Context, spec: ToolSpec, args) -> dict:
    failed = False
    try:
        if not _allowed(ctx, spec.scope, spec=spec):
            raise PermissionError("Tool not available in this context")
        validate(spec.schema, args)
        if not _allowed(ctx, spec.scope, args.get("run_id"), spec):
            raise PermissionError("Run outside server scope")
        if spec.write and ctx.role in POST_KINDS:
            if args.get("actor") != ctx.role or args.get("kind") not in POST_KINDS[ctx.role]:
                raise PermissionError("Event not authorized for this role")
        result = redact(spec.handler(ctx, args))
    except Exception as exc:
        failed = True
        message = "Relay operation failed"
        if isinstance(exc, (ValueError, PermissionError)) and not getattr(exc, "errno", None):
            message = _PATH.sub("[path]", _clean(str(exc)))[:1024] or message
        result = {"error": message}
    return {"isError": failed, "structuredContent": result,
            "content": [{"type": "text", "text": _json(result)}]}


def _resource_allowed(ctx: Context, uri: str) -> bool:
    if uri == "relay://runs":
        return _allowed(ctx, "run")
    if uri.startswith("relay://runs/"):
        run_id = uri.split("/")[3]
        return bool(RUN_ID_RE.fullmatch(run_id)) and _allowed(ctx, "run", run_id)
    return _allowed(ctx, "global")


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": _clean(message)}}


class _MethodNotFound(Exception):
    pass


class Session:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.phase = "new"

    def dispatch(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or "result" in request or "error" in request
                or "id" in request and type(request["id"]) not in (int, str)):
            return _error(None, -32600, "Invalid request")
        method = request["method"]
        params = request.get("params", {})
        valid_params = isinstance(params, dict) and isinstance(params.get("_meta", {}), dict)
        if "id" not in request:
            if method == "notifications/initialized" and self.phase == "starting" and valid_params:
                self.phase = "ready"
            return None
        rid = request["id"]
        if isinstance(rid, str):
            rid = _clean(rid)
        if not valid_params:
            return _error(rid, -32602, "Invalid params")
        try:
            return {"jsonrpc": "2.0", "id": rid, "result": self._request(method, params)}
        except _MethodNotFound:
            return _error(rid, -32601, "Method not found")
        except (ValueError, PermissionError, FileNotFoundError, NotADirectoryError):
            return _error(rid, -32602, "Invalid params or unavailable resource")
        except Exception:
            return _error(rid, -32603, "Internal error")

    def _request(self, method: str, params: dict) -> dict:
        ctx = self.ctx
        if method == "ping":
            return {}
        if method == "initialize":
            version = params.get("protocolVersion")
            client = params.get("clientInfo")
            if (self.phase != "new" or not isinstance(version, str) or not version
                    or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(client, dict)
                    or not all(isinstance(client.get(k), str) for k in ("name", "version"))):
                raise ValueError
            self.phase = "starting"
            return {"protocolVersion": version if version in VERSIONS else VERSIONS[-1],
                    "serverInfo": {"name": "agent-relay", "version": __version__},
                    "capabilities": {"tools": {"listChanged": False},
                                     "resources": {"listChanged": False, "subscribe": False}}}
        if method not in ("tools/list", "tools/call", "resources/list", "resources/read"):
            raise _MethodNotFound
        if self.phase != "ready" or "cursor" in params:
            raise ValueError
        if method == "tools/list":
            return {"tools": [_describe(t) for t in TOOLS.values() if _allowed(ctx, t.scope, spec=t)]}
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                raise ValueError
            return _tool_result(ctx, TOOLS[name], params.get("arguments", {}))
        if method == "resources/list":
            return {"resources": redact([r for r in resource_list(ctx) if _resource_allowed(ctx, r["uri"])])}
        uri = params.get("uri")
        if not isinstance(uri, str) or not _resource_allowed(ctx, uri):
            raise ValueError
        text = resource_read(ctx, uri)
        return {"contents": [{"uri": _clean(uri), "text": _clean(text)}]}


def _frames(stream: BinaryIO):
    """Yield (header mode, payload). A missing payload signals a terminal framing error."""
    while True:
        line = stream.readline(MAX_HEADER + 1)
        if not line:
            return
        framed = line[:14].lower() == b"content-length"
        if not framed:
            if len(line) > MAX_HEADER and not line.endswith(b"\n"):
                line += stream.readline(MAX_REQUEST + 1 - len(line))
            if len(line) > MAX_REQUEST:
                yield False, None
                return
            yield False, line
            continue
        header_size = len(line)
        key, _, raw = line.partition(b":")
        raw = raw.strip()
        if (key.lower() != b"content-length" or not raw.isdigit() or len(raw) > 10
                or int(raw) > MAX_REQUEST or header_size > MAX_HEADER):
            yield True, None
            return
        while True:
            line = stream.readline(MAX_HEADER + 1 - header_size)
            header_size += len(line)
            if not line or header_size > MAX_HEADER:
                yield True, None
                return
            if line in (b"\r\n", b"\n"):
                break
            name, separator, _ = line.partition(b":")
            if (not separator or not re.fullmatch(rb"[A-Za-z0-9-]+", name)
                    or name.lower() == b"content-length" or not line.isascii()):
                yield True, None
                return
        size = int(raw)
        payload = bytearray()
        while len(payload) < size:
            chunk = stream.read(size - len(payload))
            if not chunk:
                yield True, None
                return
            payload.extend(chunk)
        yield True, payload


def _reject_constant(value):
    raise ValueError("Invalid JSON number")


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return fields


def _message(session: Session, payload):
    if payload is None:
        return _error(None, -32700, "Invalid frame")
    try:
        request = json.loads(payload.decode("utf-8"), parse_constant=_reject_constant,
                             object_pairs_hook=_unique_fields)
        # Reject isolated surrogates and numbers which overflowed during decoding.
        _json(request).encode("utf-8")
    except (ValueError, RecursionError):
        return _error(None, -32700, "Parse error")
    return session.dispatch(request)


def _loop(ctx: Context, reader: BinaryIO, writer: BinaryIO):
    session = Session(ctx)
    for framed, payload in _frames(reader):
        try:
            response = _message(session, payload)
            if response is None:
                continue
            body = _json(response).encode("utf-8")
            if len(body) > MAX_RESPONSE:
                body = _json(_error(response["id"], -32603, "Response too large")).encode("utf-8")
        except Exception:
            body = _json(_error(None, -32603, "Internal error")).encode("utf-8")
        if framed:
            writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
            writer.write(body)
        else:
            writer.write(body + b"\n")
        writer.flush()


@contextmanager
def _protocol_output(writer):
    # Keep the protocol descriptor private, including across subprocess launches.
    with open(os.devnull, "w") as sink:
        if writer is not None:
            with redirect_stdout(sink), redirect_stderr(sink):
                yield writer
            return
        sys.stdout.flush()
        sys.stderr.flush()
        with os.fdopen(os.dup(1), "wb") as output, os.fdopen(os.dup(2), "wb") as errors:
            try:
                os.dup2(sink.fileno(), 1)
                os.dup2(sink.fileno(), 2)
                with redirect_stdout(sink), redirect_stderr(sink):
                    yield output
            finally:
                os.dup2(output.fileno(), 1)
                os.dup2(errors.fileno(), 2)


def serve(stdin: BinaryIO | None = None, stdout: BinaryIO | None = None, *,
          state_root: Path | None = None, role: str = "operator", run_id: str | None = None,
          readonly: bool = False) -> int:
    """Serve one session until EOF. Use binary streams for embedded tests."""
    try:
        if role not in ROLES or run_id is not None and not RUN_ID_RE.fullmatch(run_id):
            raise ValueError
        raw = state_root or os.environ.get("RELAY_HOME") or Path.home() / ".agent-relay"
        root = Path(raw).expanduser().absolute()
        safe(root, root)
        if root.exists() and not root.is_dir():
            raise ValueError
        ctx = Context(root, "readonly" if readonly else role, run_id)
        with _state_environment(root), _protocol_output(stdout) as writer:
            _loop(ctx, stdin if stdin is not None else sys.stdin.buffer, writer)
        return 0
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except Exception:
        print(config.redact_secrets("MCP server configuration or I/O error"), file=sys.stderr)
        return 1


# Tool and resource adapters


def _string(limit=12000, pattern=r"\S"):
    return dict(type="string", minLength=1, maxLength=limit, pattern=pattern)


def _enum(*values):
    return dict(type="string", enum=list(values))


def _array(items, maximum=100, minimum=0):
    return dict(type="array", items=items, minItems=minimum, maxItems=maximum)


_BOOL = {"type": "boolean"}
_TEXT = _string()
_ID = _string(256, r"^[A-Za-z0-9_@-][A-Za-z0-9_.@:-]*$")
_PID = _string(128, r"^[a-zA-Z0-9._-]+$")
_UUID = _string(36, RUN_ID_RE.pattern.replace("a-f", "a-fA-F"))
_SHA = _string(64, r"^[0-9a-fA-F]{7,64}$")
_REV = dict(type="integer", minimum=1, maximum=2**53 - 1)
_RUN = {"run_id": _UUID}
_PANEL = {"panel_id": _PID}


def _fields(data, names):
    """Only project named scalar fields. Never copy an unknown nested record."""
    return {k: data[k] for k in names.split() if k in data
            and (data[k] is None or isinstance(data[k], (str, bool, int, float)))}


def _check_id(value):
    if not isinstance(value, str) or not re.fullmatch(_ID["pattern"], value) or len(value) > 256:
        raise ValueError("Invalid identifier")
    return value


def _run_dir(ctx, rid):
    if not RUN_ID_RE.fullmatch(rid):
        raise ValueError("Invalid run ID")
    if ctx.run_id and rid != ctx.run_id:
        raise PermissionError("Run outside session scope")
    return safe(ctx.root, ctx.root / "runs" / rid)


def _checked_ref(ctx, actual, expected):
    if actual != str(expected):
        raise PermissionError("Unexpected stored path")
    return safe(ctx.root, expected)


def _workspace_path(value):
    # Registered workspaces can be outside relay home. No caller-supplied paths here.
    path = Path(value)
    if not path.is_absolute() or path == Path(path.anchor):
        raise PermissionError("Invalid workspace")
    return safe(Path(path.anchor), path)


def _read_run(ctx, rid, *, closing=False):
    run = _run_dir(ctx, rid)
    state = json.loads(read_text(ctx.root, run / "state.json"))
    if state["id"] != rid:
        raise PermissionError("Mismatched run")
    store._normalize_steering(state)
    for name in (".lock", "board.md", "checkpoints", "attempts", "helpers",
                 "candidate_verifications", "verifications"):
        safe(ctx.root, run / name)
    for cp in state.get("checkpoints", ()):
        rev = str(cp["rev"])
        if not re.fullmatch(r"(manual-)?[0-9]+", rev):
            raise ValueError("Invalid checkpoint revision")
        review = _checked_ref(ctx, cp["review"], run / "checkpoints" / f"rev_{rev}" / "review")
        for name in _DIFF_FILES.values():
            safe(ctx.root, review / name)
    for attempt in state.get("attempts", ()):
        directory = run / "attempts" / _check_id(attempt["attempt_id"])
        _checked_ref(ctx, attempt["attempt_dir"], directory)
        for name in ("receipt.json", "events.jsonl", "stderr.log"):
            safe(ctx.root, directory / name)
    for group in ("verifications", "candidate_verifications"):
        for record in state.get(group, ()):
            if record.get("log_path"):
                log = Path(record["log_path"])
                if log.parent.parent != run / group or log.name != "verify.log":
                    raise PermissionError("Unexpected verification path")
                safe(ctx.root, log)
    ws = state.get("workspace") or {}
    if ws.get("mode") == "git":
        _workspace_path(ws["repo"])
        if _workspace_path(ws["worktree_path"]).name != rid:
            raise PermissionError("Wrong worktree for run")
        _workspace_path(ws["git_dir"])
    elif ws.get("mode") == "files":
        _workspace_path(ws["root"])
    for name, helper in state.get("helpers", {}).items():
        directory = run / "helpers" / _check_id(name)
        _checked_ref(ctx, helper["helper_dir"], directory)
        for key, filename in (("report_path", "report.md"), ("patch_path", "changes.patch")):
            if helper.get(key):
                _checked_ref(ctx, helper[key], directory / filename)
        if helper.get("worktree_path"):
            hid = _check_id(helper["helper_id"])
            wt = _workspace_path(helper["worktree_path"])
            if wt.name != f"{rid}_h_{hid[:8]}":
                raise PermissionError("Wrong helper worktree for run")
    pm = state.get("partner")
    if closing and pm and pm.get("owner_id"):
        if pm.get("partner_root"):
            _checked_ref(ctx, pm["partner_root"], ctx.root)
        _partner_snapshot(ctx, pm["owner_id"], pm.get("slot") or partner.DEFAULT_SLOT, missing_ok=True)
    return run, state


def _run_summary(info):
    result = _fields(info, "id worker reviewer next revision last_kind last_actor last_time used limit brief "
                     "helper_count running_helpers pending_steering_count unresolved_steering_count pending_verify_count")
    result["run_id"] = result["id"]
    result["workspace"] = _fields(info.get("workspace") or {},
                                  "mode lifecycle base_commit current accepted_sha landed_commit sync_status")
    return result


def _ids(ctx, kind, filename):
    base = safe(ctx.root, ctx.root / kind)
    if ctx.run_id:
        if kind != "runs":
            raise PermissionError("Run-scoped session")
        ids = [ctx.run_id]
    else:
        ids = sorted(p.name for p in base.iterdir()) if base.is_dir() else []
    for key in ids:
        if kind == "runs" and not RUN_ID_RE.fullmatch(key):
            continue
        if kind == "panels" and not re.fullmatch(_PID["pattern"], key):
            continue
        if safe(ctx.root, base / key / filename).is_file():
            yield key


@tool("relay_list_runs", "List visible runs, optionally including inactive runs.",
      obj({"include_all": _BOOL}))
def _list_runs(ctx, args):
    runs = []
    for rid in _ids(ctx, "runs", "state.json"):
        run, _ = _read_run(ctx, rid)
        info = _run_summary(observe.run_summary_light(run))
        if info["id"] != rid:
            raise PermissionError("Mismatched run")
        active = info["workspace"].get("lifecycle") in ("active", "accepted", "stopped")
        if active or info["next"] != "closed" or args.get("include_all"):
            runs.append(info)
    return {"runs": sorted(runs, key=lambda r: r["last_time"], reverse=True)}


def _event(event):
    result = _fields(event, "seq time actor kind body checkpoint_rev checkpoint_sha accepted_sha")
    if "steer_dispositions" in event:
        result["steer_dispositions"] = [_steering(s) for s in event["steer_dispositions"]]
    return result


def _steering(item):
    names = "id disposition evidence reason disposed_by delivery_seq checkpoint_sha"
    result = _fields(item, names + " time actor body status delivered_at delivered_gate_seq addressed_at_seq")
    if item.get("confirmation"):
        result["confirmation"] = _fields(item["confirmation"], names)
    return result


def _verification(v):
    return _fields(v, "verify_id delivery_seq checkpoint_sha policy status outcome exit_code "
                   "approved_by approved_at created_at finished_at waived_reason")


def _locked_checkpoint(state):
    # Mirror observe.run_status on this single snapshot. Its live event enrichment
    # can consult provider session files outside relay home, even on read-only calls.
    delivery = store.latest_delivery_event(state) or {}
    locked = (state.get("workspace") or {}).get("accepted_sha") or delivery.get("checkpoint_sha")
    checkpoints = state.get("checkpoints", [])
    if locked:
        return locked, next((cp for cp in reversed(checkpoints) if cp.get("commit") == locked), None)
    return None, checkpoints[-1] if checkpoints else None


@tool("relay_get_status", "Inspect the current turn, recent board events, steering and verification gates.",
      obj({**_RUN, "tail": dict(type="integer", minimum=0, maximum=100)}, ("run_id",)))
def _status(ctx, args):
    _, state = _read_run(ctx, args["run_id"])
    tail = args.get("tail", 10)
    result = _run_summary(state)
    locked, cp = _locked_checkpoint(state)
    latest = state["events"][-1]
    config_info = state.get("verify_config") or {}
    attempt = (state.get("attempts") or [{}])[-1]
    unresolved = store.unresolved_steering(state)
    result.update(revision=latest["seq"], last_seq=latest["seq"], last_kind=latest["kind"],
                  last_actor=latest["actor"], last_time=latest["time"], locked_sha=locked,
                  brief=state["events"][0]["body"][:80],
                  latest_checkpoint=_fields(cp or {}, "rev commit created_at"),
                  latest_attempt=_fields(attempt, "status started_at finished_at exit_code provider"),
                  events=[_event(e) for e in state["events"][-tail:]] if tail else [],
                  steering=[_steering(s) for s in state.get("steering", [])],
                  pending_steering_count=len(store.pending_steering(state)),
                  unresolved_steering_count=len(unresolved),
                  unresolved_steering_ids=[item["id"] for item in unresolved],
                  verification_policy=config_info.get("policy", "off"),
                  verification_timeout_sec=config_info.get("timeout_sec"),
                  verifications=[_verification(v) for v in state.get("verifications", [])])
    return result


_DIFF_FILES = {"full": "changes.patch", "incremental": "incremental.patch", "review": "REVIEW.md"}


@tool("relay_get_diff", "Read a full or incremental patch or review notes for the locked checkpoint.",
      obj({**_RUN, "mode": _enum(*_DIFF_FILES)}, ("run_id",)))
def _diff(ctx, args):
    run, state = _read_run(ctx, args["run_id"])
    _, cp = _locked_checkpoint(state)
    if not cp:
        raise ValueError("No matching checkpoint")
    mode = args.get("mode", "full")
    review = _checked_ref(ctx, cp["review"], run / "checkpoints" / f"rev_{cp['rev']}" / "review")
    text = read_text(ctx.root, review / _DIFF_FILES[mode], limit=512 * 1024)
    return dict(mode=mode, diff=text, checkpoint_sha=cp.get("commit"), rev=cp["rev"])


def _request(ctx, operation, args):
    key = args.get("request_id")
    if key:
        return f"mcp:{operation}:{ctx.role}:{args.get('actor', 'user')}:{key}"
    return None


_STEER_ID = _string(64, r"^st-[1-9][0-9]*$")
_DISPOSITION = {"oneOf": [
    obj(dict(id=_STEER_ID, disposition=_enum("adopted"), evidence=_TEXT), ("id", "disposition", "evidence")),
    obj(dict(id=_STEER_ID, disposition=_enum("rejected", "deferred", "confirmed", "waived"), reason=_TEXT),
        ("id", "disposition", "reason")),
]}


@tool("relay_post", "Post a turn at the observed revision. Delivery captures a checkpoint; ACCEPT closes the run.",
      obj(dict(**_RUN, actor=_enum("worker", "reviewer", "user"), at=_REV, kind=_enum(*store.ACTIONS),
               body=_TEXT, red=_BOOL, expected_sha=_SHA, steer_dispositions=_array(_DISPOSITION), request_id=_ID),
          ("run_id", "actor", "at", "kind", "body")), write=True)
def _post(ctx, args):
    run, _ = _read_run(ctx, args["run_id"], closing=args["kind"] in ("ACCEPT", "STOP"))
    if args["kind"] == "READY_FOR_REVIEW":
        safe(ctx.root, run / "checkpoints" / f"rev_{args['at'] + 1}")
    params = dict(args, request_id=_request(ctx, "post", args))
    del params["run_id"]
    res = store.post_event(run, **params)
    return dict(next=res["next"], event=_event(res["event"]))


@tool("relay_steer", "Queue user guidance and optionally resume a paused run.",
      obj(dict(**_RUN, body=_TEXT, resume=_BOOL, expected_revision=_REV, request_id=_ID),
          ("run_id", "body")), write=True)
def _steer(ctx, args):
    run, _ = _read_run(ctx, args["run_id"])
    res = store.steer_add(run, args["body"], resume=args.get("resume", False),
                          expected_revision=args.get("expected_revision"), request_id=_request(ctx, "steer", args))
    return dict(_fields(res, "next revision pending_count resumed"), steering=_steering(res["steering"]))


@tool("relay_steer_clear", "Cancel a queued note by ID or clear all queued notes.",
      obj(dict(**_RUN, target=_string(64, r"^(all|st-[1-9][0-9]*)$"), request_id=_ID),
          ("run_id", "target")), write=True)
def _steer_clear(ctx, args):
    run, _ = _read_run(ctx, args["run_id"])
    res = store.steer_clear(run, args["target"], request_id=_request(ctx, "steer_clear", args))
    return dict(cleared=res["cleared"], pending_count=res["pending_count"])


@tool("relay_cancel", "Pause or stop dispatch and terminate running local attempts and helpers.",
      obj(dict(**_RUN, action=_enum("PAUSE", "STOP"), reason=_TEXT), ("run_id",)), write=True)
def _cancel(ctx, args):
    action = args.get("action", "PAUSE")
    run, _ = _read_run(ctx, args["run_id"], closing=action == "STOP")
    res = store.cancel_run(run, action=action, body=args.get("reason", "Cancelled by user"))
    result = _fields(res, "action hard_kill transitioned next revision note")
    for key in ("cancelled", "cancelled_helpers"):
        result[key] = [_fields(item, "id terminated status") for item in res[key]]
    return result


_VERIFY = dict(**_RUN, verify_id=_string(64, r"^v-[1-9][0-9]*$"), sha=_SHA)


@tool("relay_verify_approve", "Authorize the registered verification on the given delivery SHA.",
      obj(_VERIFY, _VERIFY), write=True)
def _approve(ctx, args):
    run, _ = _read_run(ctx, args["run_id"])
    res = store.verify_approve(run, args["verify_id"], expected_sha=args["sha"], approver=f"mcp:{ctx.role}")
    return dict(verification=_verification(res["verification"]), changed=res["changed"])


@tool("relay_verify_waive", "Waive the verification gate for a specific SHA with an audit reason.",
      obj(dict(**_VERIFY, reason=_string(2000)), (*_VERIFY, "reason")), write=True)
def _waive(ctx, args):
    run, _ = _read_run(ctx, args["run_id"])
    res = store.verify_waive(run, args["verify_id"], expected_sha=args["sha"],
                             reason=args["reason"], approver=f"mcp:{ctx.role}")
    return dict(verification=_verification(res["verification"]))


@tool("relay_verify_run", "Execute a queued verification outside the lock. Inspect executed and status.",
      obj(_VERIFY, ("run_id", "verify_id")), write=True)
def _verify(ctx, args):
    run, _ = _read_run(ctx, args["run_id"])
    record = runtime.run_verification(run, args["verify_id"], expected_sha=args.get("sha"), report_execution=True)
    return dict(executed=record["executed"], status=record["status"], verification=_verification(record))


@tool("relay_land", "Apply an accepted delivery to its repository, optionally commit or clean. "
      "Only the registered verification command may be supplied.",
      obj(dict(**_RUN, commit_msg=_TEXT, dry_run=_BOOL, clean=_BOOL, retry_sync=_BOOL, verify_cmd=_TEXT,
               approve_reverify=_BOOL, skip_reverify=_BOOL, skip_reverify_reason=_string(2000)),
          ("run_id",)), write=True)
def _land(ctx, args):
    run, state = _read_run(ctx, args["run_id"])
    if args.get("skip_reverify") and not args.get("skip_reverify_reason"):
        raise ValueError("Skipping candidate verification requires a reason")
    if "verify_cmd" in args and args["verify_cmd"] != (state.get("verify_config") or {}).get("cmd"):
        raise PermissionError("Only the registered verification command is allowed")
    params = args.copy()
    del params["run_id"]
    params["do_clean"] = params.pop("clean", False)
    res = checkpoint.land(run, **params)
    return dict(_fields(res, "branch checkpoint_rev accepted_sha dry_run committed commit_sha synced cleaned "
                        "recovered candidate_tree_sha candidate_attempt_id skip_reverify landed_commit"),
                files=res.get("files", []))


_PARTNER = dict(owner_id=_ID, slot=_ID)
_BACKFLOW = dict(**_PARTNER, note_id=_string(64, r"^bf-[1-9][0-9]*$"), batch_id=_UUID, actor=_ID, reason=_TEXT)
_RECEIPT = ("owner_id", "note_id", "batch_id", "actor")


def _partner_paths(ctx, owner, slot):
    partner._validate_owner_id(_check_id(owner))
    partner._validate_slot(_check_id(slot))
    base = safe(ctx.root, ctx.root / "partners")
    # Check the lexical path first: partner_path resolves the filename.
    safe(ctx.root, base / partner._lock_name(owner, slot))
    return safe(ctx.root, base / partner.partner_filename(owner, slot))


def _partner_snapshot(ctx, owner, slot, *, missing_ok=False):
    path = _partner_paths(ctx, owner, slot)
    if missing_ok and not path.exists():
        return None
    rec = partner.partner_snapshot(json.loads(read_text(ctx.root, path)), owner, slot=slot)
    # _read_record on writes can refresh a batch from the active board.
    active = rec.get("active_relay_run")
    if active and rec.get("active_backflow_batch"):
        rid = Path(active).name
        run = _run_dir(ctx, rid)
        if active not in (rid, str(run)):
            raise PermissionError("Invalid active relay reference")
        board = safe(ctx.root, run / "state.json")
        if active == rid and not board.is_file():
            raise PermissionError("Missing active relay")
    return rec


def _note(note):
    result = _fields(note, "id summary status time batch_id attempt delivered_at disposition "
                     "actor evidence reason resolved_at resolved_sha")
    for key in ("delivered_run", "resolved_run", "relay_run"):
        if note.get(key) and RUN_ID_RE.fullmatch(Path(note[key]).name):
            result[key] = Path(note[key]).name
    return result


def _partner_view(ctx, owner, slot):
    rec = _partner_snapshot(ctx, owner, slot)
    return dict(_fields(rec, "owner_id slot provider updated_at"),
                busy=bool(rec.get("active_relay_run") or rec.get("active_task")),
                pending_backflow=[_note(n) for n in rec["pending_backflow"]],
                delivered_backflow=[_note(n) for n in rec["delivered_backflow"]])


@tool("relay_partner_show", "Read stored partner snapshots without migration or runtime refresh.",
      obj(dict(**_PARTNER, all_slots=_BOOL), ("owner_id",)), scope="global")
def _partner_show(ctx, args):
    owner = _check_id(args["owner_id"])
    if not args.get("all_slots"):
        return _partner_view(ctx, owner, args.get("slot", partner.DEFAULT_SLOT))
    if "slot" in args:
        raise ValueError("Select slot or all_slots")
    base = safe(ctx.root, ctx.root / "partners")
    prefix = partner.safe_owner_id(owner)
    slots = []
    for path in sorted(base.glob(f"{prefix}*.json")):
        raw = json.loads(read_text(ctx.root, path))
        slot = raw.get("slot", partner.DEFAULT_SLOT)
        if path != _partner_paths(ctx, owner, slot):
            raise ValueError("Mismatched partner slot")
        slots.append(_partner_view(ctx, owner, slot))
    return dict(owner_id=owner, slots=slots)


@tool("relay_partner_backflow_list", "List pending and delivered notes from the saved snapshot.",
      obj(_PARTNER, ("owner_id",)), scope="global")
def _backflow_list(ctx, args):
    return _partner_view(ctx, args["owner_id"], args.get("slot", partner.DEFAULT_SLOT))


def _receipt_args(ctx, args):
    params = args.copy()
    rec = _partner_snapshot(ctx, args["owner_id"], args.get("slot", partner.DEFAULT_SLOT))
    _check_id(args["actor"])
    if "resolved_run" in args:
        _read_run(ctx, args["resolved_run"])
    if "delivered_run" in args:
        rid = args["delivered_run"]
        run, _ = _read_run(ctx, rid)
        # Core compares the exact persisted reference (absolute path or ID).
        for note in rec["pending_backflow"] + rec["delivered_backflow"]:
            receipt = (note.get("history") or [note])[-1] if note["status"] == "pending" else note
            if note["id"] == args["note_id"] and receipt.get("delivered_run") == str(run):
                params["delivered_run"] = str(run)
    return params


@tool("relay_partner_backflow_resolve", "Record a disposition with adoption evidence or a reason.",
      obj(dict(**_BACKFLOW, disposition=_enum(*partner.DISPOSITIONS), evidence=_TEXT,
               resolved_run=_UUID, resolved_sha=_SHA), (*_RECEIPT, "disposition")), scope="global", write=True)
def _resolve(ctx, args):
    return _note(partner.resolve_backflow(ctx.root, **_receipt_args(ctx, args)))


@tool("relay_partner_backflow_requeue", "Return a delivered note to its pending queue.",
      obj(dict(**_BACKFLOW, delivered_run=_UUID, attempt=_ID), (*_RECEIPT, "reason")), scope="global", write=True)
def _requeue(ctx, args):
    return _note(partner.requeue_backflow(ctx.root, **_receipt_args(ctx, args)))


@tool("relay_weights_categories", "List supported benchmark categories.", obj({}), scope="weights")
def _categories(ctx, args):
    safe(ctx.root, ctx.root / "benchmarks.toml")
    return {"categories": weights.load_benchmarks()["categories"]}


@tool("relay_weights_recommend", "Recommend normalized analyst weights for named models and focus categories.",
      obj(dict(models=_array(_string(256), 50, 1), focus=_string(512)), ("models",)), scope="weights")
def _recommend(ctx, args):
    safe(ctx.root, ctx.root / "benchmarks.toml")
    result = weights.recommend_for_models(args["models"], focus=args.get("focus", "overall"))
    return dict(_fields(result, "focus snapshot_date temperature min_weight max_weight "
                        "lead_role_id lead_model weight_sum"), analysts=result["analysts"],
                categories=result["categories"], unranked_roles=result["unranked_roles"])


def _panel_dir(ctx, pid):
    if ctx.run_id:
        raise PermissionError("Run-scoped session")
    if panel._validate_panel_id(pid) != pid:
        raise ValueError("Noncanonical panel ID")
    directory = safe(ctx.root, ctx.root / "panels" / pid)
    for name in (".lock", "panel.json", "brief.md", "r1", "r2", "arbitration.json",
                 "arbitration.md", "spec.json", "spec.md"):
        safe(ctx.root, directory / name)
    return directory


def _r1_path(ctx, directory, role):
    return safe(ctx.root, directory / "r1" / f"{panel._safe_role_filename(_check_id(role))}.json")


def _read_panel(ctx, pid):
    directory = _panel_dir(ctx, pid)
    state = json.loads(read_text(ctx.root, directory / "panel.json"))
    if state["panel_id"] != pid:
        raise ValueError("Mismatched panel ID")
    _checked_ref(ctx, state["panel_dir"], directory)
    for role, sub in state["r1_submissions"].items():
        _checked_ref(ctx, sub["path"], _r1_path(ctx, directory, role))
    for key in ("arbitration", "spec"):
        if state.get(key):
            for suffix in ("json", "md"):
                _checked_ref(ctx, state[key][f"{key}_{suffix}"], directory / f"{key}.{suffix}")
    return state


def _panel_view(state):
    result = _fields(state, "panel_id status created_at updated_at owner_id focus")
    result["analysts"] = [_fields(a, "role_id provider model weight authority") for a in state["profile"]["analysts"]]
    result["r1_submissions"] = {role: _fields(sub, "role_id approach_id submitted_at")
                                for role, sub in state["r1_submissions"].items()}
    result["arbitration"] = _fields(state.get("arbitration") or {}, "status decision adopted_approach")
    result["spec"] = _fields(state.get("spec") or {}, "digest locked_at adopted_approach decision")
    return result


@tool("relay_list_panels", "List saved panels and their arbitration status.", obj({}), scope="global")
def _panels(ctx, args):
    return {"panels": [_fields(_read_panel(ctx, pid), "panel_id status created_at updated_at")
                       for pid in _ids(ctx, "panels", "panel.json")]}


@tool("relay_get_panel", "Read panel progress and analyst roles.", obj(_PANEL, _PANEL), scope="global")
def _panel(ctx, args):
    return _panel_view(_read_panel(ctx, args["panel_id"]))


@tool("relay_panel_init", "Create a panel with an inline brief, a repository under relay home and trusted roles.",
      obj(dict(**_PANEL, brief=_string(100000), repo=_string(4096), owner_id=_ID, focus=_string(512),
               approach_options=_array(_ID), default_approach_id=_ID), ("brief", "repo")), scope="global", write=True)
def _panel_init(ctx, args):
    params = args.copy()
    pid = params.setdefault("panel_id", f"panel-{uuid4().hex[:10]}")
    _panel_dir(ctx, pid)
    if "owner_id" in params:
        partner._validate_owner_id(_check_id(params["owner_id"]))
    for name in ("roles.toml", "benchmarks.toml", "providers.toml"):
        safe(ctx.root, ctx.root / name)
    repo = params["repo"]
    if re.search(r"[\\%\x00-\x1f\x7f]", repo):
        raise ValueError("Invalid repository path")
    params["repo"] = safe(ctx.root, ctx.root / repo)
    if not params["repo"].is_dir():
        raise ValueError("Repository must be a directory")
    return _panel_view(panel.init_panel(ctx.root, literal_brief=True, **params))


_R1 = obj(dict(approach_id=_string(256), stance_summary=_TEXT, recommended_plan=_array(_TEXT),
               files_to_change=_array(_string(4096)), invariants=_array(_TEXT), risks=_array(_TEXT),
               evidence=_array(obj(dict(claim=_TEXT, type=_enum(*panel.EVIDENCE_TYPES), ref=_TEXT, verified=_BOOL),
                                   ("claim", "type", "ref", "verified"))),
               proposed_verify_cmd={"oneOf": [dict(type="string", maxLength=4096), dict(type="null")]},
               confidence=dict(type="number", minimum=0, maximum=1)), panel.R1_REQUIRED_FIELDS)


@tool("relay_panel_submit_r1", "Save an inline R1 stance. Proposed verification is metadata only.",
      obj(dict(**_PANEL, role_id=_ID, payload=_R1), ("panel_id", "role_id", "payload")), scope="global", write=True)
def _submit(ctx, args):
    state = _read_panel(ctx, args["panel_id"])
    target = _r1_path(ctx, Path(state["panel_dir"]), args["role_id"])
    for analyst in state["profile"]["analysts"]:
        other = analyst["role_id"]
        if other != args["role_id"] and panel._safe_role_filename(other) == target.stem:
            raise ValueError("Overlapping analyst filenames")
    res = panel.submit_r1(ctx.root, allow_verify_proposal=False, **args)
    return _fields(res, "panel_id role_id approach_id submitted_count total_analysts")


@tool("relay_panel_arbitrate", "Arbitrate submitted positions without launching external analysts.",
      obj(_PANEL, _PANEL), scope="global", write=True)
def _arbitrate(ctx, args):
    _read_panel(ctx, args["panel_id"])
    res = panel.arbitrate(ctx.root, args["panel_id"], auto_r2=False)
    return _fields(res, "panel_id status decision adopted_approach")


@tool("relay_panel_lock_spec", "Lock an agreed specification and record analyst backflow.",
      obj(_PANEL, _PANEL), scope="global", write=True)
def _lock_spec(ctx, args):
    state = _read_panel(ctx, args["panel_id"])
    if state.get("owner_id"):
        for analyst in state["profile"]["analysts"]:
            if analyst["provider"] not in ("host", "manual"):
                slot = analyst.get("partner_slot") or analyst["role_id"]
                _partner_snapshot(ctx, state["owner_id"], slot, missing_ok=True)
    res = panel.lock_spec(ctx.root, args["panel_id"])
    return _fields(res, "panel_id status spec_digest adopted_approach decision")


def resource_list(ctx):
    result = []

    def add(key, mime="application/json"):
        result.append(dict(uri=f"relay://{key}", name=key, mimeType=mime))

    add("runs")
    for rid in _ids(ctx, "runs", "state.json"):
        add(f"runs/{rid}/status")
        add(f"runs/{rid}/board", "text/markdown")
    if not ctx.run_id:
        add("panels")
        for pid in _ids(ctx, "panels", "panel.json"):
            add(f"panels/{pid}/state")
            if _read_panel(ctx, pid).get("spec"):
                add(f"panels/{pid}/spec", "text/markdown")
    return result


def resource_read(ctx, uri):
    if not _resource_allowed(ctx, uri):
        raise PermissionError("Resource outside session scope")
    if uri == "relay://runs":
        return _json(redact(_list_runs(ctx, {"include_all": True})))
    if uri == "relay://panels":
        return _json(redact(_panels(ctx, {})))
    match = re.fullmatch(r"relay://runs/([^/]+)/(status|board)", uri)
    if match:
        rid, view = match.groups()
        if view == "status":
            return _json(redact(_status(ctx, {"run_id": rid})))
        _, state = _read_run(ctx, rid)
        # Render the board from a snapshot stripped of session, PID and local path metadata.
        public = {k: state[k] for k in ("id", "next", "used", "limit", "worker", "reviewer", "events",
                                         "steering", "verifications") if k in state}
        return store.board(public)
    match = re.fullmatch(r"relay://panels/([A-Za-z0-9._-]{1,128})/(state|spec)", uri)
    if match:
        pid, view = match.groups()
        state = _read_panel(ctx, pid)
        if view == "state":
            return _json(redact(_panel_view(state)))
        directory = Path(state["panel_dir"])
        _, spec, text = panel.verify_locked_spec(ctx.root, pid, reader=lambda p: read_text(directory, p))
        if spec["panel_id"] != pid or text != panel._render_spec_md(spec):
            raise ValueError("Specification does not match the locked content")
        return panel._render_spec_md(dict(spec, verify_cmd="[withheld]" if spec.get("verify_cmd") else ""))
    raise ValueError("Unknown resource")
