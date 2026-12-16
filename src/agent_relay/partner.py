"""Provider-agnostic 1:1 (and multi-slot) long-lived partner session binding, busy detection, fork tracking, and handoff."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from . import providers, runtime, store

SCHEMA_VERSION = 1
DEFAULT_SLOT = "default"
RESOLVE_MODES = ("relay", "dispatch", "debate", "panel_r1", "review", "handoff")
ISOLATED_MODES = frozenset(("debate", "panel_r1"))
LAUNCH_KINDS = ("main", "fork")
TASK_GRACE_SECONDS = 30.0
DISPOSITIONS = ("adopted", "deferred", "dismissed")
_TERMINAL_TASK_STATES = frozenset(("finished", "completed", "done", "failed", "cancelled", "stopped", "error"))
_TERMINAL_LINE_RE = re.compile(r"\b(finished|completed|done|failed|cancelled|stopped)\b", re.IGNORECASE)
_SESSION_TOKEN_RE = re.compile(r"\bsession(?:_id)?=([^\s,;]+)")


def _validate_token(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 256:
        raise ValueError(f"{label} must be 1–256 non-empty characters")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        raise ValueError(f"{label} must not contain control characters")
    return cleaned


def _validate_owner_id(owner_id: str) -> str:
    return _validate_token(owner_id, "owner_id")


def _validate_slot(slot: str | None) -> str:
    if slot is None:
        return DEFAULT_SLOT
    if not isinstance(slot, str):
        raise ValueError("slot must be a string")
    cleaned = slot.strip()
    if not cleaned:
        return DEFAULT_SLOT
    return _validate_token(cleaned, "slot")


def safe_owner_id(owner_id: str) -> str:
    """Sanitize owner_id into a collision-resistant, path-traversal-safe filename stem."""
    cleaned = _validate_owner_id(owner_id)
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-")[:48] or "owner"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def safe_slot_id(slot: str) -> str:
    """Sanitize slot into a collision-resistant, path-traversal-safe filename component."""
    cleaned = _validate_slot(slot)
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-")[:40] or "slot"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def partners_dir(root: Path) -> Path:
    return Path(root).expanduser().resolve() / "partners"


def partner_filename(owner_id: str, slot: str = DEFAULT_SLOT) -> str:
    """Return the record filename before resolution, for checking the entry itself."""
    norm_slot = _validate_slot(slot)
    owner_stem = safe_owner_id(owner_id)
    if norm_slot == DEFAULT_SLOT:
        return f"{owner_stem}.json"
    return f"{owner_stem}__{safe_slot_id(norm_slot)}.json"


def partner_path(root: Path, owner_id: str, slot: str = DEFAULT_SLOT) -> Path:
    base = partners_dir(root)
    target = (base / partner_filename(owner_id, slot)).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"Unsafe partner path resolved for owner_id={owner_id!r}, slot={norm_slot!r}")
    return target


def _lock_name(owner_id: str, slot: str = DEFAULT_SLOT) -> str:
    norm_slot = _validate_slot(slot)
    owner_stem = safe_owner_id(owner_id)
    if norm_slot == DEFAULT_SLOT:
        return f".{owner_stem}.lock"
    return f".{owner_stem}__{safe_slot_id(norm_slot)}.lock"


def _default_record(owner_id: str, provider: str | None = None, *, slot: str = DEFAULT_SLOT) -> dict:
    norm_slot = _validate_slot(slot)
    return {
        "version": SCHEMA_VERSION,
        "owner_id": owner_id,
        "slot": norm_slot,
        "provider": provider or "codex",
        "partner_session_id": None,
        "active_relay_run": None,
        "active_task": None,
        "fork_sessions": [],
        "pending_backflow": [],
        "delivered_backflow": [],
        "backflow_seq": 0,
        "inherit_handoff": None,
        "previous_partner_session_id": None,
        "previous_owner_id": None,
        "updated_at": store.timestamp(),
    }


def _normalize_record(
    raw: dict,
    owner_id: str,
    fallback_provider: str | None = None,
    *,
    slot: str = DEFAULT_SLOT,
) -> dict:
    norm_slot = _validate_slot(slot)
    rec = _default_record(owner_id, fallback_provider, slot=norm_slot)
    if isinstance(raw, dict):
        rec.update(raw)
        # Keep raw untouched for the migration comparison, including status-only upgrades.
        if isinstance(raw.get("pending_backflow"), list):
            rec["pending_backflow"] = [dict(n) if isinstance(n, dict) else n for n in raw["pending_backflow"]]
    rec["version"] = SCHEMA_VERSION
    rec["owner_id"] = owner_id
    rec["slot"] = norm_slot
    if not rec.get("provider"):
        rec["provider"] = fallback_provider or "codex"
    if not isinstance(rec.get("fork_sessions"), list):
        rec["fork_sessions"] = []
    seq = rec["backflow_seq"]
    if type(seq) is not int or seq < 0:
        raise ValueError("Invalid partner backflow counter")
    seen = set()
    for key in ("pending_backflow", "delivered_backflow"):
        if not isinstance(rec[key], list):
            raise ValueError(f"Invalid {key}")
        for note in rec[key]:
            if not isinstance(note, dict) or not isinstance(note.get("summary"), str):
                raise ValueError("Invalid backflow note")
            if key == "pending_backflow":
                if note.setdefault("status", "pending") != "pending":
                    raise ValueError("Invalid pending status")
                if "id" not in note:
                    continue  # Assign after scanning existing IDs.
            elif (note.get("status") not in ("delivered", *DISPOSITIONS) or not note.get("batch_id")
                  or not {"delivered_at", "delivered_run", "attempt"} <= note.keys()):
                raise ValueError("Invalid backflow receipt")
            bid = note.get("id")
            if not isinstance(bid, str) or not re.fullmatch(r"bf-[1-9][0-9]*", bid) or bid in seen:
                raise ValueError("Invalid or duplicate backflow ID")
            seen.add(bid)
            seq = max(seq, int(bid[3:]))
    for note in rec["pending_backflow"]:
        if "id" not in note:
            seq += 1
            note["id"] = f"bf-{seq}"
    rec["backflow_seq"] = seq
    return rec


def partner_snapshot(raw: dict, owner_id: str, fallback_provider: str | None = None,
                     *, slot: str = DEFAULT_SLOT) -> dict:
    """Normalize a decoded snapshot without locks, active-run lookups or migration writes."""
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    if not isinstance(raw, dict) or raw.get("owner_id", owner_id) != owner_id or raw.get("slot", norm_slot) != norm_slot:
        raise ValueError("Invalid partner record or mismatched owner/slot")
    return _normalize_record(raw, owner_id, fallback_provider, slot=norm_slot)


def _read_record(
    root: Path,
    owner_id: str,
    fallback_provider: str | None = None,
    *,
    slot: str = DEFAULT_SLOT,
) -> tuple[dict, bool]:
    norm_slot = _validate_slot(slot)
    path = partner_path(root, owner_id, slot=norm_slot)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_record(owner_id, fallback_provider, slot=norm_slot), False
    rec = partner_snapshot(raw, owner_id, fallback_provider, slot=norm_slot)
    # All callers hold the slot lock. Persist migrations even on read-only lookups.
    changed = _sync_active_batch(root, rec)
    if changed or rec != raw:
        _write_record(root, owner_id, rec, slot=norm_slot)
    return rec, True


def _write_record(root: Path, owner_id: str, rec: dict, *, slot: str = DEFAULT_SLOT) -> None:
    norm_slot = _validate_slot(slot)
    rec["version"] = SCHEMA_VERSION
    rec["slot"] = norm_slot
    rec["updated_at"] = store.timestamp()
    path = partner_path(root, owner_id, slot=norm_slot)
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


def show_partner(root: Path, owner_id: str, *, slot: str = DEFAULT_SLOT) -> dict:
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id, slot=norm_slot)):
        rec, exists = _read_record(root, owner_id, slot=norm_slot)
        busy_info = refresh_busy_state(root, rec)
        if exists and busy_info["changed"]:
            _write_record(root, owner_id, rec, slot=norm_slot)
        out = dict(rec)
        out["exists"] = exists
        out["busy"] = busy_info["busy"]
        out["busy_reason"] = busy_info["busy_reason"]
        out["steer_hint"] = busy_info["steer_hint"]
        return out


def list_owner_slots(root: Path, owner_id: str) -> list[dict]:
    """List all persisted partner slots for owner_id with refreshed busy state."""
    owner_id = _validate_owner_id(owner_id)
    pdir = partners_dir(root)
    slots: set[str] = set()
    if pdir.is_dir():
        for fp in sorted(pdir.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict) and raw.get("owner_id") == owner_id:
                s_val = raw.get("slot") or DEFAULT_SLOT
                slots.add(str(s_val))
    return [show_partner(root, owner_id, slot=s) for s in sorted(slots)]


def resolve_partner(
    root: Path,
    owner_id: str,
    *,
    mode: str = "relay",
    provider: str | None = None,
    slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    if mode not in RESOLVE_MODES:
        raise ValueError(f"Invalid partner mode {mode!r} (expected one of {RESOLVE_MODES})")
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id, slot=norm_slot)):
        rec, exists = _read_record(root, owner_id, fallback_provider=provider, slot=norm_slot)
        busy_info = refresh_busy_state(root, rec)
        if exists and busy_info["changed"]:
            _write_record(root, owner_id, rec, slot=norm_slot)

        eff_provider = provider or rec.get("provider") or "codex"
        spec = providers.get_provider(eff_provider)
        caps = spec.get("capabilities") or {}
        supports_resume = bool(caps.get("resume", False))
        supports_fork = bool(caps.get("fork", False))
        sid = _valid_sid_or_none(rec.get("partner_session_id"))

        decision = {
            "owner_id": owner_id,
            "slot": norm_slot,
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
            if rec.get("inherit_handoff") and mode != "panel_r1":
                decision["action"] = "new_with_handoff"
                decision["reason"] = "lazy_handoff_pending"
                decision["inherit_handoff"] = rec["inherit_handoff"]
            else:
                decision["action"] = "new"
                decision["reason"] = "panel_r1_no_partner_session" if mode == "panel_r1" else "no_partner_session"
        elif not supports_resume:
            decision["action"] = "new"
            decision["reason"] = "provider_no_resume"
        elif mode in ISOLATED_MODES:
            if supports_fork:
                decision["action"] = "fork"
                decision["reason"] = "debate_isolated_r1" if mode == "debate" else f"{mode}_isolated"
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
    backflow_ids: list[str] | None = None,
    attempt: str | None = None,
    slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    if kind not in LAUNCH_KINDS:
        raise ValueError(f"Invalid launch kind {kind!r} (expected one of {LAUNCH_KINDS})")
    if provider is not None:
        providers.get_provider(provider)
    session_id = providers.validate_session_id(session_id, label="session_id")
    if pid is not None and (not isinstance(pid, int) or pid <= 0):
        raise ValueError("pid must be a positive integer")

    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id, slot=norm_slot)):
        rec, _ = _read_record(root, owner_id, fallback_provider=provider, slot=norm_slot)
        busy = refresh_busy_state(root, rec)["busy"]
        batch = None
        if kind == "main" and consume_backflow:
            pending = rec["pending_backflow"]
            selected = {n["id"] for n in pending} if backflow_ids is None else set(backflow_ids)
            if selected and (busy or (session_id and rec.get("partner_session_id") not in (None, session_id))):
                raise store.ConflictError("Partner busy or changed. Resolve again before consuming backflow.")
            if selected - {n["id"] for n in pending}:
                raise store.ConflictError("Stale backflow snapshot. Resolve again.")
            if selected:
                batch = str(uuid4())
                now = store.timestamp()
                for note in pending:
                    if note["id"] in selected:
                        note.update(status="delivered", batch_id=batch, delivered_at=now,
                                    delivered_run=str(relay_run) if relay_run else None, attempt=attempt)
                        rec["delivered_backflow"].append(note)
                rec["pending_backflow"] = [n for n in pending if n["id"] not in selected]
                rec["active_backflow_batch"] = batch if relay_run else None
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
        else:
            if session_id and session_id != rec.get("partner_session_id"):
                if session_id not in rec["fork_sessions"]:
                    rec["fork_sessions"].append(session_id)
        _write_record(root, owner_id, rec, slot=norm_slot)
        return dict(rec, backflow_batch=batch)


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
    slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    if kind not in LAUNCH_KINDS:
        raise ValueError(f"Invalid finish kind {kind!r} (expected one of {LAUNCH_KINDS})")
    session_id = providers.validate_session_id(session_id, label="session_id")
    bf_text = store.bounded_text(backflow, limit=2000) if (backflow is not None and backflow.strip()) else None

    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id, slot=norm_slot)):
        rec, _ = _read_record(root, owner_id, slot=norm_slot)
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
                rec["backflow_seq"] += 1
                notes.append({
                    "id": f"bf-{rec['backflow_seq']}",
                    "status": "pending",
                    "time": store.timestamp(),
                    "session_id": session_id,
                    "relay_run": str(relay_run) if relay_run else None,
                    "summary": bf_text,
                })
        _write_record(root, owner_id, rec, slot=norm_slot)
        return dict(rec)


def _prepare_handoff_single(
    root: Path,
    *,
    old_owner: str,
    new_owner: str,
    slot: str,
    clean_summary: str | None,
    handoff_file: str | None,
    provider: str | None,
) -> dict:
    pdir = partners_dir(root)
    old_sid = None
    old_provider = None
    with store.locked(pdir, name=_lock_name(old_owner, slot=slot)):
        old_rec, old_exists = _read_record(root, old_owner, slot=slot)
        if old_exists:
            old_sid = _valid_sid_or_none(old_rec.get("partner_session_id"))
            old_provider = old_rec.get("provider")

    with store.locked(pdir, name=_lock_name(new_owner, slot=slot)):
        rec, _ = _read_record(root, new_owner, fallback_provider=provider or old_provider, slot=slot)
        rec["provider"] = provider or old_provider or rec.get("provider") or "codex"
        rec["partner_session_id"] = None
        rec["previous_partner_session_id"] = old_sid
        rec["previous_owner_id"] = old_owner
        rec["inherit_handoff"] = {
            "from_owner_id": old_owner,
            "from_slot": slot,
            "from_session_id": old_sid,
            "handoff_file": str(handoff_file) if handoff_file else None,
            "summary": clean_summary,
            "created_at": store.timestamp(),
        }
        _write_record(root, new_owner, rec, slot=slot)
        return dict(rec)


def prepare_handoff(
    root: Path,
    *,
    old_owner: str,
    new_owner: str,
    summary: str | None = None,
    handoff_file: str | None = None,
    provider: str | None = None,
    slot: str = DEFAULT_SLOT,
    all_slots: bool = False,
) -> dict:
    old_owner = _validate_owner_id(old_owner)
    new_owner = _validate_owner_id(new_owner)
    if old_owner == new_owner:
        raise ValueError("old_owner and new_owner must be different")
    if provider is not None:
        providers.get_provider(provider)
    clean_summary = store.bounded_text(summary, limit=4000) if (summary is not None and summary.strip()) else None

    if not all_slots:
        norm_slot = _validate_slot(slot)
        return _prepare_handoff_single(
            root,
            old_owner=old_owner,
            new_owner=new_owner,
            slot=norm_slot,
            clean_summary=clean_summary,
            handoff_file=handoff_file,
            provider=provider,
        )

    existing = list_owner_slots(root, old_owner)
    target_slots = [str(item.get("slot") or DEFAULT_SLOT) for item in existing] or [DEFAULT_SLOT]
    records: dict[str, dict] = {}
    for s_name in target_slots:
        records[s_name] = _prepare_handoff_single(
            root,
            old_owner=old_owner,
            new_owner=new_owner,
            slot=s_name,
            clean_summary=clean_summary,
            handoff_file=handoff_file,
            provider=provider,
        )
    return {
        "old_owner": old_owner,
        "new_owner": new_owner,
        "all_slots": True,
        "slots": target_slots,
        "records": records,
    }


def reset_partner(
    root: Path,
    owner_id: str,
    *,
    clear_handoff: bool = False,
    slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot)
    pdir = partners_dir(root)
    with store.locked(pdir, name=_lock_name(owner_id, slot=norm_slot)):
        rec, _ = _read_record(root, owner_id, slot=norm_slot)
        old_sid = _valid_sid_or_none(rec.get("partner_session_id"))
        if old_sid:
            rec["previous_partner_session_id"] = old_sid
        rec["partner_session_id"] = None
        rec["active_relay_run"] = None
        rec["active_task"] = None
        if clear_handoff:
            rec["inherit_handoff"] = None
        # Preserve fork_sessions and pending_backflow
        _write_record(root, owner_id, rec, slot=norm_slot)
        return dict(rec)


def list_forks(root: Path, *, owner_id: str | None = None, slot: str | None = None) -> dict:
    if owner_id is not None:
        owner_id = _validate_owner_id(owner_id)
    norm_slot = _validate_slot(slot) if slot is not None else None
    pdir = partners_dir(root)
    all_primaries: set[str] = set()
    all_forks: set[str] = set()
    filtered_forks: set[str] = set()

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
            rec_slot = str(rec.get("slot") or DEFAULT_SLOT)
            owner_ok = owner_id is None or rec.get("owner_id") == owner_id
            slot_ok = norm_slot is None or rec_slot == norm_slot
            if owner_ok and slot_ok:
                filtered_forks.update(forks)

    selected = filtered_forks if (owner_id is not None or norm_slot is not None) else all_forks
    disposable = sorted(selected - all_primaries)
    return {
        "owner_id": owner_id,
        "slot": norm_slot,
        "forks": disposable,
        "fork_count": len(disposable),
        "primary_count": len(all_primaries),
    }


def _requeue(rec: dict, note: dict, actor: str, reason: str) -> None:
    receipt = {key: note.pop(key) for key in ("batch_id", "delivered_run", "attempt", "delivered_at")}
    receipt.update(requeued_at=store.timestamp(), actor=actor, reason=reason)
    note.setdefault("history", []).append(receipt)
    note["status"] = "pending"
    rec["delivered_backflow"].remove(note)
    rec["pending_backflow"].append(note)


def _update_batch(rec: dict, batch: str, run: str, attempt: dict, stopped: bool) -> bool:
    """Bind Turn 1 only. Never replay a delivery whose outcome is uncertain."""
    changed = False
    if attempt.get("gate_seq", 1) != 1 and not stopped:
        return False
    aid = attempt.get("attempt_id")
    status = attempt.get("status")
    for note in list(rec["delivered_backflow"]):
        if (note["status"] != "delivered" or note["batch_id"] != batch
                or note["delivered_run"] != run or (aid and note["attempt"] not in (None, aid))):
            continue
        if aid and not note["attempt"]:
            note["attempt"] = aid
            changed = True
        if stopped or attempt.get("cancelled") or status in ("failed_to_start", "aborted_before_start", "cancelled"):
            _requeue(rec, note, "runtime", "STOP" if stopped else status or "cancelled")
            changed = True
    return changed


def _sync_active_batch(root: Path, rec: dict) -> bool:
    # Atomic board snapshots need no board lock. Also recovers interrupted callbacks.
    batch = rec.get("active_backflow_batch")
    run = rec.get("active_relay_run")
    if not batch or not run:
        return False
    try:
        board = json.loads(_resolve_run_state_path(root, run).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(board, dict):
        return False
    attempts, events = board.get("attempts", []), board.get("events", [])
    if not isinstance(attempts, list) or not isinstance(events, list):
        return False
    first = next((a for a in attempts if isinstance(a, dict) and a.get("role", "worker") == "worker"), {})
    last = events[-1] if events else {}
    return _update_batch(rec, batch, run, first, isinstance(last, dict) and last.get("kind") == "STOP")


def sync_backflow(root: Path, owner_id: str, *, slot: str, batch_id: str, run: str, attempt: dict) -> None:
    """Handle pipeline backends that report launch results outside the local board."""
    with store.locked(partners_dir(root), name=_lock_name(owner_id, slot)):
        rec, _ = _read_record(root, owner_id, slot=slot)
        if _update_batch(rec, batch_id, run, attempt, False):
            _write_record(root, owner_id, rec, slot=slot)


def resolve_backflow(
    root: Path, owner_id: str, note_id: str, *, batch_id: str, actor: str,
    disposition: str, evidence: str | None = None, reason: str | None = None,
    resolved_run: str | None = None, resolved_sha: str | None = None,
    slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    actor = _validate_token(actor, "actor")
    if evidence is not None and not isinstance(evidence, str):
        raise ValueError("Evidence must be text")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("Reason must be text")
    if disposition not in DISPOSITIONS:
        raise ValueError("Invalid backflow disposition")
    if disposition == "adopted" and not evidence:
        raise ValueError("Adoption requires evidence")
    if disposition != "adopted" and not reason:
        raise ValueError("Deferring or dismissing requires a reason")
    if resolved_sha is not None and not re.fullmatch(r"[0-9a-fA-F]{7,64}", resolved_sha):
        raise ValueError("Invalid resolved SHA")
    with store.locked(partners_dir(root), name=_lock_name(owner_id, slot)):
        rec, _ = _read_record(root, owner_id, slot=slot)
        for note in rec["delivered_backflow"]:
            if note["id"] != note_id or note["batch_id"] != batch_id:
                continue
            fields = dict(status=disposition, disposition=disposition, actor=actor,
                          evidence=store.bounded_text(evidence) if evidence else None,
                          reason=store.bounded_text(reason) if reason else None,
                          resolved_run=resolved_run or note["delivered_run"], resolved_sha=resolved_sha)
            if note["status"] == "delivered":
                note.update(fields, resolved_at=store.timestamp())
                _write_record(root, owner_id, rec, slot=slot)
            elif any(note.get(k) != v for k, v in fields.items()):
                raise store.ConflictError("Backflow already resolved with a different receipt")
            return note
        raise store.ConflictError("Unknown or stale backflow delivery")


def requeue_backflow(
    root: Path, owner_id: str, note_id: str, *, batch_id: str, actor: str, reason: str,
    delivered_run: str | None = None, attempt: str | None = None, slot: str = DEFAULT_SLOT,
) -> dict:
    owner_id = _validate_owner_id(owner_id)
    actor = _validate_token(actor, "actor")
    if not isinstance(reason, str):
        raise ValueError("Reason must be text")
    reason = store.bounded_text(reason)
    with store.locked(partners_dir(root), name=_lock_name(owner_id, slot)):
        rec, _ = _read_record(root, owner_id, slot=slot)
        for note in rec["pending_backflow"] + rec["delivered_backflow"]:
            if note["id"] != note_id:
                continue
            pending = note["status"] == "pending"
            receipt = (note.get("history") or [{}])[-1] if pending else note
            if (receipt.get("batch_id") != batch_id or note["status"] not in ("pending", "delivered")
                    or (delivered_run is not None and receipt.get("delivered_run") != delivered_run)
                    or (attempt is not None and receipt.get("attempt") != attempt)):
                break
            if not pending:
                _requeue(rec, note, actor, reason)
                _write_record(root, owner_id, rec, slot=slot)
            return note
        raise store.ConflictError("Unknown, resolved or stale backflow delivery")
