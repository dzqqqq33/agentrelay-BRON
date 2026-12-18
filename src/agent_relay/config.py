"""Externalized runtime configuration and secret sanitization (zero hardcoded private paths)."""
import ast
from pathlib import Path
import os
import re
import shutil
import tempfile

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None

SECRET_ENV_RE = re.compile(
    r"(API_KEY|AUTH_TOKEN|ACCESS_TOKEN|SECRET|PASSWORD|PRIVATE_KEY|BEARER)",
    re.IGNORECASE,
)
SECRET_VALUE_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})\b")


def _toml_statements(text: str):
    """Join multiline arrays without counting brackets in strings or comments."""
    parts = []
    depth = 0
    for line in text.splitlines():
        quote = None
        escaped = False
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
            elif quote:
                if ch == quote:
                    quote = None
                elif quote == '"' and ch == "\\":
                    escaped = True
            elif ch in ('"', "'"):
                quote = ch
            elif ch == "#":
                line = line[:idx]
                break
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth < 0:
                    raise ValueError("Unexpected closing bracket in TOML")
        if line.strip():
            parts.append(line.strip())
        if parts and depth == 0:
            yield " ".join(parts)
            parts.clear()
    if depth:
        raise ValueError("Unclosed bracket in TOML")


def _split_toml_path(header: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    for ch in header.strip():
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            else:
                buf.append(ch)
        elif ch == "." and in_quote is None:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _parse_toml_value(raw: str):
    val = raw.strip()
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list = []
        buf: list[str] = []
        in_quote: str | None = None
        depth = 0
        escaped = False
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if in_quote == '"' and ch == "\\":
                buf.append(ch)
                escaped = True
                continue
            if ch in ('"', "'"):
                if in_quote is None:
                    in_quote = ch
                elif in_quote == ch:
                    in_quote = None
                buf.append(ch)
            elif ch == "[" and in_quote is None:
                depth += 1
                buf.append(ch)
            elif ch == "]" and in_quote is None:
                depth -= 1
                buf.append(ch)
            elif ch == "," and in_quote is None and depth == 0:
                piece = "".join(buf).strip()
                if piece:
                    items.append(_parse_toml_value(piece))
                buf = []
            else:
                buf.append(ch)
        piece = "".join(buf).strip()
        if piece:
            items.append(_parse_toml_value(piece))
        return items
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return ast.literal_eval(val)
    try:
        if any(c in val for c in (".", "e", "E")):
            return float(val.replace("_", ""))
        return int(val.replace("_", ""))
    except ValueError as exc:
        raise ValueError(f"Unsupported TOML value: {raw!r}") from exc


def _loads_toml_fallback(text: str) -> dict:
    """Minimal pure-stdlib TOML parser fallback for Python 3.10."""
    root: dict = {}
    current = root
    for line in _toml_statements(text):
        if line.startswith("[[") and line.endswith("]]"):
            keys = _split_toml_path(line[2:-2])
            node = root
            for k in keys[:-1]:
                nxt = node.setdefault(k, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                node = nxt
            arr = node.setdefault(keys[-1], [])
            if not isinstance(arr, list):
                raise ValueError(f"TOML table array conflict at {line}")
            entry: dict = {}
            arr.append(entry)
            current = entry
        elif line.startswith("[") and line.endswith("]"):
            keys = _split_toml_path(line[1:-1])
            node = root
            for k in keys:
                nxt = node.setdefault(k, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                node = nxt
            current = node
        elif "=" in line:
            k_raw, v_raw = line.split("=", 1)
            key = _split_toml_path(k_raw)[0]
            current[key] = _parse_toml_value(v_raw)
        else:
            raise ValueError(f"Invalid TOML line: {line!r}")
    return root


def loads_toml(text: str) -> dict:
    """Parse TOML using stdlib tomllib (3.11+) with a zero-dependency Python 3.10 fallback."""
    if tomllib is not None:
        return tomllib.loads(text)
    return _loads_toml_fallback(text)


def relay_home() -> Path:
    raw = os.environ.get("RELAY_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".agent-relay").resolve()


def runs_root() -> Path:
    raw = os.environ.get("RELAY_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return relay_home() / "runs"


def panels_root() -> Path:
    raw = os.environ.get("RELAY_PANELS_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return relay_home() / "panels"


def partner_root() -> Path:
    raw = os.environ.get("RELAY_PARTNER_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    if os.environ.get("RELAY_HOME"):
        return relay_home()
    raw_runs = os.environ.get("RELAY_ROOT")
    if raw_runs:
        p = Path(raw_runs).expanduser().resolve()
        return p.parent if p.name == "runs" else p
    return relay_home()


def worktree_root() -> Path:
    raw = os.environ.get("RELAY_WORKTREE_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return relay_home() / "worktrees"


def temp_dir() -> Path:
    raw = os.environ.get("RELAY_TMPDIR") or os.environ.get("TMPDIR")
    if raw:
        p = Path(raw).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return Path(tempfile.gettempdir()).resolve()


def providers_config_path() -> Path:
    raw = os.environ.get("RELAY_PROVIDERS_FILE")
    if raw:
        return Path(raw).expanduser().resolve()
    return relay_home() / "providers.toml"


def roles_config_path() -> Path:
    raw = os.environ.get("RELAY_ROLES_FILE")
    if raw:
        return Path(raw).expanduser().resolve()
    return relay_home() / "roles.toml"


def benchmarks_config_path() -> Path | None:
    raw = os.environ.get("RELAY_BENCHMARKS_FILE")
    if raw:
        return Path(raw).expanduser().resolve()
    user_path = relay_home() / "benchmarks.toml"
    if user_path.is_file():
        return user_path
    bundled = Path(__file__).resolve().parents[2] / "configs" / "benchmarks.example.toml"
    if bundled.is_file():
        return bundled
    return None


def agentapi_path() -> str:
    return os.environ.get("RELAY_AGENTAPI") or shutil.which("agentapi") or ""


def sanitize_env_for_verify(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess env stripped of model API keys and secrets for verification commands."""
    src = base_env if base_env is not None else os.environ
    cleaned = {}
    for k, v in src.items():
        if SECRET_ENV_RE.search(k):
            continue
        cleaned[k] = v
    tmp = str(temp_dir())
    cleaned.setdefault("TMPDIR", tmp)
    cleaned.setdefault("TMP", tmp)
    cleaned.setdefault("TEMP", tmp)
    return cleaned


def redact_secrets(text: str) -> str:
    if not text:
        return text
    return SECRET_VALUE_RE.sub("[REDACTED_SECRET]", text)
