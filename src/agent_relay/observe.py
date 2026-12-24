"""Single-read board projections and bounded, redacted CLI views."""
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
import json, re, subprocess, time
from pathlib import Path
from shlex import quote
from . import checkpoint, panel, panel_io, providers, roles, runtime, store
from .verification import redact

_STREAM_CACHE = {}
ACTIVE = ('active', 'accepted', 'stopped')

def _safe(value):
    return panel_io.redact(value, panel_fields=False)

def _clip(text, limit=120):
    return ' '.join(redact(str(text or '')).split())[:limit]

def _read_bounded(path, max_bytes=200000, tail=False):
    with suppress(OSError):
        with Path(path).open('rb') as f:
            size = Path(path).stat().st_size
            if tail:
                f.seek(max(0, size - max_bytes))
            text = f.read(max_bytes).decode(errors='replace')
            if tail and size > max_bytes:
                text = text.partition('\n')[2]
            return dict(path=str(path), size=size, truncated=size > max_bytes, text=redact(text))

def _stderr_tail(path, lines=10, max_bytes=16384):
    return [s for s in (_read_bounded(path, max_bytes, True) or {}).get('text', '').splitlines() if s.strip()][-lines:]

def _event(row, data):
    typ = row.get('type', 'unknown')
    item = providers._mapping(row.get('item'))
    if typ in ('turn.completed', 'result'):
        data['turns'] += 1
        usage = providers._mapping(row.get('usage'))
        for k in data['usage']:
            value = usage.get(k) or (usage.get('cache_read_input_tokens') if k == 'cached_input_tokens' else 0)
            if isinstance(value, int):
                data['usage'][k] += value
    if typ == 'assistant':
        blocks = providers._mapping(row.get('message')).get('content') or []
        item = next((b for b in blocks if isinstance(b, dict)), {})
    name, args = item.get('name'), providers._mapping(item.get('input'))
    key = item.get('type', typ)
    text = item.get('text') or item.get('thinking') or name or row.get('message') or row.get('status') or typ
    kind = dict(agent_message='msg', text='msg', reasoning='think', thinking='think', tool_use='tool',
                system='thread', result='turn').get(key, str(key).split('.')[0])
    if typ in ('turn.failed', 'error') or row.get('is_error'):
        kind, text = 'error', row.get('result') or row.get('error') or text
        data['errors'].append(_clip(text))
    elif key == 'command_execution' or name == 'Bash':
        kind, text = 'cmd', item.get('command') or args.get('command')
        if typ in ('item.completed', 'assistant'):
            data['commands'].append(_clip(text))
    elif key == 'file_change' or name in ('Edit', 'Write', 'MultiEdit'):
        paths = [c.get('path') for c in item.get('changes') or [] if isinstance(c, dict)]
        paths.append(item.get('path') or args.get('file_path') or args.get('path'))
        files = [p for p in paths if isinstance(p, str)]
        data['touched_files'].extend(files)
        kind, text = 'file', ', '.join(files[:5])
    if typ != 'item.updated':
        data['recent'].append(dict(idx=data['total_events'], type=typ, kind=kind, summary=_clip(text)))

def parse_events(path, tail_n=10, *, use_cache=True, max_chunk_bytes=512 * 1024):
    path, tail_n = Path(path), max(1, min(200, tail_n))
    data = dict(exists=False, total_events=0, turns=0, usage=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0),
                commands=[], touched_files=[], errors=[], recent=[], subagent_calls=[], mtime=None, bytes_read=0)
    try:
        st = path.stat()
        stamp = st.st_ino, st.st_size, st.st_mtime_ns
        old, offset, saved = _STREAM_CACHE.get(path, (None, 0, None))
        if use_cache and old and old[0] == stamp[0] and (old == stamp or st.st_size > old[1]):
            data = deepcopy(saved)
        else:
            offset = 0
        start = max(offset, st.st_size - max_chunk_bytes)
        with path.open('rb') as f:
            f.seek(start)
            chunk = f.read(max_chunk_bytes) if not use_cache or old != stamp else b''
    except OSError:
        return data
    lines = chunk.splitlines(True)[int(start > offset):]
    offset = start + len(chunk) if chunk else offset
    if lines and not lines[-1].endswith(b'\n') and not list(providers._objects(path, lines[-1:])):
        offset -= len(lines.pop())
    lines = [line.decode(errors='replace') for line in lines]
    for row in providers._objects(path, lines):
        data['total_events'] += 1
        _event(row, data)
    data.update(exists=True, bytes_read=len(chunk), errors=data['errors'][-10:], recent=data['recent'][-200:],
                commands=data['commands'][-100:], touched_files=list(dict.fromkeys(data['touched_files']))[-2000:],
                mtime=datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec='seconds'))
    data['subagent_calls'] = providers.inspect_subagent_delegations(path, lines=lines, previous=data['subagent_calls'])
    if use_cache:
        if len(_STREAM_CACHE) >= 128 and path not in _STREAM_CACHE:
            _STREAM_CACHE.pop(next(iter(_STREAM_CACHE), None), None)
        _STREAM_CACHE[path] = stamp, offset, data
    return _safe(dict(data, recent=data['recent'][-tail_n:], commands=data['commands'][-tail_n:]))

def _fields(obj, names):
    return {k: obj.get(k) for k in names.split()}

def _process(a, names, end=None):
    end = end or a.get('finished_at')
    live = runtime.process_liveness(a) if 'gate_seq' in names or a.get('status') == 'running' else dict(status='exited', alive=False)
    out = dict(_fields(a, 'provider status ' + names), live=live, elapsed_sec=None)
    with suppress(ValueError, TypeError):
        delta = datetime.fromisoformat(end or store.timestamp()) - datetime.fromisoformat(a.get('started_at'))
        out['elapsed_sec'] = max(0, int(delta.total_seconds()))
    return out

def _summarize_helpers(state):
    keys = 'helper_id model workspace_mode exit_code error report_path patch_path'
    return [dict(_process(h, keys), name=n, files=h.get('files', []), landed=h.get('landed', False),
                 brief=h.get('brief_preview')) for n, h in state.get('helpers', {}).items()]

def run_detail(run_dir, tail_n=30, max_diff_bytes=200000):
    return run_status(run_dir, tail_n, diff_limit=max_diff_bytes)

def run_status(run_dir, tail_n=10, *, light=False, compute_files=True, diff_limit=None):
    run, tail_n = Path(run_dir).resolve(), max(1, min(tail_n, 200))
    s = store.load(run)
    events, attempts, checks = s['events'], s.get('attempts', []), s.get('verifications', [])
    last, worker = events[-1], (s.get('participants') or {}).get('worker') or {}
    ws, helpers = s.get('workspace') or {}, s.get('helpers', {})
    unresolved = [i['id'] for i in store.unresolved_steering(s)]
    out = dict(_fields(s, 'id next worker reviewer used limit partner'), run=str(run), revision=last['seq'],
               **_fields(worker, 'session_origin fork_from_session forked_from_session'),
               session_id=worker.get('session_id') or s.get('session_id'), brief=_clip(events[0]['body'].split('\n')[0], 80),
               last_kind=last['kind'], last_actor=last['actor'], last_time=last['time'], workspace=None,
               latest_attempt=None, pending_steering_count=len(store.pending_steering(s)),
               unresolved_steering_count=len(unresolved))
    if ws:
        keys = 'mode lifecycle repo accepted_sha sync_status last_sync_error'
        if not light:
            keys += ' worktree_path base_commit current landed_commit local_fs_verified'
        out['workspace'] = dict(_fields(ws, keys), changed_files=[])
        if compute_files and ws.get('mode') == 'git' and ws.get('lifecycle') in ACTIVE:
            with suppress(ValueError, OSError, subprocess.SubprocessError):
                out['workspace']['changed_files'] = checkpoint.changed_files(ws)
    if light:
        return _safe(dict(out, latest_attempt=_process(attempts[-1], 'attempt_id') if attempts else None,
                          helper_count=len(helpers), running_helpers=sum(h.get('status') == 'running' for h in helpers.values()),
                          pending_verify_count=sum(v.get('status') == 'pending_approval' for v in checks)))
    active, cps = store.active_attempts(s), s.get('checkpoints', [])
    sha = ws.get('accepted_sha') or (store.latest_delivery_event(s) or {}).get('checkpoint_sha')
    cp = next((c for c in reversed(cps) if not sha or c.get('commit') == sha), None)
    out.update(_fields(s, 'issue agy_reviewer'), participants=s.get('participants', {}), automatic=bool(s.get('config')),
               attempt_count=len(attempts), attempt_id=active[-1]['attempt_id'] if active else None, sync_status=ws.get('sync_status'),
               checkpoint_count=len(cps), latest_checkpoint=cp, locked_sha=sha, steering=s.get('steering', []),
               unresolved_steering_ids=unresolved, verify_config=s.get('verify_config', dict(policy='off')), verifications=checks,
               helper_policy=s.get('helper_policy', dict(mode='off')), helpers=_summarize_helpers(s), stream=None, stderr_tail=[],
               board_events=[dict(_fields(e, 'seq actor kind time checkpoint_sha'), preview=_clip(e['body'], 90))
                             for e in events[-tail_n:]])
    if attempts:
        a = attempts[-1]
        d = Path(a.get('attempt_dir') or run / 'attempts' / a['attempt_id'])
        receipt = {} if a.get('finished_at') else _read_bounded(d / 'receipt.json', 65536) or {}
        end = a.get('finished_at') or providers._mapping(receipt.get('text')).get('finished_at')
        keys = 'attempt_id gate_seq model sandbox session_mode pid scope_unit started_at exit_code'
        out.update(latest_attempt=dict(_process(a, keys, end), finished_at=end, cancelled=a.get('cancelled', False)),
                   stream=parse_events(d / 'events.jsonl', tail_n), stderr_tail=_stderr_tail(d / 'stderr.log'))
    if diff_limit is not None:
        out.update(full_events=events, runtime_log=s.get('runtime_log', [])[-30:], checkpoints=cps, diff=None)
        for v in checks:
            if v.get('log_path'):
                v['log_preview'] = _read_bounded(v['log_path'], 16000)
        if cp:
            d = Path(cp['review'])
            out['diff'] = dict(_fields(cp, 'rev commit'), review_md=_read_bounded(d / 'REVIEW.md', 60000),
                               changes_patch=_read_bounded(d / 'changes.patch', diff_limit),
                               incremental_patch=_read_bounded(d / 'incremental.patch', diff_limit))
    return _safe(out)

def list_runs(root, include_all=False):
    items, files = [], {}
    for path in Path(root).glob('*/state.json'):
        with suppress(ValueError, KeyError, OSError):
            row = run_status(path.parent, light=True)
            ws = row['workspace'] or {}
            if include_all or row['next'] != 'closed' or ws.get('lifecycle') in ACTIVE or ws.get('sync_status') == 'failed':
                items.append(row)
    items.sort(key=lambda r: r['last_time'] or '', reverse=True)
    for row in items:
        ws = row['workspace'] or {}
        for f in ws.get('changed_files', []):
            files.setdefault((ws['repo'], f), []).append(row['id'][:8])
    overlaps = [dict(repo=r, path=p, runs=ids) for (r, p), ids in sorted(files.items()) if len(ids) > 1]
    return dict(runs=items, overlaps=overlaps)

def format_list(data):
    lines = ['{id:.8} {next:10} #{revision} {worker} {running_helpers}/{helper_count} {brief}'.format(**r)
             for r in data['runs']]
    return '\n'.join(lines + ['OVERLAP {path} {runs} {repo}'.format(**o) for o in data['overlaps']]) or 'No matching relay runs.'

def format_status(info):
    lines = ['Run: {id} ({run})  next={next} #{revision} {last_kind}  {worker}/{reviewer}\n{brief}'.format(**info)]
    lines.extend(store.session_labels(info))
    keys = 'partner issue unresolved_steering_ids workspace latest_attempt helpers verifications'.split()
    lines.extend(f"{k}: {_clip(info[k], 300)}" for k in keys if info.get(k))
    stream = info.get('stream') or {}
    calls = stream.get('subagent_calls', [])
    if calls:
        parts = [f"{c.get('model')}/{c.get('reasoning_effort')}[{c.get('status')}]" for c in calls[:5]]
        lines.append(f"Subagents: {len(calls)} call(s) ({', '.join(parts)})")
    lines.extend('[{idx}] {kind} {summary}'.format(**e) for e in stream.get('recent', []))
    noise = r"^(WARNING: This thread is configured|- To (review requests|change the thread|disable approval prompts))"
    return '\n'.join(lines + [l for l in info.get('stderr_tail', []) if not re.match(noise, l.strip(), re.I)])

def tail_run(run_dir, follow=False, interval=1., last_n=15):
    seen = {}
    while True:
        info = run_status(run_dir, 200 if seen else last_n, compute_files=False)
        aid = (info['latest_attempt'] or {}).get('attempt_id', '')
        for key, rows, fmt in [('board', info['board_events'], '{actor} {kind} {preview}'),
                               (aid, (info['stream'] or {}).get('recent', []), '{kind} {summary}')]:
            for row in rows:
                idx = row.get('seq') or row['idx']
                if idx > seen.get(key, 0):
                    print(f'[{key[:8]}:{idx}]', fmt.format(**row), flush=True)
                    seen[key] = idx
        live = (info['latest_attempt'] or {}).get('live', {})
        if not follow or info['next'] == 'closed' and not live.get('alive'):
            return
        time.sleep(max(.2, interval))

def panel_action(st):
    status, pid = st['status'], st['panel_id']
    step = dict(ready_to_lock='lock-spec', spec_locked='execute', r2_challenge_required='challenge-r2',
                escalate_to_user='resolve-escalation').get(status)
    suffix = ' --choice CHOICE' if step == 'resolve-escalation' else ''
    if status in ('collecting_r1', 'collecting_round'):
        first, n = status == 'collecting_r1', st.get('current_round')
        received = st['r1_submissions'] if first else st['rounds'].get(str(n), {})
        todo = [a for a in st['profile']['analysts'] if a['role_id'] not in received]
        auto = [a['role_id'] for a in todo if a['provider'] not in ('host', 'manual')]
        step = 'arbitrate'
        if todo and (first or n):
            step = ('run-' if auto else 'submit-') + ('r1' if first else 'round')
            suffix = '' if first else f' --round {n}'
            if not auto:
                suffix += f" --role {quote(todo[0]['role_id'])} --file FILE"
            elif first:
                suffix += ' --roles ' + quote(','.join(auto))
    group = 'panel' if step != 'execute' and (step or status in ('paused', 'stopped')) else 'pipeline'
    return step, f"{group} {step or 'status'} {pid}{suffix}"

def _finish(lines, command, root):
    footer = '\nNext: relay ' + command + (' --state-root ' + quote(str(root)) if root else '')
    return redact('\n'.join(lines)).encode()[:max(0, 2047 - len(footer.encode()))].decode(errors='ignore') + footer

def panel_summary(root, operation, result, state_root=None):
    pid = result['panel_id']
    st = result if operation == 'init' else panel.load_panel(root, pid)
    directory, submissions = panel.panel_dir(root, pid), st['r1_submissions']
    prof = roles.WorkflowProfile.from_dict(st['profile'])
    lines = [f"panel_id: {pid} {st['status']} R1: {len(submissions)}/{len(prof.analysts)}",
             f"panel_dir: {directory} Lead: {prof.lead_analyst.role_id}"]
    for e in st.get('interventions', []):
        if e.get('round') and e['round'] == st.get('current_round'):
            lines.append("User question {id} -> {target} (user_answers): {text}".format(**e))
    for n, entries in st.get('rounds', {}).items():
        lines.extend(f"R{n} {rid}: {_clip(row['stance_summary'])}" for rid, row in entries.items())
    if operation == 'init':
        lines.append(format_roles_table(prof))
    else:
        arb = st.get('arbitration') or {}
        lines.append(f"Decision: {arb.get('decision')} {arb.get('adopted_approach')} r1/*.json" +
                     (' arbitration.md' if arb else '') + (' spec.md' if st.get('spec') else ''))
        lines.append(_clip((result.get('r2_summary') or {}).get('rationale')))
        for a in prof.analysts:
            rid = a.role_id
            if rid not in submissions:
                lines.append(f'Missing R1: {rid}')
                continue
            with suppress(ValueError, OSError, AttributeError, RecursionError):
                row = json.loads(panel_io.read_text(root, panel_io.r1_path(root, directory, rid)))
                lines.append(f"{rid} [{row.get('approach_id')}] {_clip(row.get('stance_summary'))} "
                             f"Risk: {_clip((row.get('risks') or [''])[0], 80)}")
    return _finish(lines, panel_action(st)[1], state_root)

def pipeline_summary(result, state_root=None):
    pid = result["panel_id"]
    package = result.get("review_package") or {}
    last = (result.get("rounds") or [{}])[-1]
    turn = result.get("next") or last.get("next_after_post")
    sha, revision = (result.get(k) or package.get(k) or last.get(k) for k in ('checkpoint_sha', 'revision'))
    verification = store.delivery_check(result, sha, revision) or package.get('verification') or {}
    gate = verification.get("status") or last.get("verification_status") or "-"
    verdict = result.get("verdict") or last.get("effective_verdict") or "-"
    lines = [f"panel_id: {pid}  status: {result['status']}", f"Run: {result['run_path']}",
             f"Next turn: {turn or '-'}  Revision: {revision or '-'}  Verdict: {verdict}",
             f"SHA: {sha or '-'}  Verification: {gate}"]
    for key, value in (("Guard", result.get("guard_note") or last.get("guard_note") or package.get("coverage_gap")),
                       ("Reason", result.get("reason")), ("Summary", last.get("summary")),
                       ("Review", package.get("review_md")), ("Patch", package.get("changes_patch"))):
        if value:
            lines.append(f"{key}: {_clip(value, 250)}")
    action = "review" if turn == "reviewer" and not package else "status"
    return _finish(lines, f"pipeline {action} {pid}", state_root)

def format_roles_table(prof):
    weights = prof.normalized_weights()
    lines = [f"{prof.name}  lead={prof.lead_analyst.role_id}"]
    for role in prof.all_roles().values():
        share = f"  {weights[role.role_id]:.2%}" if role.role_id in weights else ""
        lines.append(f"{role.role_id}  {role.provider}:{role.model or '-'}  effort={role.effort or '-'}  "
                     f"{role.authority}{share}  {role.dispatch_mode}")
    return "\n".join(lines)

def roles_summary(prof):
    weights, lead = prof.normalized_weights(), prof.lead_analyst.role_id
    data = dict(prof.to_dict(), normalized_weights=weights, lead_analyst=lead)
    for a in data["analysts"]:
        a.update(normalized_weight=round(weights[a["role_id"]], 6), is_lead=a["role_id"] == lead)
    return data
