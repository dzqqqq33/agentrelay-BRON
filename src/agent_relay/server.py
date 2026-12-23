"""Pure-stdlib loopback HTTP server (`relay serve [RUN]`) with Host/Origin/token & 409 conflict guards."""
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
from threading import Thread
from urllib.parse import parse_qs, urlparse
import webbrowser

from . import config, debate_control, observe, runtime, store

DEFAULT_PORT = 8765
RUN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
WEB_DIR = Path(__file__).resolve().parent / "web"


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


class RelayServerState:
    def __init__(self, *, root: Path, bound_run: Path | None, writable: bool, host: str, port: int, panel_control: bool = False):
        self.root = root.resolve()
        self.bound_run = bound_run.resolve() if bound_run else None
        self.bound_run_id = self.bound_run.name if self.bound_run else None
        self.writable = bool(writable and self.bound_run is not None)
        self.panel_control = bool(panel_control and writable and not bound_run)
        self.host = host
        self.port = port
        self.fallback_from_port: int | None = None
        self.bootstrap_code = secrets.token_urlsafe(32)
        self.bootstrap_consumed = False
        self.session_token = secrets.token_urlsafe(32)

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}", "127.0.0.1", "localhost"}

    def allowed_origins(self) -> set[str]:
        return {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}

    def resolve_run(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
            raise ValueError("Invalid run ID")
        if self.bound_run_id and run_id != self.bound_run_id:
            raise PermissionError("This server session is scoped to a single run")
        if self.bound_run and run_id == self.bound_run_id:
            return self.bound_run
        return self.root / run_id


def _panels(srv):
    if srv.bound_run:
        return []
    from .mcp_server import read_text

    root = srv.root.parent / "panels"
    if root.is_symlink() or not root.is_dir():
        return []
    rows = []
    for directory in sorted(root.iterdir()):
        pid = directory.name
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", pid):
            continue
        try:
            state = json.loads(read_text(root, directory / "panel.json", 4 * 1024 * 1024))
            if state["panel_id"] != pid:
                continue
            analysts = state["profile"]["analysts"]
            submitted = state.get("r1_submissions", {})
            if not isinstance(analysts, list) or not analysts or not isinstance(submitted, dict):
                continue
            pending = [a for a in analysts if a["role_id"] not in submitted]
            status = state["status"]
            step = {"ready_to_lock": "lock-spec", "spec_locked": "execute",
                    "r2_challenge_required": "challenge-r2", "escalate_to_user": "resolve-escalation"}.get(status)
            if step == "execute" and state.get("execution"):
                step = None
            if status == "collecting_r1":
                step = "arbitrate" if not pending else "run-r1"
                if pending and all(a.get("provider") in ("host", "manual") for a in pending):
                    step = "submit-r1"
            number = state.get("current_round")
            if status == "collecting_round":
                step = "arbitrate"
                if number:
                    entries = state["rounds"].get(str(number), {})
                    waiting = [a for a in analysts if a["role_id"] not in entries]
                    manual = all(a["provider"] in ("host", "manual") for a in waiting)
                    step = "submit-round" if manual else "run-round"
            group = "pipeline" if step == "execute" else "panel"
            hint = f"relay {group} {step} {pid}" if step else None
            if step == "submit-round":
                hint += f" --round {number} --role ROLE --file FILE"
            if step == "submit-r1":
                hint += " --role ROLE --file FILE"
            elif step == "resolve-escalation":
                hint += " --choice {lead,challenger}"
            rows.append(dict(panel_id=pid, status=status, updated_at=state.get("updated_at"), action=step, command=hint,
                             run_id=Path((state.get("execution") or {}).get("run_path") or "").name,
                             r1_total=len(analysts), r1_received=len(analysts) - len(pending)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    return rows


def _panel_detail(srv, pid):
    from . import mcp_server as m, panel, roles

    if srv.bound_run:
        raise PermissionError("Run-scoped session")
    ctx = m.Context(srv.root.parent, "readonly", None)
    st = m._read_panel(ctx, pid)
    directory = ctx.root / "panels" / pid
    prof = roles.WorkflowProfile.from_dict(st["profile"])
    weights = prof.normalized_weights()
    rec = st.get("weight_recommendation") or {}
    source = Path(rec.get("benchmarks_source") or "profile").name
    if rec.get("benchmark_sources"):
        source = ", ".join(rec["benchmark_sources"])
    analysts = [
        dict(role_id=a.role_id, model=a.model, provider=a.provider,
             initial_weight=st.get("initial_weights", weights)[a.role_id],
             effective_weight=weights[a.role_id], source=source,
             unranked=a.role_id in rec.get("unranked_roles", []))
        for a in prof.analysts
    ]
    first = {}
    for role, meta in st["r1_submissions"].items():
        raw = json.loads(m.read_text(ctx.root, m._r1_path(ctx, directory, role)))
        digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
        if meta.get("checked_by") and digest != meta.get("submission_digest"):
            raise ValueError("Checked submission changed")
        item = panel.validate_r1_payload(raw)
        panel._attribute(item["evidence"], role, meta.get("checked_by"))
        first[role] = item

    def text_lists(row, names):
        return {name: [v for v in row[name] if isinstance(v, str)]
                for name in names.split() if isinstance(row.get(name), list)}

    timeline = []
    for n in range(1, prof.arbitration.min_debate_rounds + 1):
        rows = first if n == 1 else st["rounds"].get(str(n), {})
        entries = []
        for role in weights:
            if role in rows:
                row = rows[role]
                evidence = [m._fields(ev, "claim type ref verified submitted_by checked_by")
                            for ev in row.get("evidence", [])]
                entries.append(dict(role_id=role, evidence=evidence,
                                    **m._fields(row, "stance_summary approach_id"),
                                    user_answers={qid: val for qid, val in row.get("user_answers", {}).items()
                                                  if re.fullmatch(r"q[0-9]+", qid) and isinstance(val, str)},
                                    **text_lists(row, "recommended_plan risks challenges responses responding_to unresolved dispositions")))
        timeline.append(dict(round=n, entries=entries))
    arb = {}
    if st.get("arbitration"):
        raw = json.loads(m.read_text(ctx.root, directory / "arbitration.json"))
        arb = m._fields(raw, "decision status adopted_approach rationale")
        arb.update(text_lists(raw, "adopted_plan unresolved"))
        arb["minority_dissent"] = [m._fields(d, "role_id approach_id stance_summary")
                                   for d in raw.get("minority_dissent", [])]
    spec_summary = ""
    if st.get("spec"):
        _, spec, _ = panel.verify_locked_spec(ctx.root, pid, reader=lambda p: m.read_text(directory, p))
        spec_summary = "\n".join(spec["recommended_plan"])[:1500]
    return m.redact(dict(panel_id=pid, status=st["status"], current_round=st.get("current_round"),
                         revision=debate_control.revision(st), paused_from=st.get("paused_from"),
                         parent_panel=st.get("parent_panel"), interventions=st.get("interventions", []),
                         focus=st.get("focus"), snapshot_date=rec.get("snapshot_date"),
                         analysts=analysts, rounds=timeline, arbitration=arb, spec_summary=spec_summary))


def _inbox(srv, panels):
    groups = dict(human=[], review=[], panels=[p for p in panels if p["action"]])
    paths = [srv.bound_run] if srv.bound_run else sorted(srv.root.glob("*"))
    for run in paths:
        if not RUN_ID_RE.fullmatch(run.name) or run.is_symlink() or (run / "state.json").is_symlink():
            continue
        try:
            state = store.load(run)
            ids = [s["id"] for s in store.unresolved_steering(state)]
            sync = (state.get("workspace") or {}).get("sync_status")
            turn = state["next"]
            reasons = []
            if turn == "user":
                reasons.append("user")
            if ids:
                reasons.append("steering")
            if sync == "failed":
                reasons.append("sync_failed")
            if reasons or turn == "reviewer":
                groups["human" if reasons else "review"].append(dict(
                    id=run.name, next=turn, reasons=reasons or ["review"],
                    unresolved_steering_ids=ids, sync_status=sync))
        except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError, RecursionError):
            continue
    return dict(groups, all_panels=panels)


def make_handler(srv_state: RelayServerState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Never log query strings or tokens to stderr
            return

        def _send_bytes(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, payload: dict):
            self._send_bytes(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            return host in srv_state.allowed_hosts()

        def _check_origin_for_write(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip().lower()
            if not origin or origin not in srv_state.allowed_origins():
                return False
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            return ctype == "application/json"

        def _check_token(self) -> bool:
            provided = (self.headers.get("X-Relay-Token") or "").strip()
            return bool(provided) and secrets.compare_digest(provided, srv_state.session_token)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 128 * 1024:
                raise ValueError("Invalid or oversized request body")
            raw = self.rfile.read(length)
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("JSON object required")
            return obj

        def do_GET(self):
            if not self._check_host():
                self._send_json(403, {"error": "Invalid Host header"})
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}

            if path == "/":
                self._send_bytes(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/styles.css":
                self._send_bytes(200, (WEB_DIR / "styles.css").read_bytes(), "text/css; charset=utf-8")
                return
            if path == "/app.js":
                self._send_bytes(200, (WEB_DIR / "app.js").read_bytes(), "application/javascript; charset=utf-8")
                return
            if path == "/preload.js":
                # Standalone browser shim (no-op when outside Antigravity sidecar)
                self._send_bytes(200, b"/* standalone browser mode */\n", "application/javascript; charset=utf-8")
                return
            if path == "/api/meta":
                self._send_json(200, {
                    "ok": True,
                    "standalone": True,
                    "writable": srv_state.writable,
                    "panel_control": srv_state.panel_control,
                    "bound_run_id": srv_state.bound_run_id,
                    "requires_auth": True,
                })
                return

            if not self._check_token():
                self._send_json(401, {"error": "Unauthorized: valid X-Relay-Token required"})
                return

            try:
                if path == "/api/panel":
                    try:
                        detail = _panel_detail(srv_state, qs.get("id", ""))
                    except PermissionError:
                        self._send_json(403, {"error": "Panel access denied"})
                    except (ValueError, KeyError, OSError, TypeError, AttributeError, RecursionError):
                        self._send_json(400, {"error": "Panel unavailable"})
                    else:
                        self._send_json(200, {"ok": True, "panel": detail})
                    return
                if path in ("/api/panels", "/api/inbox"):
                    panels = _panels(srv_state)
                    data = {"panels": panels} if path == "/api/panels" else _inbox(srv_state, panels)
                    self._send_json(200, {"ok": True, **data})
                    return

                if path == "/api/runs":
                    if srv_state.bound_run:
                        data = dict(
                            runs=[observe.run_summary_light(srv_state.bound_run, compute_files=True)],
                            overlaps=[],
                        )
                    else:
                        include_all = qs.get("all") in ("1", "true")
                        data = observe.list_runs(srv_state.root, include_all=include_all)
                    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
                    etag = _hash(raw)
                    if qs.get("etag") == etag:
                        self._send_json(200, {"ok": True, "unchanged": True, "etag": etag})
                        return
                    self._send_json(200, {"ok": True, "unchanged": False, "etag": etag, **data})
                    return

                if path == "/api/run":
                    rp = srv_state.resolve_run(qs.get("id", ""))
                    tail_n = max(5, min(100, int(qs.get("tail", "40"))))
                    detail = observe.run_detail(rp, tail_n=tail_n)
                    raw = json.dumps(detail, ensure_ascii=False, sort_keys=True)
                    etag = _hash(raw)
                    if qs.get("etag") == etag:
                        self._send_json(200, {"ok": True, "unchanged": True, "etag": etag})
                        return
                    self._send_json(200, {"ok": True, "unchanged": False, "etag": etag, "run": detail})
                    return

                self._send_json(404, {"error": "Not found"})
            except PermissionError as exc:
                self._send_json(403, {"error": str(exc)})
            except (ValueError, FileNotFoundError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def do_POST(self):
            if not self._check_host():
                self._send_json(403, {"error": "Invalid Host header"})
                return
            if not self._check_origin_for_write():
                self._send_json(403, {"error": "Forbidden: Origin and Content-Type: application/json required"})
                return
            path = urlparse(self.path).path

            try:
                data = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/auth/exchange":
                code = str(data.get("bootstrap") or "")
                if srv_state.bootstrap_consumed or not secrets.compare_digest(code, srv_state.bootstrap_code):
                    self._send_json(401, {"error": "Invalid or already-consumed bootstrap token"})
                    return
                srv_state.bootstrap_consumed = True
                self._send_json(200, {
                    "ok": True,
                    "token": srv_state.session_token,
                    "writable": srv_state.writable,
                    "panel_control": srv_state.panel_control,
                    "bound_run_id": srv_state.bound_run_id,
                })
                return

            if not self._check_token():
                self._send_json(401, {"error": "Unauthorized"})
                return
            if path == "/api/panel/control":
                if not srv_state.panel_control:
                    self._send_json(403, {"error": "Start relay serve --panel-control to enable panel actions"})
                    return
                try:
                    pid = debate_control.control(srv_state.root.parent, data)
                except store.ConflictError as exc:
                    self._send_json(409, {"error": str(exc)})
                except PermissionError:
                    self._send_json(403, {"error": "Panel access denied"})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except (OSError, KeyError, TypeError, AttributeError, StopIteration, RecursionError):
                    self._send_json(400, {"error": "Panel unavailable"})
                else:
                    self._send_json(200, {"ok": True, "panel_id": pid})
                return
            if not srv_state.writable:
                self._send_json(403, {"error": "Read-only server mode (pass a single RUN without --readonly to enable writes)"})
                return

            req_id = data.get("request_id")
            try:
                rp = srv_state.resolve_run(data.get("id", ""))
                if path == "/api/steer":
                    res = store.steer_add(
                        rp,
                        str(data.get("body") or ""),
                        resume=bool(data.get("resume")),
                        expected_revision=data.get("expected_revision"),
                        request_id=req_id,
                    )
                    self._send_json(200, {"ok": True, "result": res})
                    return

                if path == "/api/steer-clear":
                    target = str(data.get("target") or "all").strip()
                    if not re.match(r"^(all|st-\d+)$", target):
                        raise ValueError("Invalid steering target")
                    res = store.steer_clear(rp, target, request_id=req_id)
                    self._send_json(200, {"ok": True, "result": res})
                    return

                if path == "/api/pause":
                    action = data.get("action", "PAUSE")
                    if action not in ("PAUSE", "STOP"):
                        raise ValueError("Expected PAUSE or STOP")
                    reason = str(data.get("reason") or "Logical pause from web dashboard").strip()
                    # The browser controls dispatch. Process termination requires the CLI.
                    res = store.cancel_run(
                        rp,
                        action=action,
                        body=reason,
                        hard_kill=False,
                        require_attempt=True,
                        expected_attempt_id=data.get("expected_attempt_id"),
                        expected_revision=data.get("expected_revision"),
                        request_id=req_id,
                    )
                    self._send_json(200, {"ok": True, "result": res})
                    return

                if path == "/api/user-reply":
                    at = int(data.get("at"))
                    kind = str(data.get("kind") or "")
                    if kind not in ("ANSWER", "ACCEPT", "STOP"):
                        raise ValueError("Unsupported user reply kind")
                    res = store.post_event(
                        rp,
                        actor="user",
                        at=at,
                        kind=kind,
                        body=str(data.get("body") or ""),
                        expected_sha=data.get("expected_sha"),
                        steer_dispositions=data.get("steer_dispositions"),
                        request_id=req_id,
                    )
                    self._send_json(200, {"ok": True, "result": res})
                    return

                if path == "/api/verify-approve":
                    vid = str(data.get("verify_id") or "")
                    sha = str(data.get("expected_sha") or "")
                    res = store.verify_approve(rp, vid, expected_sha=sha, approver="web_user", request_id=req_id)
                    if res.get("changed") and data.get("run_now", True):
                        Thread(target=runtime.run_verification, args=(rp, vid), daemon=True).start()
                    self._send_json(200, {"ok": True, "result": res})
                    return

                if path == "/api/verify-waive":
                    vid = str(data.get("verify_id") or "")
                    sha = str(data.get("expected_sha") or "")
                    reason = str(data.get("reason") or "")
                    res = store.verify_waive(rp, vid, expected_sha=sha, reason=reason, approver="web_user", request_id=req_id)
                    self._send_json(200, {"ok": True, "result": res})
                    return

                self._send_json(404, {"error": "Not found"})
            except PermissionError as exc:
                self._send_json(403, {"error": str(exc)})
            except store.ConflictError as exc:
                self._send_json(409, {"error": str(exc), "conflict": True, "code": exc.code})
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return Handler


def _has_local_browser_env() -> bool:
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(
        os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("BROWSER")
        or os.environ.get("WSL_DISTRO_NAME")
    )


def _open_local_browser(url: str) -> bool:
    if not _has_local_browser_env():
        return False
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def create_server(
    *,
    root: Path | None = None,
    bound_run: Path | None = None,
    writable: bool = True,
    panel_control: bool = False,
    port: int | None = None,
):
    host = "127.0.0.1"
    eff_root = (root or config.runs_root()).resolve()
    requested_default = port is None
    target_port = DEFAULT_PORT if requested_default else int(port)
    if not (0 <= target_port <= 65535):
        raise ValueError(f"Invalid port {target_port}: expected 0..65535")
    srv_state = RelayServerState(root=eff_root, bound_run=bound_run, writable=writable, panel_control=panel_control, host=host, port=target_port)
    handler_cls = make_handler(srv_state)
    fallback_from: int | None = None
    try:
        httpd = ThreadingHTTPServer((host, target_port), handler_cls)
    except OSError as exc:
        if requested_default and (exc.errno in (errno.EADDRINUSE, errno.EACCES) or exc.errno is None):
            fallback_from = target_port
            httpd = ThreadingHTTPServer((host, 0), handler_cls)
        else:
            raise
    srv_state.port = httpd.server_address[1]
    srv_state.fallback_from_port = fallback_from
    return httpd, srv_state


def serve_forever(
    *,
    root: Path | None = None,
    bound_run: Path | None = None,
    writable: bool = True,
    panel_control: bool = False,
    port: int | None = None,
    open_browser: bool = False,
):
    httpd, srv_state = create_server(root=root, bound_run=bound_run, writable=writable, panel_control=panel_control, port=port)
    mode_label = "WRITABLE (scoped to run)" if srv_state.writable else "READ-ONLY"
    if srv_state.panel_control:
        mode_label = "PANEL CONTROL (runs read-only)"
    url = f"http://127.0.0.1:{srv_state.port}/?bootstrap={srv_state.bootstrap_code}"
    print(f"agent-relay web dashboard [{mode_label}]", flush=True)
    if srv_state.fallback_from_port is not None:
        print(
            f"Port {srv_state.fallback_from_port} is in use; switched to available loopback port {srv_state.port}.",
            flush=True,
        )
    print(f"Local browser (open once): {url}", flush=True)
    print(f"Remote SSH tunnel: ssh -N -L {srv_state.port}:127.0.0.1:{srv_state.port} <host>", flush=True)
    if srv_state.bound_run:
        print(f"Bound run: {srv_state.bound_run}", flush=True)
    else:
        print(f"Overview root: {srv_state.root} (pass a specific RUN path to enable interactive controls)", flush=True)
    if open_browser:
        if not _open_local_browser(url):
            print(
                "Could not open a local browser automatically; copy and open the URL above manually.",
                flush=True,
            )
    else:
        print("Tip: pass --open to open this URL in your local browser automatically.", flush=True)
    print("Press Ctrl-C to stop.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
