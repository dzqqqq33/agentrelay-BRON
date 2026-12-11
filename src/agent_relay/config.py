"""Externalized runtime configuration and secret sanitization (zero hardcoded private paths)."""
from pathlib import Path
import os
import re
import shutil
import tempfile

SECRET_ENV_RE = re.compile(
    r"(API_KEY|AUTH_TOKEN|ACCESS_TOKEN|SECRET|PASSWORD|PRIVATE_KEY|BEARER)",
    re.IGNORECASE,
)
SECRET_VALUE_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})\b")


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
