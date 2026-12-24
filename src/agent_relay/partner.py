from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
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

def _slot(value):
    return DEFAULT_SLOT if value is None or isinstance(value, str) and not value.strip() else _validate_token(value, 'slot')

def _stem(value, label, size):
    prefix = re.sub('[^A-Za-z0-9._-]+', '_', value).strip('._-')[:size] or label
    return f"{prefix}_{hashlib.sha256(value.encode()).hexdigest()[:12]}"

def safe_owner_id(owner_id):
    return _stem(_validate_token(owner_id, 'owner_id'), 'owner', 48)

def partners_dir(root):
    return Path(root).expanduser().resolve() / 'partners'

def partner_path(root, owner_id, slot=DEFAULT_SLOT):
    slot = _slot(slot)
    suffix = '' if slot == DEFAULT_SLOT else '__' + _stem(slot, 'slot', 40)
    path = partners_dir(root) / f'{safe_owner_id(owner_id)}{suffix}.json'
    if path.is_symlink() or not path.resolve().is_relative_to(path.parent):
        raise ValueError('Unsafe partner path')
    return path

def partner_snapshot(raw, owner_id, fallback_provider=None, *, slot=DEFAULT_SLOT):
    owner_id, slot = _validate_token(owner_id, 'owner_id'), _slot(slot)
    if not isinstance(raw, dict) or raw.get('owner_id', owner_id) != owner_id or raw.get('slot', slot) != slot:
        raise ValueError('Invalid partner record or mismatched owner/slot')
    rec = dict(partner_session_id=None, active_relay_run=None, active_task=None, fork_sessions=[],
               pending_backflow=[], delivered_backflow=[], backflow_seq=0, inherit_handoff=None,
               previous_partner_session_id=None, previous_owner_id=None, updated_at=store.timestamp()) | raw
    rec.update(version=SCHEMA_VERSION, owner_id=owner_id, slot=slot,
               provider=raw.get('provider') or fallback_provider or 'codex')
    if not isinstance(rec['fork_sessions'], list):
        rec['fork_sessions'] = []
    seq = rec["backflow_seq"]
    if type(seq) is not int or seq < 0:
        raise ValueError("Invalid partner backflow counter")
    seen = set()
    for key in ("pending_backflow", "delivered_backflow"):
        if not isinstance(rec[key], list):
            raise ValueError(f"Invalid {key}")
        rec[key] = [dict(n) if isinstance(n, dict) else n for n in rec[key]]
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

_sid = runtime._valid_session_str

def _pid_alive(pid):
    return isinstance(pid, int) and pid > 0 and runtime.pid_identity(pid) is not None

def _read(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}

def _board(root, run):
    path = Path(run)
    if not path.is_absolute():
        root = Path(root).expanduser().resolve()
        path = root / 'runs' / run
        if not (path / 'state.json').is_file():
            path = root / run
    return _read(path if path.name == 'state.json' else path / 'state.json'), path

def _task_status(path):
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(65536).decode(errors='replace').strip()
    except OSError:
        return False, None
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        done = str(obj.get('status')).strip().lower() in _TERMINAL_TASK_STATES
        return done, _sid(obj.get('session_id') or obj.get('thread_id'))
    ids = filter(_sid, _SESSION_TOKEN_RE.findall(raw))
    return bool(_TERMINAL_LINE_RE.search(raw)), next(reversed(list(ids)), None)

def _task_live(task):
    if isinstance(task.get('pid'), int):
        return _pid_alive(task['pid'])
    try:
        start = datetime.fromisoformat(task['started_at'])
        elapsed = datetime.now(timezone.utc) - (start if start.tzinfo else start.replace(tzinfo=timezone.utc))
        return -5 <= elapsed.total_seconds() < TASK_GRACE_SECONDS
    except (ValueError, TypeError, KeyError):
        return False

def _active(a):
    return a['status'] == 'claimed' or runtime.process_liveness(a)['status'] != 'exited' or (
        a.get('launcher_start') and runtime.pid_identity(a.get('launcher')) == a['launcher_start'])

def _refresh(rec, board, path):
    reason = hint = None
    worker = (board.get('participants') or {}).get('worker') or {}
    if worker.get('session_origin') != 'partner_fork' and not rec['partner_session_id']:
        rec['partner_session_id'] = _sid(worker.get('session_id') or board.get('session_id'))
    if not board or board.get('next') == 'closed':
        rec['active_relay_run'] = None
    else:
        turn = board.get('next')
        if turn == 'worker' or any(map(_active, store.active_attempts(board))):
            reason, hint = 'relay_worker_active', f"Worker active. Use relay steer {path} '<note>'"
        else:
            reason, hint = 'relay_open_gate', f"Open {turn} gate. Use relay post {path} ... or relay steer {path} '<note>'"
    task = rec['active_task']
    if isinstance(task, dict):
        done, sid = _task_status(task['status_file']) if task.get('status_file') else (False, None)
        rec['partner_session_id'] = rec['partner_session_id'] or sid
        if not done and _task_live(task):
            return (reason, hint) if reason else ('active_task', 'Task active. Use a forked session.')
    rec['active_task'] = None
    return reason, hint

@contextmanager
def _transaction(root, owner, slot, provider=None, *, write=True, refresh=False):
    owner, slot = _validate_token(owner, 'owner_id'), _slot(slot)
    path = partner_path(root, owner, slot)
    with store.locked(path.parent, name=f'.{path.stem}.lock'):
        exists = path.exists()
        raw = json.loads(path.read_text(encoding='utf-8')) if exists else {}
        rec = partner_snapshot(raw, owner, provider, slot=slot)
        run = rec['active_relay_run']
        board, ref = _board(root, run) if run else ({}, None)
        if rec.get('active_backflow_batch') and run:
            _sync_active_batch(rec, board)
        reason, hint = _refresh(rec, board, ref) if refresh else (None, None)
        yield rec, dict(exists=exists, busy=bool(reason), busy_reason=reason, steer_hint=hint)
        if write or exists and rec != raw:
            rec['updated_at'] = store.timestamp()
            store.atomic_json(path, rec)

def show_partner(root, owner_id, *, slot=DEFAULT_SLOT):
    with _transaction(root, owner_id, slot, write=False, refresh=True) as (rec, info):
        return rec | info

def _records(root):
    return (_read(p) for p in partners_dir(root).glob('*.json') if not p.name.startswith('.') and not p.is_symlink())

def list_owner_slots(root, owner_id):
    owner = _validate_token(owner_id, 'owner_id')
    slots = {_slot(r.get('slot')) for r in _records(root) if r.get('owner_id') == owner}
    return [show_partner(root, owner, slot=s) for s in sorted(slots)]

def resolve_partner(root, owner_id, *, mode='relay', provider=None, slot=DEFAULT_SLOT):
    if mode not in RESOLVE_MODES:
        raise ValueError(f'Invalid partner mode {mode!r}')
    with _transaction(root, owner_id, slot, provider, write=False, refresh=True) as (rec, info):
        info.pop('exists')
        provider = provider or rec['provider']
        caps = providers.get_provider(provider).get('capabilities') or {}
        sid = _sid(rec['partner_session_id'])
        result = dict(info, owner_id=rec['owner_id'], slot=rec['slot'], mode=mode, provider=provider,
                      capabilities={k: bool(caps.get(k)) for k in ('resume', 'fork')}, session_id=None,
                      fork_from_session=None, partner_session_id=sid, active_relay_run=rec['active_relay_run'],
                      active_task=rec['active_task'], pending_backflow=[], inherit_handoff=None, action='new')
        if not sid:
            if rec['inherit_handoff'] and mode != 'panel_r1':
                return dict(result, action='new_with_handoff', reason='lazy_handoff_pending',
                            inherit_handoff=rec['inherit_handoff'])
            return dict(result, reason='panel_r1_no_partner_session' if mode == 'panel_r1' else 'no_partner_session')
        if not caps.get('resume'):
            return dict(result, reason='provider_no_resume')
        if mode in ISOLATED_MODES or info['busy']:
            if not caps.get('fork'):
                return dict(result, reason='provider_no_fork_fallback')
            reason = dict(debate='debate_isolated_r1', panel_r1='panel_r1_isolated').get(mode, info['busy_reason'])
            return dict(result, action='fork', reason=reason, fork_from_session=sid)
        return dict(result, action='resume', reason='partner_idle', session_id=sid, pending_backflow=rec['pending_backflow'])

def _bind(rec, kind, sid):
    if kind not in LAUNCH_KINDS:
        raise ValueError(f'Invalid session kind {kind!r}')
    if sid and kind == 'main':
        rec.update(partner_session_id=sid, fork_sessions=[s for s in rec['fork_sessions'] if s != sid])
    elif sid and sid != rec['partner_session_id'] and sid not in rec['fork_sessions']:
        rec['fork_sessions'].append(sid)

def record_launch(root, owner_id, *, kind='main', provider=None, session_id=None, relay_run=None,
                  task_ref=None, pid=None, status_file=None, consume_handoff=False, consume_backflow=False,
                  backflow_ids=None, attempt=None, slot=DEFAULT_SLOT):
    if provider is not None:
        providers.get_provider(provider)
    session_id = providers.validate_session_id(session_id, label='session_id')
    if pid is not None and (not isinstance(pid, int) or pid <= 0):
        raise ValueError('pid must be a positive integer')
    with _transaction(root, owner_id, slot, provider, refresh=True) as (rec, info):
        batch = None
        if kind == "main" and consume_backflow:
            pending = rec["pending_backflow"]
            selected = {n["id"] for n in pending} if backflow_ids is None else set(backflow_ids)
            if selected and (info["busy"] or (session_id and rec.get("partner_session_id") not in (None, session_id))):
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
        rec["provider"] = provider or rec["provider"]
        if kind == "main":
            if relay_run:
                rec['active_relay_run'] = str(relay_run)
            if task_ref or pid is not None or status_file:
                rec['active_task'] = dict(ref=str(task_ref or ''), pid=pid, started_at=store.timestamp(),
                                          status_file=str(status_file) if status_file else None)
            if consume_handoff:
                rec['inherit_handoff'] = None
        _bind(rec, kind, session_id)
    return dict(rec, backflow_batch=batch)

def record_finish(root, owner_id, *, kind='main', session_id=None, relay_run=None, task_ref=None,
                  backflow=None, clear_active=False, slot=DEFAULT_SLOT):
    sid = providers.validate_session_id(session_id, label='session_id')
    with _transaction(root, owner_id, slot) as (rec, _):
        _bind(rec, kind, sid)
        if kind == 'main':
            run, task = rec['active_relay_run'], rec['active_task']
            if clear_active or run and relay_run and Path(run).name == Path(relay_run).name:
                rec['active_relay_run'] = None
            if clear_active or task_ref is not None and isinstance(task, dict) and task.get('ref') == task_ref:
                rec['active_task'] = None
        elif backflow and backflow.strip():
            rec['backflow_seq'] += 1
            rec['pending_backflow'].append(dict(id=f"bf-{rec['backflow_seq']}", status='pending',
                                                time=store.timestamp(), session_id=sid,
                                                relay_run=str(relay_run) if relay_run else None,
                                                summary=store.bounded_text(backflow, limit=2000)))
    return rec

def prepare_handoff(root, *, old_owner, new_owner, summary=None, handoff_file=None, provider=None,
                    slot=DEFAULT_SLOT, all_slots=False):
    old, new = (_validate_token(o, 'owner_id') for o in (old_owner, new_owner))
    if old == new:
        raise ValueError('old_owner and new_owner must be different')
    if provider is not None:
        providers.get_provider(provider)
    summary = store.bounded_text(summary, limit=4000) if summary and summary.strip() else None
    slots = ([r['slot'] for r in list_owner_slots(root, old)] or [DEFAULT_SLOT]) if all_slots else [_slot(slot)]
    records = {}
    for name in slots:
        with ExitStack() as stack:
            # Stable ordering prevents simultaneous reverse handoffs from deadlocking.
            pair = {o: stack.enter_context(_transaction(root, o, name, write=o == new)) for o in sorted((old, new))}
            source, info = pair[old]
            rec = records[name] = pair[new][0]
            sid = _sid(source['partner_session_id'])
            rec.update(provider=provider or (source if info['exists'] else rec)['provider'],
                       partner_session_id=None, previous_partner_session_id=sid, previous_owner_id=old,
                       inherit_handoff=dict(from_owner_id=old, from_slot=name, from_session_id=sid,
                                            handoff_file=str(handoff_file) if handoff_file else None, summary=summary,
                                            created_at=store.timestamp()))
    if all_slots:
        return dict(old_owner=old, new_owner=new, all_slots=True, slots=slots, records=records)
    return records[slots[0]]

def reset_partner(root, owner_id, *, clear_handoff=False, slot=DEFAULT_SLOT):
    with _transaction(root, owner_id, slot) as (rec, _):
        if sid := _sid(rec['partner_session_id']):
            rec['previous_partner_session_id'] = sid
        rec.update(partner_session_id=None, active_relay_run=None, active_task=None)
        if clear_handoff:
            rec['inherit_handoff'] = None
    return rec

def list_forks(root, *, owner_id=None, slot=None):
    owner = _validate_token(owner_id, 'owner_id') if owner_id is not None else None
    slot = _slot(slot) if slot is not None else None
    primary, forks = set(), set()
    for rec in _records(root):
        if sid := _sid(rec.get('partner_session_id')):
            primary.add(sid)
        if (not owner or rec.get('owner_id') == owner) and (not slot or (rec.get('slot') or DEFAULT_SLOT) == slot):
            forks.update(filter(None, map(_sid, rec.get('fork_sessions') or [])))
    result = sorted(forks - primary)
    return dict(owner_id=owner, slot=slot, forks=result, fork_count=len(result), primary_count=len(primary))

def _requeue(rec: dict, note: dict, actor: str, reason: str) -> None:
    receipt = {key: note.pop(key) for key in ("batch_id", "delivered_run", "attempt", "delivered_at")}
    receipt.update(requeued_at=store.timestamp(), actor=actor, reason=reason)
    note.setdefault("history", []).append(receipt)
    note["status"] = "pending"
    rec["delivered_backflow"].remove(note)
    rec["pending_backflow"].append(note)

def _update_batch(rec: dict, batch: str, run: str, attempt: dict, stopped: bool):
    """Bind Turn 1 only. Never replay a delivery whose outcome is uncertain."""
    if attempt.get("gate_seq", 1) != 1 and not stopped:
        return
    aid = attempt.get("attempt_id")
    status = attempt.get("status")
    for note in list(rec["delivered_backflow"]):
        if (note["status"] != "delivered" or note["batch_id"] != batch
                or note["delivered_run"] != run or (aid and note["attempt"] not in (None, aid))):
            continue
        if aid and not note["attempt"]:
            note["attempt"] = aid
        if stopped or attempt.get("cancelled") or status in ("failed_to_start", "aborted_before_start", "cancelled"):
            _requeue(rec, note, "runtime", "STOP" if stopped else status or "cancelled")

def _sync_active_batch(rec, board):
    batch, run = rec['active_backflow_batch'], rec['active_relay_run']
    attempts, events = board.get("attempts", []), board.get("events", [])
    if not isinstance(attempts, list) or not isinstance(events, list):
        return False
    first = next((a for a in attempts if isinstance(a, dict) and a.get("role", "worker") == "worker"), {})
    last = events[-1] if events else {}
    return _update_batch(rec, batch, run, first, isinstance(last, dict) and last.get("kind") == "STOP")

def sync_backflow(root: Path, owner_id: str, *, slot: str, batch_id: str, run: str, attempt: dict) -> None:
    with _transaction(root, owner_id, slot, write=False) as (rec, _):
        _update_batch(rec, batch_id, run, attempt, False)

def resolve_backflow(root, owner_id, note_id, *, batch_id, actor, disposition, evidence=None, reason=None,
                     resolved_run=None, resolved_sha=None, slot=DEFAULT_SLOT):
    actor = _validate_token(actor, "actor")
    if any(v is not None and not isinstance(v, str) for v in (evidence, reason)):
        raise ValueError('Evidence and reason must be text')
    if disposition not in DISPOSITIONS:
        raise ValueError("Invalid backflow disposition")
    if not (evidence if disposition == 'adopted' else reason):
        raise ValueError('Adoption requires evidence' if disposition == 'adopted' else 'Missing reason')
    if resolved_sha is not None and not re.fullmatch(r"[0-9a-fA-F]{7,64}", resolved_sha):
        raise ValueError("Invalid resolved SHA")
    with _transaction(root, owner_id, slot, write=False) as (rec, _):
        for note in rec["delivered_backflow"]:
            if note["id"] != note_id or note["batch_id"] != batch_id:
                continue
            fields = dict(status=disposition, disposition=disposition, actor=actor,
                          evidence=store.bounded_text(evidence) if evidence else None,
                          reason=store.bounded_text(reason) if reason else None,
                          resolved_run=resolved_run or note["delivered_run"], resolved_sha=resolved_sha)
            if note["status"] == "delivered":
                note.update(fields, resolved_at=store.timestamp())
            elif any(note.get(k) != v for k, v in fields.items()):
                raise store.ConflictError("Backflow already resolved with a different receipt")
            return note
        raise store.ConflictError("Unknown or stale backflow delivery")

def requeue_backflow(root, owner_id, note_id, *, batch_id, actor, reason,
                     delivered_run=None, attempt=None, slot=DEFAULT_SLOT):
    actor = _validate_token(actor, "actor")
    if not isinstance(reason, str):
        raise ValueError("Reason must be text")
    reason = store.bounded_text(reason)
    with _transaction(root, owner_id, slot, write=False) as (rec, _):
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
            return note
        raise store.ConflictError("Unknown, resolved or stale backflow delivery")
