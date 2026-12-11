"""Provider-agnostic 1:1 long-lived partner session binding, busy detection, fork tracking, and handoff."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from . import providers, runtime, store

SCHEMA_VERSION = 1
RESOLVE_MODES = ("relay", "dispatch", "debate", "handoff")
LAUNCH_KINDS = ("main", "fork")
TASK_GRACE_SECONDS = 30.0
MAX_BACKFLOW_NOTES = 50
_TERMINAL_TASK_STATES = frozenset(("finished", "completed", "done", "failed", "cancelled", "stopped", "error"))
_TERMINAL_LINE_RE = re.compile(r"\b(finished|completed|done|failed|cancelled|stopped)\b", re.IGNORECASE)
_SESSION_TOKEN_RE = re.compile(r"\bsession(?:_id)?=([^\s,;]+)")


def _validate_owner_id(owner_id: str) -> str:
    if not isinstance(owner_id, str):
        raise ValueError("owner_id must be a string")
    cleaned = owner_id.strip()
    if not 1 <= len(cleaned) <= 256:
        raise ValueError("owner_id must be 1–256 non-empty characters")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        raise ValueError("owner_id must not contain control characters")
    return cleaned


def safe_owner_id(owner_id: str) -> str:
    """Sanitize owner_id into a collision-resistant, path-traversal-safe filename stem."""
    cleaned = _validate_owner_id(owner_id)
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-")[:48] or "owner"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def partners_dir(root: Path) -> Path:
    return Path(root).expanduser().resolve() / "partners"


def partner_path(root: Path, owner_id: str) -> Path:
    base = partners_dir(root)
    stem = safe_owner_id(owner_id)
    target = (base / f"{stem}.json").resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"Unsafe partner path resolved for owner_id={owner_id!r}")
    return target


def _lock_name(owner_id: str) -> str:
    return f".{safe_owner_id(owner_id)}.lock"


def _default_record(owner_id: str, provider: str | None = None) -> dict:
    return {
        "version": SCHEMA_VERSION,
        "owner_id": owner_id,
        "provider": provider or "codex",
        "partner_session_id": None,
        "active_relay_run": None,
        "active_task": None,
        "fork_sessions": [],
        "pending_backflow": [],
        "inherit_handoff": None,
        "previous_partner_session_id": None,
        "previous_owner_id": None,
        "updated_at": store.timestamp(),
    }


def _normalize_record(raw: dict, owner_id: str, fallback_provider: str | None = None) -> dict:
    rec = _default_record(owner_id, fallback_provider)
    if isinstance(raw, dict):
        rec.update(raw)
    rec["version"] = SCHEMA_VERSION
    rec["owner_id"] = owner_id
    if not rec.get("provider"):
        rec["provider"] = fallback_provider or "codex"
    if not isinstance(rec.get("fork_sessions"), list):
        rec["fork_sessions"] = []
    if not isinstance(rec.get("pending_backflow"), list):
        rec["pending_backflow"] = []
    return rec


def _read_record(root: Path, owner_id: str, fallback_provider: str | None = None) -> tuple[dict, bool]:
    path = partner_path(root, owner_id)
    if not path.is_file():
        return _default_record(owner_id, fallback_provider), False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _default_record(owner_id, fallback_provider), False
    return _normalize_record(raw, owner_id, fallback_provider), True


def _write_record(root: Path, owner_id: str, rec: dict) -> None:
    rec["version"] = SCHEMA_VERSION
    rec["updated_at"] = store.timestamp()
    path = partner_path(root, owner_id)
    store.atomic_write(path, json.dumps(rec, ensure_ascii=False, indent=2) + "\n")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            fields = stat_path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
            return bool(fields) and fields[0] != "Z"
        except (FileNotFoundError, IndexError, OSError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _resolve_run_state_path(root: Path, active_run: str) -> Path:
    root_resolved = Path(root).expanduser().resolve()
    cand = Path(active_run)
    if cand.is_absolute():
        if cand.name == "state.json":
            return cand
        return cand / "state.json"
    runs_cand = root_resolved / "runs" / active_run / "state.json"
    if runs_cand.is_file():
        return runs_cand
    direct_cand = root_resolved / active_run / "state.json"
    if direct_cand.is_file():
        return direct_cand
    return runs_cand


def _parse_task_status_file(path: Path) -> tuple[bool, str | None]:
    """Return (is_finished, session_id) from a JSON or line-oriented task status file."""
    if not path.is_file():
        return False, None
    try:
        with path.open("rb") as stream:
            raw = stream.read(64 * 1024).decode("utf-8", errors="replace").strip()
    except OSError:
        return False, None
    if not raw:
        return False, None
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            st_val = str(obj.get("status") or "").strip().lower()
            sid = obj.get("session_id") or obj.get("thread_id")
            if isinstance(sid, str):
                sid = sid.strip()
                if not sid or sid.startswith("-") or any(ch.isspace() for ch in sid):
                    sid = None
            else:
                sid = None
            return st_val in _TERMINAL_TASK_STATES, sid
    found_sid = None
    is_done = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m_sid = _SESSION_TOKEN_RE.search(line)
        if m_sid:
            cand = m_sid.group(1).strip()
            if cand and not cand.startswith("-"):
                found_sid = cand
        if _TERMINAL_LINE_RE.search(line):
            is_done = True
    return is_done, found_sid


def _valid_sid_or_none(value) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return None
    return s


def refresh_busy_state(root: Path, rec: dict) -> dict:
    """Refresh active_relay_run & active_task liveness in-place and return busy details."""
    changed = False
    busy = False
    busy_reason = None
    steer_hint = None

    # 1. Inspect active_relay_run
    active_run = rec.get("active_relay_run")
    if active_run:
        state_path = _resolve_run_state_path(root, str(active_run))
        st = None
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    st = loaded
            except (OSError, ValueError):
                st = None
        if st is None:
            rec["active_relay_run"] = None
            changed = True
        else:
            wpart = (st.get("participants") or {}).get("worker") or {}
            sid = _valid_sid_or_none(wpart.get("session_id") or st.get("session_id"))
            origin = wpart.get("session_origin")
            if sid and origin != "partner_fork" and not rec.get("partner_session_id"):
                rec["partner_session_id"] = sid
                changed = True
            nxt = st.get("next")
            if nxt == "closed":
                rec["active_relay_run"] = None
                changed = True
            else:
                run_id = st.get("id") or state_path.parent.name
                run_ref = str(state_path.parent)
                worker_active = False
                for att in st.get("attempts") or []:
                    if att.get("status") == "claimed":
                        worker_active = True
                        break
                    if att.get("status") == "running":
                        live = runtime.process_liveness(att)
                        if live["status"] != "exited":
                            worker_active = True
                            break
                        if att.get("launcher_start") and runtime.pid_identity(att.get("launcher")) == att["launcher_start"]:
                            worker_active = True
                            break
                busy = True
                if worker_active or nxt == "worker":
                    busy_reason = "relay_worker_active"
                    steer_hint = (
                        f"Worker is active in relay run {run_id}. "
                        f"Use `relay steer {run_ref} '<note>'` to queue guidance without interrupting."
                    )
                else:
                    busy_reason = "relay_open_gate"
                    steer_hint = (
                        f"Relay run {run_id} is open at the {nxt} gate. "
                        f"Advance with `relay post {run_ref} ...`, steer with `relay steer {run_ref} '<note>'`, "
                        f"or fork an isolated session."
                    )

    # 2. Inspect active_task
    task = rec.get("active_task")
    if isinstance(task, dict):
        task_done = False
        status_file = task.get("status_file")
        if status_file:
            done, sid = _parse_task_status_file(Path(status_file))
            if sid and not rec.get("partner_session_id"):
                rec["partner_session_id"] = sid
                changed = True
            if done:
                rec["active_task"] = None
                changed = True
                task_done = True
        if not task_done and rec.get("active_task") is not None:
            pid = task.get("pid")
            task_busy = False
            if isinstance(pid, int):
                task_busy = _pid_alive(pid)
            else:
                started = _parse_iso(task.get("started_at"))
                if started is not None:
                    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
                    task_busy = -5.0 <= elapsed < TASK_GRACE_SECONDS
            if task_busy:
                if not busy:
                    busy = True
                    busy_reason = "active_task"
                    ref = task.get("ref") or "external-task"
                    steer_hint = f"Active task {ref} is running on the main partner session; use a forked session."
            else:
                rec["active_task"] = None
                changed = True
    elif task is not None:
        rec["active_task"] = None
        changed = True

    return {
        "busy": busy,
        "busy_reason": busy_reason,
        "changed": changed,
        "active_relay_run": rec.get("active_relay_run"),
        "active_task": rec.get("active_task"),
        "steer_hint": steer_hint,
    }


def show_partner(root: Path, owner_id: str) -> dict:
    owner_id = _validate_owner_id(owner_id)
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id)):
        rec, exists = _read_record(root, owner_id)
        busy_info = refresh_busy_state(root, rec)
        if exists and busy_info["changed"]:
            _write_record(root, owner_id, rec)
        out = dict(rec)
        out["exists"] = exists
        out["busy"] = busy_info["busy"]
        out["busy_reason"] = busy_info["busy_reason"]
        out["steer_hint"] = busy_info["steer_hint"]
        return out


def resolve_partner(
    root: Path,
    owner_id: str,
    *,
    mode: str = "relay",
    provider: str | None = None,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    if mode not in RESOLVE_MODES:
        raise ValueError(f"Invalid partner mode {mode!r} (expected one of {RESOLVE_MODES})")
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id)):
        rec, exists = _read_record(root, owner_id, fallback_provider=provider)
        busy_info = refresh_busy_state(root, rec)
        if exists and busy_info["changed"]:
            _write_record(root, owner_id, rec)

        eff_provider = provider or rec.get("provider") or "codex"
        spec = providers.get_provider(eff_provider)
        caps = spec.get("capabilities") or {}
        supports_resume = bool(caps.get("resume", False))
        supports_fork = bool(caps.get("fork", False))
        sid = _valid_sid_or_none(rec.get("partner_session_id"))

        decision = {
            "owner_id": owner_id,
            "mode": mode,
            "provider": eff_provider,
            "capabilities": {"resume": supports_resume, "fork": supports_fork},
            "action": None,
            "reason": None,
            "session_id": None,
            "fork_from_session": None,
            "partner_session_id": sid,
            "busy": busy_info["busy"],
            "busy_reason": busy_info["busy_reason"],
            "active_relay_run": rec.get("active_relay_run"),
            "active_task": rec.get("active_task"),
            "steer_hint": busy_info["steer_hint"],
            "pending_backflow": [],
            "inherit_handoff": None,
        }

        if not sid:
            if rec.get("inherit_handoff"):
                decision["action"] = "new_with_handoff"
                decision["reason"] = "lazy_handoff_pending"
                decision["inherit_handoff"] = rec["inherit_handoff"]
            else:
                decision["action"] = "new"
                decision["reason"] = "no_partner_session"
        elif not supports_resume:
            decision["action"] = "new"
            decision["reason"] = "provider_no_resume"
        elif mode == "debate":
            if supports_fork:
                decision["action"] = "fork"
                decision["reason"] = "debate_isolated_r1"
                decision["fork_from_session"] = sid
            else:
                decision["action"] = "new"
                decision["reason"] = "provider_no_fork_fallback"
        elif busy_info["busy"]:
            if supports_fork:
                decision["action"] = "fork"
                decision["reason"] = busy_info["busy_reason"] or "partner_busy"
                decision["fork_from_session"] = sid
            else:
                decision["action"] = "new"
                decision["reason"] = "provider_no_fork_fallback"
        else:
            decision["action"] = "resume"
            decision["reason"] = "partner_idle"
            decision["session_id"] = sid
            decision["pending_backflow"] = list(rec.get("pending_backflow") or [])

        return decision


def record_launch(
    root: Path,
    owner_id: str,
    *,
    kind: str = "main",
    provider: str | None = None,
    session_id: str | None = None,
    relay_run: str | None = None,
    task_ref: str | None = None,
    pid: int | None = None,
    status_file: str | None = None,
    consume_handoff: bool = False,
    consume_backflow: bool = False,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    if kind not in LAUNCH_KINDS:
        raise ValueError(f"Invalid launch kind {kind!r} (expected one of {LAUNCH_KINDS})")
    if provider is not None:
        providers.get_provider(provider)
    session_id = providers.validate_session_id(session_id, label="session_id")
    if pid is not None and (not isinstance(pid, int) or pid <= 0):
        raise ValueError("pid must be a positive integer")

    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id)):
        rec, _ = _read_record(root, owner_id, fallback_provider=provider)
        refresh_busy_state(root, rec)
        if provider:
            rec["provider"] = provider
        if kind == "main":
            if session_id:
                rec["partner_session_id"] = session_id
                if session_id in rec["fork_sessions"]:
                    rec["fork_sessions"] = [s for s in rec["fork_sessions"] if s != session_id]
            if relay_run:
                rec["active_relay_run"] = str(relay_run)
            if task_ref or pid is not None or status_file:
                rec["active_task"] = {
                    "ref": str(task_ref or ""),
                    "pid": pid,
                    "status_file": str(status_file) if status_file else None,
                    "started_at": store.timestamp(),
                }
            if consume_handoff:
                rec["inherit_handoff"] = None
            if consume_backflow:
                rec["pending_backflow"] = []
        else:
            if session_id and session_id != rec.get("partner_session_id"):
                if session_id not in rec["fork_sessions"]:
                    rec["fork_sessions"].append(session_id)
        _write_record(root, owner_id, rec)
        return dict(rec)


def _same_run_ref(active_val: str | None, candidate: str | None) -> bool:
    if not active_val or not candidate:
        return False
    a = str(active_val).strip()
    b = str(candidate).strip()
    return a == b or Path(a).name == Path(b).name


def record_finish(
    root: Path,
    owner_id: str,
    *,
    kind: str = "main",
    session_id: str | None = None,
    relay_run: str | None = None,
    task_ref: str | None = None,
    backflow: str | None = None,
    clear_active: bool = False,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    if kind not in LAUNCH_KINDS:
        raise ValueError(f"Invalid finish kind {kind!r} (expected one of {LAUNCH_KINDS})")
    session_id = providers.validate_session_id(session_id, label="session_id")
    bf_text = store.bounded_text(backflow, limit=2000) if (backflow is not None and backflow.strip()) else None

    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id)):
        rec, _ = _read_record(root, owner_id)
        if kind == "main":
            if session_id:
                rec["partner_session_id"] = session_id
                if session_id in rec["fork_sessions"]:
                    rec["fork_sessions"] = [s for s in rec["fork_sessions"] if s != session_id]
            if clear_active:
                rec["active_relay_run"] = None
                rec["active_task"] = None
            else:
                if relay_run is not None and _same_run_ref(rec.get("active_relay_run"), relay_run):
                    rec["active_relay_run"] = None
                if task_ref is not None:
                    cur_task = rec.get("active_task")
                    if isinstance(cur_task, dict) and cur_task.get("ref") == task_ref:
                        rec["active_task"] = None
        else:
            if session_id and session_id != rec.get("partner_session_id"):
                if session_id not in rec["fork_sessions"]:
                    rec["fork_sessions"].append(session_id)
            if bf_text:
                notes = rec.setdefault("pending_backflow", [])
                notes.append({
                    "time": store.timestamp(),
                    "session_id": session_id,
                    "relay_run": str(relay_run) if relay_run else None,
                    "summary": bf_text,
                })
                if len(notes) > MAX_BACKFLOW_NOTES:
                    rec["pending_backflow"] = notes[-MAX_BACKFLOW_NOTES:]
        _write_record(root, owner_id, rec)
        return dict(rec)


def prepare_handoff(
    root: Path,
    *,
    old_owner: str,
    new_owner: str,
    summary: str | None = None,
    handoff_file: str | None = None,
    provider: str | None = None,
) -> dict:
    old_owner = _validate_owner_id(old_owner)
    new_owner = _validate_owner_id(new_owner)
    if old_owner == new_owner:
        raise ValueError("old_owner and new_owner must be different")
    if provider is not None:
        providers.get_provider(provider)
    clean_summary = store.bounded_text(summary, limit=4000) if (summary is not None and summary.strip()) else None

    pdir = partners_dir(root)
    old_sid = None
    old_provider = None
    with store.locked(pdir, name=_lock_name(old_owner)):
        old_rec, old_exists = _read_record(root, old_owner)
        if old_exists:
            old_sid = _valid_sid_or_none(old_rec.get("partner_session_id"))
            old_provider = old_rec.get("provider")

    with store.locked(pdir, name=_lock_name(new_owner)):
        rec, _ = _read_record(root, new_owner, fallback_provider=provider or old_provider)
        rec["provider"] = provider or old_provider or rec.get("provider") or "codex"
        rec["partner_session_id"] = None
        rec["previous_partner_session_id"] = old_sid
        rec["previous_owner_id"] = old_owner
        rec["inherit_handoff"] = {
            "from_owner_id": old_owner,
            "from_session_id": old_sid,
            "handoff_file": str(handoff_file) if handoff_file else None,
            "summary": clean_summary,
            "created_at": store.timestamp(),
        }
        _write_record(root, new_owner, rec)
        return dict(rec)


def reset_partner(root: Path, owner_id: str, *, clear_handoff: bool = False) -> dict:
    owner_id = _validate_owner_id(owner_id)
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id)):
        rec, _ = _read_record(root, owner_id)
        old_sid = _valid_sid_or_none(rec.get("partner_session_id"))
        if old_sid:
            rec["previous_partner_session_id"] = old_sid
        rec["partner_session_id"] = None
        rec["active_relay_run"] = None
        rec["active_task"] = None
        if clear_handoff:
            rec["inherit_handoff"] = None
        # Preserve fork_sessions and pending_backflow
        _write_record(root, owner_id, rec)
        return dict(rec)


def list_forks(root: Path, *, owner_id: str | None = None) -> dict:
    if owner_id is not None:
        owner_id = _validate_owner_id(owner_id)
    pdir = partners_dir(root)
    all_primaries: set[str] = set()
    all_forks: set[str] = set()
    owner_forks: set[str] = set()

    if pdir.is_dir():
        for fp in sorted(pdir.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                rec = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            prim = _valid_sid_or_none(rec.get("partner_session_id"))
            if prim:
                all_primaries.add(prim)
            forks = [s for s in (_valid_sid_or_none(x) for x in (rec.get("fork_sessions") or [])) if s]
            all_forks.update(forks)
            if owner_id is not None and rec.get("owner_id") == owner_id:
                owner_forks.update(forks)

    selected = owner_forks if owner_id is not None else all_forks
    disposable = sorted(selected - all_primaries)
    return {
        "owner_id": owner_id,
        "forks": disposable,
        "fork_count": len(disposable),
        "primary_count": len(all_primaries),
    }
