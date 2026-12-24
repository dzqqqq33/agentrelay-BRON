"""Single-source-of-truth file-backed state machine for agent-relay."""
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import fcntl, hashlib, json, os, re, shutil, sys, tempfile
from copy import deepcopy
from pathlib import Path
from uuid import uuid4
SCHEMA_VERSION = 2
REQUESTS = ("NEED_DECISION", "READY_FOR_REVIEW", "BLOCKED")
REPLIES = ("ANSWER", "REVISE", "ACCEPT", "ESCALATE")
ACTIONS = REQUESTS + REPLIES + ("PAUSE", "STOP")
VERIFY_POLICIES = ("off", "ask", "auto")
HELPER_POLICIES = ("off", "readonly", "worktree")
MAX_IDEMPOTENCY = 100

class ConflictError(ValueError):
    def __init__(self, message, *, code='CONFLICT', field=None):
        self.code, self.field = code, field
        super().__init__(message)

def invalid(condition, message):
    if condition:
        raise ValueError(message)

def conflict(condition, message, **fields):
    if condition:
        raise ConflictError(message, **fields)

def bounded_text(value, limit=12000):
    text = str(value).strip()
    invalid(not 1 <= len(text) <= limit, f"Expected 1–{limit} characters. Reference longer evidence by path.")
    return text

def read_body():
    raw = sys.stdin.read(12001)
    invalid(len(raw) > 12000, "Input too long. Reference evidence by path.")
    return bounded_text(raw)

def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def fsync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(content.encode() if isinstance(content, str) else content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
            fsync_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)

def atomic_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')

def _normalize_steering(state):
    notes = state.get('steering', [])
    ids = (re.fullmatch(r'st-(\d+)', str(i.get('id'))) for i in notes)
    number = max((int(m[1]) for m in ids if m), default=0)
    for item in notes:
        if not item.get('id'):
            number += 1
            item['id'] = f'st-{number}'
        status = item.get('status') or 'queued'
        item['status'] = {'pending': 'queued', 'delivered': 'injected'}.get(status, status)
    return number

def inject_steering(state, notes, attempt_id, gate_seq):
    ids, now = [i["id"] for i in notes], timestamp()
    for item in notes:
        conflict(item["status"] != "queued", "Only queued steering can be injected")
        item.update(status="injected", delivered_in_attempt=attempt_id, delivered_at=now, delivered_gate_seq=gate_seq)
    audit(state, "steer_injected", attempt_id=attempt_id, ids=ids)
    return ids

def _bound_to(record, delivery):
    return record.get('delivery_seq') == delivery['seq'] and record.get('checkpoint_sha') == delivery.get('checkpoint_sha')

def _has_text(value):
    return isinstance(value, str) and bool(value.strip())

def _resolved(item, delivery):
    if item.get("status") not in ("injected", "addressed") or not _bound_to(item, delivery):
        return False
    decision, actor = item.get('disposition'), item.get('disposed_by')
    if decision == 'adopted':
        return actor == 'worker' and _has_text(item.get('evidence'))
    reason = _has_text(item.get('reason'))
    if decision == 'waived':
        return reason and actor in ('reviewer', 'user')
    c = item.get('confirmation')
    return (reason and decision in ('rejected', 'deferred') and actor == 'worker' and isinstance(c, dict)
            and _bound_to(c, delivery) and c.get('disposed_by') in ('reviewer', 'user')
            and c.get('disposition') == 'confirmed' and _has_text(c.get('reason')))

def unresolved_steering(state, delivery=None):
    if state.get("next") == "closed":
        return []
    last = (state.get('events') or [{}])[-1]
    delivery = delivery or (last if last.get('kind') == 'READY_FOR_REVIEW' else None)
    return [item for item in state.get("steering", []) if item.get("status") != "cancelled"
            and (delivery is None or not _resolved(item, delivery))]

def _validate_dispositions(state, actor, kind, entries):
    invalid(not isinstance(entries, list), "Steering dispositions require a list")
    invalid(entries and kind not in ('READY_FOR_REVIEW', 'ACCEPT'), 'Unexpected steering dispositions')
    last, notes = state['events'][-1], {i['id']: i for i in state.get('steering', [])}
    allowed = ('adopted', 'rejected', 'deferred') if actor == 'worker' else ('confirmed', 'waived')
    records = {}
    for entry in entries:
        invalid(not isinstance(entry, dict) or not _has_text(entry.get('id')), 'Expected steering object with id')
        sid, decision = entry['id'], entry.get('disposition')
        item = notes.get(sid)
        conflict(not item or item['status'] not in ('injected', 'addressed')
                 or (item.get('delivered_gate_seq') or 0) > last['seq'], f'Steering {sid} must be injected first')
        invalid(sid in records, f'Duplicate steering disposition for {sid}')
        invalid(decision not in allowed, f'{actor} steering disposition must be one of {allowed}')
        field = 'evidence' if decision == 'adopted' else 'reason'
        invalid(set(entry) != {'id', 'disposition', field} or not _has_text(entry.get(field)), f'Expected {field} for {sid}')
        conflict(decision == 'confirmed' and (item.get('disposition') not in ('rejected', 'deferred')
                 or not _bound_to(item, last)), f'Only a current rejection or deferral can be confirmed for {sid}')
        records[sid] = dict(entry, disposed_by=actor, **{field: bounded_text(entry[field])})
    return list(records.values())

def _bind_dispositions(state, records, delivery):
    index = {i['id']: i for i in state.get('steering', [])}
    for record in records:
        record.update(delivery_seq=delivery['seq'], checkpoint_sha=delivery.get('checkpoint_sha'))
        item = index[record['id']]
        if record['disposition'] == 'confirmed':
            item['confirmation'] = record
        else:
            for field in ('confirmation', 'reason', 'evidence'):
                item.pop(field, None)
            item.update(record)

def pending_steering(state):
    return [s for s in state.get("steering", []) if s.get("status") in (None, "", "pending", "queued")]

def latest_delivery_event(state):
    return next((e for e in reversed(state.get('events', [])) if e.get('kind') == 'READY_FOR_REVIEW'), None)

def verify_digest(cmd, policy, timeout_sec):
    payload = json.dumps({"cmd": cmd, "policy": policy, "timeout_sec": timeout_sec}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

def delivery_check(state, sha, revision):
    return next((v for v in reversed(state.get('verifications') or []) if sha and v.get('checkpoint_sha') == sha
                 and v.get('delivery_seq') == revision), None)

def session_labels(worker):
    keys = dict(origin='session_origin', sid='session_id', fork_from='fork_from_session', forked_from='forked_from_session')
    return [f'{k}={worker[v]}' for k, v in keys.items() if worker.get(v)]

def board(state):
    last = state['events'][-1]
    parts = [f"# {state['id']}", f"NEXT_TURN: {state['next']} · #{last['seq']} {last['kind']}",
             'Feedback {used}/{limit} · Worker: {worker} · Reviewer: {reviewer}'.format(**state)]
    if issue := state.get("issue"):
        parts.append(f"ISSUE: {issue}")
    labels = session_labels((state.get('participants') or {}).get('worker') or {})
    if pm := state.get('partner'):
        labels.append(f"partner={pm.get('owner_id', '-')}({pm.get('kind', 'main')})")
    if labels:
        parts.append('Session: ' + ' · '.join(labels))
    parts.append(f'Steering ({len(pending_steering(state))} queued, {len(unresolved_steering(state))} unresolved)')
    parts.extend('Steering [{id} {status}] {body}'.format(**i) for i in unresolved_steering(state))
    parts.extend(f"Active attempt {a['attempt_id']} PID {a.get('pid')}" for a in active_attempts(state))
    parts.extend(f"Helper {k} [{h['provider']}/{h['workspace_mode']}] {h['status']} landed={h.get('landed', False)}"
                 for k, h in state.get('helpers', {}).items())
    if checks := state.get('verifications'):
        parts.append('Verification {verify_id} · sha={checkpoint_sha:.8} · {policy} · {status}'.format(**checks[-1]))
    if ws := state.get('workspace'):
        parts.append(f"Workspace {ws['lifecycle']} · {ws.get('worktree_path', ws.get('root'))} · {ws.get('accepted_sha') or ''}")
    parts.extend(f"Checkpoint {c['rev']} {c.get('commit', '')} · {c['review']}" for c in state.get('checkpoints', []))
    for ev in state["events"]:
        sha_tag = f" · sha={ev['checkpoint_sha'][:8]}" if ev.get("checkpoint_sha") else ""
        parts.extend([f"## {ev['seq']} · {ev['actor']} · {ev['kind']}{sha_tag} · {ev['time']}", ev['body']])
    return "\n\n".join(parts) + "\n"

def commit(run, state):
    _normalize_steering(state)
    atomic_json(run / "state.json", state)
    atomic_write(run / "board.md", board(state))

def load(run):
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    _normalize_steering(state)
    return state

@contextmanager
def locked(run, name='.lock', nonblocking=False):
    run = Path(run)
    run.mkdir(parents=True, exist_ok=True)
    with (run / name).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield

@contextmanager
def edit(run):
    with locked(run):
        state = load(run)
        yield state
        commit(run, state)

def event(seq, actor, kind, body, **extra):
    return dict(seq=seq, time=timestamp(), actor=actor, kind=kind, body=bounded_text(body),
                **{k: v for k, v in extra.items() if v is not None})

def audit(state, kind, **details):
    log = state.setdefault("runtime_log", [])
    log.append(dict(seq=len(log) + 1, time=timestamp(), kind=kind, **details))

def _check_idempotency(state, request_id, operation, **params):
    if request_id is None:
        return
    invalid(not _has_text(request_id) or len(request_id) > 512, 'Invalid request_id')
    raw = json.dumps([operation, params], sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    cache = state.setdefault("idempotency", {})
    if request_id in cache:
        receipt = cache[request_id]
        conflict(receipt.get('sha256') != digest, 'Request parameters changed', code='IDEMPOTENCY_CONFLICT', field='request_id')
        conflict('result' not in receipt, 'Inspect pending operation', code='REQUEST_IN_PROGRESS', field='request_id')
        return receipt['result']
    completed = [k for k, v in cache.items() if "result" in v or "sha256" not in v]
    for old in completed[:1 - MAX_IDEMPOTENCY]:
        del cache[old]
    cache[request_id] = dict(sha256=digest, started_at=timestamp())

def _record_idempotency(state, request_id, result):
    if request_id:
        state["idempotency"][request_id]["result"] = deepcopy(result)

def active_attempts(state):
    return [a for a in state.get("attempts", []) if a["status"] in ("running", "claimed")]

def current_verification(state, v):
    last = state["events"][-1]
    return last["kind"] == "READY_FOR_REVIEW" and _bound_to(v, last)

def reconcile_verifications(run, state):
    from .runtime import pid_identity
    changed = False
    for record in state.get("verifications", []):
        if record.get("status") != "running":
            continue
        attempt = (record.get("attempts") or [{}])[-1]
        if attempt.get('owner_start') and pid_identity(attempt.get('owner_pid')) == attempt['owner_start']:
            continue
        attempt.update(status='unknown', outcome='unknown', finished_at=timestamp())
        record.update(status='unknown', outcome='unknown', finished_at=attempt['finished_at'], exit_code=None)
        receipt = state.get('idempotency', {}).get(attempt.get('request_id'))
        if receipt is not None and "result" not in receipt:
            receipt["result"] = dict(deepcopy(record), executed=False)
        audit(state, 'verify_unknown', verify_id=record['verify_id'], reason='Owner lost. Inspect verifier before rerun.')
        changed = True
    if changed:
        commit(run, state)

def sync_partner(run, state, mode=None):
    from . import config, partner, runtime
    meta = state.get('partner') or {}
    if not meta.get('owner_id'):
        return
    worker = (state.get('participants') or {}).get('worker') or {}
    sid = runtime._valid_session_str(worker.get('session_id') or state.get('session_id'))
    root = Path(meta['partner_root']) if meta.get('partner_root') else config.partner_root()
    kind = meta.get('kind') or ('fork' if worker.get('session_origin') == 'partner_fork' else 'main')
    args = dict(root=root, owner_id=str(meta['owner_id']), slot=meta.get('slot'), session_id=sid)
    with suppress(OSError, ValueError):
        if mode is None:
            partner.record_finish(**args, kind=kind, relay_run=str(Path(run).resolve()))
        elif mode == 'fork' or kind == 'fork':
            partner.record_launch(**args, kind='fork')
        elif mode == 'new':
            partner.record_launch(**args, provider=worker.get('provider'), relay_run=str(Path(run).resolve()))

def init_run(*, root, wt_root, brief, worker, reviewer, participants, runtime_config, limit=3, agy_reviewer=None,
             verify_policy='off', verify_cmd=None, verify_timeout=300, helper_policy='off', max_helpers_concurrent=3,
             max_helpers_total=6, helper_timeout=600, repo=None, worker_cwd=None, worktree=False, from_head=False,
             min_free_gib=1.0, scope_files=None, partner=None):
    from . import checkpoint
    invalid(limit < 0, "--limit must be nonnegative")
    invalid(verify_policy not in VERIFY_POLICIES, f'Invalid --verify-policy: {verify_policy}')
    invalid(helper_policy not in HELPER_POLICIES, f'Invalid --helper-policy: {helper_policy}')
    cmd = verify_cmd.strip() if verify_cmd else None
    invalid(verify_policy != 'off' and not cmd, '--verify-cmd is required when --verify-policy is ask or auto')
    digest = verify_digest(cmd, verify_policy, int(verify_timeout)) if verify_policy != 'off' else None
    parts_copy = deepcopy(participants) if isinstance(participants, dict) else {}
    wpart = parts_copy.get('worker')
    if isinstance(wpart, dict):
        for key in ('session_id', 'fork_from_session', 'forked_from_session', 'session_origin'):
            wpart.setdefault(key, None)
    run = root.parent.resolve() / root.name / str(uuid4())
    run.mkdir(parents=True, mode=0o700)
    state = dict(schema_version=SCHEMA_VERSION, id=run.name, worker=worker, reviewer=reviewer,
                 agy_reviewer=agy_reviewer, participants=parts_copy, limit=limit, used=0, next="worker",
                 events=[event(1, "user", "BRIEF", brief)], steering=[], verifications=[], helpers={}, attempts=[],
                 verify_config=dict(policy=verify_policy, cmd=cmd, timeout_sec=int(verify_timeout), config_digest=digest),
                 helper_policy=dict(mode=helper_policy,
                                    max_concurrent=max(1, int(max_helpers_concurrent)), max_total=max(1, int(max_helpers_total)),
                                    timeout_sec=max(10, int(helper_timeout))), runtime_log=[], idempotency={})
    optional = dict(session_id=(wpart or {}).get('session_id'), partner=partner, config=runtime_config or None)
    state.update({k: v for k, v in optional.items() if v is not None})
    state['scope_root'] = str((repo or worker_cwd or Path.cwd()).resolve())
    try:
        with locked(run):
            if worktree or scope_files:
                checkpoint.initialize(repo=repo, worker_cwd=worker_cwd, worktree=worktree, from_head=from_head,
                                      min_free_gib=min_free_gib, scope_files=scope_files or [], state=state, worktree_root=wt_root)
            commit(run, state)
    except Exception:
        if not (run / "state.json").exists():
            ws = state.get("workspace", {})
            if ws.get("mode") == "git" and ws.get("worktree_path"):
                with suppress(Exception):
                    checkpoint.git(ws["repo"], "worktree", "remove", "--force", ws["worktree_path"])
            shutil.rmtree(run, ignore_errors=True)
        raise
    return run

def _advance(state, entry, target):
    state['events'].append(entry)
    state.pop('issue', None)
    state['next'] = target
    if entry['kind'] in ('PAUSE', 'STOP'):
        audit(state, entry['kind'], gate_seq=entry['seq'] - 1)
        ws = state.get('workspace') or {}
        if target == 'closed' and ws.get('lifecycle') == 'active':
            ws.update(lifecycle='stopped', updated=timestamp())

def _accept(state, last, records):
    invalid(last['kind'] != 'READY_FOR_REVIEW', 'Acceptance requires a delivery for review')
    _bind_dispositions(state, records, last)
    ids = ', '.join(i['id'] for i in unresolved_steering(state, last))
    conflict(ids, f'Unresolved steering: {ids}. Revise, clear or confirm dispositions.')
    ws, sha = state.get('workspace'), last.get('checkpoint_sha')
    if sha and (state.get('verify_config') or {}).get('policy') in ('ask', 'auto'):
        status = (delivery_check(state, sha, last['seq']) or {}).get('status', 'missing')
        conflict(status not in ('pass', 'waived'), f'Verification gate for {sha[:8]} ({status}). Approve/pass or waive first.')
    if ws and ws['lifecycle'] == 'active':
        ws.update(lifecycle='accepted', updated=timestamp())
    if ws:
        ws.update({'accepted_' + k: last['checkpoint_' + k] for k in ('rev', 'sha') if 'checkpoint_' + k in last})
    return dict(accepted_sha=sha) if ws else {}

def _deliver(run, state, at, body, missing, records):
    from . import checkpoint
    meta = checkpoint.capture(run, state, at + 1, body, missing or [])[1] if state.get('workspace') else {}
    extra = dict(checkpoint_rev=meta.get('rev'), checkpoint_sha=meta.get('commit'))
    _bind_dispositions(state, records, dict(seq=at + 1, **extra))
    for item in state.get('steering', []):
        if item['status'] == 'injected' and (item.get('delivered_gate_seq') or 0) <= at:
            item.update(status='addressed', addressed_at_seq=at + 1)
    cfg = state.get('verify_config') or {}
    if cfg.get('policy') in ('ask', 'auto') and extra.get('checkpoint_sha'):
        checks = state.setdefault('verifications', [])
        vid, auto, now = f'v-{len(checks) + 1}', cfg['policy'] == 'auto', timestamp()
        checks.append(dict(cfg, verify_id=vid, delivery_seq=at + 1, checkpoint_sha=extra['checkpoint_sha'],
                           status='queued' if auto else 'pending_approval', created_at=now, approved_at=now if auto else None,
                           approved_by='preauthorized' if auto else None, attempts=[], outcome=None, exit_code=None,
                           log_path=None, finished_at=None, waived_reason=None))
        audit(state, 'verify_requested', verify_id=vid, sha=extra['checkpoint_sha'][:8], policy=cfg['policy'])
    return extra

def post_event(run, *, actor, at, kind, body, red=False, unbaselined=None, kill=False, grace=5., expected_sha=None,
               steer_dispositions=None, request_id=None):
    body = bounded_text(body)
    return _submit('post', **locals())

def cancel_run(run, *, action='PAUSE', grace=5., body='Cancelled by user', expected_attempt_id=None, hard_kill=True,
               require_attempt=False, expected_revision=None, request_id=None):
    return _submit('cancel', **locals())

def _post(run, state, actor, at, kind, body, red, kill, grace, expected_sha, unbaselined, steer_dispositions):
    last, turn = state['events'][-1], state['next']
    conflict(at != last['seq'] or turn == 'closed', 'Stale or closed handoff', code='STALE_REVISION', field='at')
    if expected_sha is not None:
        sha = last.get('checkpoint_sha') or (state.get('workspace') or {}).get('current')
        conflict(not re.fullmatch(r'[a-f0-9]{40}(?:[a-f0-9]{24})?', expected_sha) or sha != expected_sha,
                 'Checkpoint SHA changed', code='SHA_MISMATCH', field='expected_sha')
    records = _validate_dispositions(state, actor, kind, [] if steer_dispositions is None else steer_dispositions)
    invalid(red and kind not in REQUESTS, '--red applies to worker requests')
    invalid(kill and kind not in ('PAUSE', 'STOP'), '--kill applies only to PAUSE or STOP')
    invalid(unbaselined and (kind != 'READY_FOR_REVIEW' or state.get('workspace', {}).get('mode') != 'files'),
            '--unbaselined requires a registered file delivery')
    extra = {}
    if actor == 'user' and kind in ('PAUSE', 'STOP'):
        target = 'user' if kind == 'PAUSE' else 'closed'
    elif actor != turn:
        raise ConflictError(f'Next turn belongs to {turn}')
    elif actor == 'worker' and kind in REQUESTS:
        target = 'user' if red or kind == 'BLOCKED' else 'reviewer'
        if kind == 'READY_FOR_REVIEW':
            extra = _deliver(run, state, at, body, unbaselined, records)
    elif actor in ('reviewer', 'user') and kind in REPLIES:
        if actor == 'reviewer' and kind in ('ANSWER', 'REVISE'):
            invalid(kind == 'ANSWER' and last['kind'] != 'NEED_DECISION', 'Use REVISE or ACCEPT for a review')
            if state['used'] >= state['limit']:
                kind, body = 'ESCALATE', ('Feedback limit reached; escalating recommendation to user.\n' + body)[:12000]
            else:
                state['used'] += 1
        if kind == 'ACCEPT':
            extra = _accept(state, last, records)
        target = dict(ACCEPT='closed', ESCALATE='user').get(kind, 'worker')
    else:
        raise ValueError('Invalid event for this role and turn')
    entry = event(at + 1, actor, kind, body, steer_dispositions=records or None, **extra)
    _advance(state, entry, target)
    return dict(next=target, event=entry)

def _submit(operation, run, request_id, **params):
    if operation == 'cancel' and params['expected_revision'] is None:
        del params['expected_revision']
    from . import runtime
    with locked(run):
        state = load(run)
        verify = operation.startswith('verify')
        if verify:
            reconcile_verifications(run, state)
        cached = _check_idempotency(state, request_id, operation, **params)
        if cached is not None:
            return cached
        before, action, kill = state['next'], None, False
        if verify:
            result = dict(_decide(state, **params), run=str(run))
        elif operation.startswith('steer'):
            result = dict(_steer(state, **params), run=str(run), pending_count=len(pending_steering(state)))
        elif operation == 'cancel':
            action, aid, rev = params['action'], params['expected_attempt_id'], state['events'][-1]['seq']
            conflict(params.get('expected_revision', rev) != rev, 'Gate changed before cancellation',
                     code='STALE_REVISION', field='expected_revision')
            ids = [a['attempt_id'] for a in active_attempts(state)]
            conflict((aid is not None and ids != [aid]) or (params['require_attempt'] and ids and not aid),
                     'Active attempt changed', code='ATTEMPT_MISMATCH', field='expected_attempt_id')
            changed = before != 'closed' and (action == 'STOP' or before != 'user')
            if changed:
                _advance(state, event(rev + 1, 'user', action, params['body']), 'closed' if action == 'STOP' else 'user')
            kill = params['hard_kill']
            result = dict(run=str(run), action=action, hard_kill=kill, transitioned=changed, next=state['next'],
                          revision=rev + changed, cancelled=[], cancelled_helpers=[],
                          note='Dispatch stopped. Remote jobs must be cancelled separately.')
        else:
            result = _post(run, state, **params)
            action, kill = params['kind'], params['kill']
        if action in ('STOP', 'PAUSE'):
            for a in active_attempts(state):
                if a['status'] == 'claimed':
                    a['status'] = 'aborted_before_start'
        running = [a for a in active_attempts(state) if a['status'] == 'running']
        if operation == 'post' and state.get('config'):
            result['running'] = [a['pid'] for a in running]
        jobs = running if kill else []
        helpers = [h for h in state.get('helpers', {}).values() if kill and h.get('status') == 'running']
        closed = state if before != 'closed' and state['next'] == 'closed' else None
        if not jobs and not helpers:
            _record_idempotency(state, request_id, result)
        commit(run, state)
    if jobs or helpers:
        attempts, children = [[runtime.terminate_process(a, grace=params['grace']) for a in group]
                              for group in (jobs, helpers)]
        with edit(run) as fresh:
            stopped = {c['id'] for c in attempts + children if c['terminated']}
            for a in fresh.get('attempts', []):
                if a['attempt_id'] in stopped:
                    a['cancelled'] = True
            for h in fresh.get('helpers', {}).values():
                if h['helper_id'] in stopped:
                    h.update(status='cancelled', finished_at=timestamp())
            audit(fresh, 'hard_cancel', attempts=attempts, helpers=children)
            result.update(cancelled=attempts, cancelled_helpers=children)
            _record_idempotency(fresh, request_id, result)
    if closed:
        sync_partner(run, closed)
    return result

def steer_add(run, body, *, actor='user', resume=False, expected_revision=None, request_id=None):
    return _submit('steer', **locals())

def steer_clear(run, target, *, request_id=None):
    return _submit('steer_clear', **locals())

def _steer(state, target=None, **args):
    if target is not None:
        cleared = []
        for item in pending_steering(state):
            if target in ('all', item['id']):
                item.update(status='cancelled', cancelled_at=timestamp(), cancelled_by='user')
                cleared.append(item['id'])
        conflict(not cleared, f'No queued steering note matching {target!r}')
        audit(state, 'steer_clear', cleared=cleared)
        return dict(cleared=cleared)
    conflict(state['next'] == 'closed', 'Cannot steer a closed run')
    rev, text, queue = state['events'][-1]['seq'], bounded_text(args['body']), state.setdefault('steering', [])
    conflict(args['expected_revision'] not in (None, rev), 'Gate changed before steering',
             code='STALE_REVISION', field='expected_revision')
    sid = f'st-{_normalize_steering(state) + 1}'
    entry = dict(id=sid, time=timestamp(), actor=args['actor'], body=text, status='queued',
                 delivered_in_attempt=None, delivered_at=None, delivered_gate_seq=None, addressed_at_seq=None)
    queue.append(entry)
    audit(state, 'steer', steer_id=sid, preview=text[:120])
    if args['resume']:
        conflict(state['next'] != 'user', 'Cannot resume unless awaiting user')
        _advance(state, event(rev + 1, 'user', 'ANSWER', f'Resume and incorporate queued steering [{sid}]:\n{text}'), 'worker')
    return dict(steering=entry, next=state['next'], revision=state['events'][-1]['seq'], resumed=args['resume'])

def verify_approve(run, verify_id, *, expected_sha, approver='user', request_id=None):
    return _submit('verify_approve', **locals())

def verify_waive(run, verify_id, *, expected_sha, reason, approver='user', request_id=None):
    reason = bounded_text(reason, limit=2000)
    return _submit('verify_waive', **locals())

def verification_record(state, verify_id, expected_sha, optional=False):
    v = next((x for x in state.get('verifications', []) if x['verify_id'] == verify_id), None)
    invalid(not v, f'Unknown verification ID: {verify_id}')
    conflict(state['next'] == 'closed' or not current_verification(state, v), 'Stale verification delivery')
    conflict((not optional or expected_sha is not None) and v['checkpoint_sha'] != expected_sha, 'Verification SHA mismatch')
    return v

def _decide(state, verify_id, expected_sha, approver, reason=None):
    from .runtime import pid_identity
    v = verification_record(state, verify_id, expected_sha)
    status, result = v['status'], dict(verification=v)
    if reason:
        conflict(status in ('running', 'pass'), 'Cannot waive a running or passed verification')
        v.update(status='waived', waived_reason=reason)
        audit(state, 'verify_waived', verify_id=verify_id, sha=expected_sha[:8], reason=reason[:120])
    else:
        if status in ('queued', 'running', 'pass'):
            return dict(result, changed=False)
        conflict(status not in ('pending_approval', 'unknown', 'env_error', 'timeout', 'test_failed'),
                 f'Cannot approve verification in status={status}')
        att = (v.get('attempts') or [{}])[-1]
        conflict(status == 'unknown' and att.get('pid_start') and pid_identity(att.get('pid')) == att['pid_start'],
                 'Inspect the interrupted verifier before manual approval')
        v['status'], result['changed'] = 'queued', True
        audit(state, 'verify_approved', verify_id=verify_id, sha=expected_sha[:8], approver=approver)
    v.update(approved_by=approver, approved_at=timestamp())
    return result

def snapshot(state, after=0):
    return dict(state, events=[e for e in state["events"] if e["seq"] > after], revision=state["events"][-1]["seq"])
