"""Process containment, dispatch, receipt reconciliation and verification."""
from functools import lru_cache
import json, os, platform, re, shutil, signal, subprocess, sys, time
from pathlib import Path
from threading import Thread
from uuid import uuid4
from . import checkpoint, config, providers, verification
from .store import (_check_idempotency, _record_idempotency, reconcile_verifications, current_verification,
                    atomic_write, atomic_json, audit, board, bounded_text, commit, event, load, locked, inject_steering, edit,
                    pending_steering, unresolved_steering, timestamp, conflict, invalid, sync_partner, active_attempts,
                    verification_record)

POLL_INTERVAL = 0.25

@lru_cache(maxsize=1)
def _scope_probe():
    try:
        cmd = ['systemd-run', '--user', '--scope', '--quiet', '--', 'true']
        return bool(shutil.which('systemctl')) and not subprocess.run(cmd, capture_output=True, timeout=5).returncode
    except (OSError, subprocess.SubprocessError):
        return False

def scope_supported():
    return os.getenv('RELAY_NO_SYSTEMD_SCOPE') != '1' and platform.system() == 'Linux' and _scope_probe()

def scope_state(unit):
    try:
        p = subprocess.run(['systemctl', '--user', 'is-active', unit], capture_output=True, text=True, timeout=5)
        if p.stdout.strip() in ('active', 'activating', 'deactivating'):
            return 'active'
        if p.stdout.strip() in ('inactive', 'failed', 'dead') and p.returncode in (3, 4):
            return 'inactive'
    except (OSError, subprocess.SubprocessError):
        pass
    return 'unknown'

def pid_identity(pid):
    if not pid:
        return None
    path = Path(f'/proc/{pid}/stat')
    try:
        if path.exists():
            fields = path.read_text().rsplit(')', 1)[1].split()
            return fields[19] if fields[0] != 'Z' else None
        os.kill(pid, 0)
        # BSD kill(0) succeeds for zombies. Inspect state alongside the start token.
        cmd = ['ps', '-o', 'state=', '-o', 'lstart=', '-p', str(pid)]
        fields = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.split(maxsplit=1)
        if fields and fields[0].startswith('Z'):
            return None
        if len(fields) == 2:
            return fields[1].strip()
        os.kill(pid, 0)
    except (IndexError, ProcessLookupError, FileNotFoundError):
        return None
    except (OSError, subprocess.SubprocessError):
        return None if path.exists() else f'perm-{pid}'
    return f'alive-{pid}'

def process_liveness(record):
    unit, token = record.get('scope_unit'), pid_identity(record.get('pid'))
    scope = scope_state(unit) if unit else None
    alive = token is not None and (not record.get('pid_start') or token == record['pid_start'])
    status = 'alive' if alive or scope == 'active' else 'unknown' if scope == 'unknown' else 'exited'
    return dict(status=status, alive=status == 'alive', pid_alive=alive, scope_unit=unit, scope_state=scope)

def terminate_process(record, grace=5.):
    unit, pid, group = record.get('scope_unit'), record.get('pid'), record.get('pgid')
    rid = record.get('attempt_id') or record.get('helper_id') or record.get('verify_id')
    result = dict(id=rid, unit=unit, mode='systemd_scope' if unit else 'pgid_best_effort', terminated=False, status='unknown')
    if not unit and not (group and pid):
        return dict(result, mode='none', reason='No bound process group')
    def probe():
        if unit:
            return scope_state(unit)
        current = pid_identity(pid)
        if current is None:
            return 'inactive'
        return 'unknown' if record.get('pid_start') and record['pid_start'] != current else 'active'
    status, sent = probe(), 'already_exited'
    if not unit and status != 'active':
        return dict(result, reason='Process identity changed')
    for sig, delay in [('SIGTERM', grace), ('SIGKILL', 2 if unit else .2)]:
        if status != 'active':
            break
        try:
            if unit:
                cmd = ['systemctl', '--user', 'kill', '--signal=' + sig, '--kill-who=all', unit]
                subprocess.run(cmd, capture_output=True, timeout=10)
            else:
                os.killpg(group, getattr(signal, sig))
            sent, deadline = sig, time.monotonic() + delay
            while (status := probe()) == 'active' and time.monotonic() < deadline:
                time.sleep(.1)
        except ProcessLookupError:
            status = 'inactive'
        except (OSError, subprocess.SubprocessError):
            return dict(result, reason='Signal failed, inspect manually')
    if status == 'unknown':
        return dict(result, reason='Cannot confirm process identity or scope state')
    return dict(result, terminated=status == 'inactive', status='exited' if status == 'inactive' else 'alive', signal=sent)

def gate(state):
    return state["events"][-1]["seq"]

def _build_worker_prompt(run, state, gate_seq, pending_steer, stateless, *, first_turn=False):
    relay_cmd = f"{sys.executable} -m agent_relay.cli"
    lines = [f"Act as {state['worker']} worker ONLY for gate #{gate_seq}. Read {run}/state.json and {run}/board.md.",
             "When finished or blocked post ONCE then exit immediately:",
             f"printf '%s\\n' '<summary>' | {relay_cmd} post {run} --as worker --at {gate_seq} READY_FOR_REVIEW",
             "Or NEED_DECISION / BLOCKED. Add --red for human scope or policy decisions."]
    hp = state.get('helper_policy') or {}
    if hp.get('mode') in ('readonly', 'worktree'):
        lines.append(f"Helpers ({hp['mode']}): {relay_cmd} helper add {run} --name NAME --provider P --brief TASK. "
                     "Use helper wait and helper land to integrate.")
    meta = state.get('partner') or {}
    context = {k: meta[k] for k in ('inherit_handoff', 'backflow_notes') if meta.get(k)}
    if first_turn and context:
        lines.extend(['## Partner Context', json.dumps(context, ensure_ascii=False)])
    if stateless:
        lines.extend(['## Current Board Context (Stateless Handoff)', board(state)[:8000]])
    if pending_steer:
        lines.extend(['## User Steering Notes (unresolved)', 'Repeat --steer-disposition for each note, e.g. '
                      """--steer-disposition '{"id":"st-1","disposition":"adopted","evidence":"file or test"}'. """
                      'Use rejected or deferred with reason for reviewer confirmation.'])
        lines.extend('- [{id} {time}] {body}'.format(**i) for i in pending_steer)
    return '\n'.join(lines) + '\n'

def claim_attempt(run, state, role='worker'):
    directory = run / 'attempts' / str(uuid4())
    directory.mkdir(parents=True)
    part = (state.get('participants') or {}).get(role) or {}
    provider = part.get('provider') or (state.get('config') or {}).get('provider') or state.get('worker') or 'codex'
    resume = (providers.load_providers().get(provider) or {}).get('capabilities', {}).get('resume')
    sid = part.get('session_id') or (state.get('session_id') if role == 'worker' else None)
    expected = sid if resume else None
    fork = None if expected else part.get('fork_from_session')
    mode = 'resume' if expected else 'fork' if fork else 'new'
    a = dict(attempt_id=directory.name, gate_seq=gate(state), attempt_dir=str(directory), role=role, provider=provider,
             status='claimed', delivery='uncertain', expected=expected, fork_from=fork, session_mode=mode)
    state.setdefault('attempts', []).append(a)
    audit(state, 'dispatch', attempt_id=directory.name, role=role, provider=provider, session_mode=mode)
    commit(run, state)
    return a

def _extra_writable_roots(state, cwd):
    ws = state.get('workspace') or {}
    if ws.get('mode') != 'git':
        return []
    repo = Path(ws.get('repo') or cwd)
    try:
        common = (repo / checkpoint.rev(repo, '--git-common-dir')).resolve()
    except (ValueError, OSError, subprocess.SubprocessError):
        common = (repo / '.git').resolve()
    root = common if common and common.is_dir() else providers.detect_git_common_dir(cwd)
    return [root] if root else []

def _start(run, state, rec, directory, cwd, final, tag, **options):
    prompt = directory / 'prompt.md'
    argv, env, meta = providers.build_launch_spec(
        prompt=prompt.read_text(encoding='utf8'), prompt_file=prompt, final_file=final, run_dir=run, cwd=cwd,
        extra_writable_roots=_extra_writable_roots(state, cwd), **options)
    unit = f'relay-{run.name[:8]}-{tag}.scope' if scope_supported() else None
    prefix = ['systemd-run', '--user', '--scope', f'--unit={unit}', '--quiet', '--'] if unit else []
    proc = providers.spawn_cli(argv, cwd, env, directory, prefix=prefix)
    rec.update(status='running', pid=proc.pid, pid_start=pid_identity(proc.pid), pgid=None if unit else proc.pid,
               scope_unit=unit, launcher=os.getpid(), launcher_start=pid_identity(os.getpid()), started_at=timestamp(),
               stream_format=meta['stream_format'])
    if 'attempt_id' in rec:
        rec.update(delivery='sent', model=meta['model'], sandbox=meta['sandbox'], forked=meta.get('forked', False))
    return proc

def _finish(proc, rec, d, final, **receipt):
    try:
        code = proc.wait(timeout=rec.get('timeout_sec'))
    except subprocess.TimeoutExpired:
        receipt['timed_out'] = True
        terminate_process(rec, grace=3.)
        code = proc.wait()
    stream = providers.inspect_stream(rec['stream_format'], d / 'events.jsonl')
    if stream['final_text'] and not final.exists():
        atomic_write(final, stream['final_text'] + '\n')
    if 'attempt_id' in rec:
        receipt.update(session_id=stream['session_id'], final_path=str(final), stderr_path=str(d / 'stderr.log'))
    atomic_json(d / 'receipt.json', dict(receipt, exit_code=code, finished_at=timestamp(),
                stream_error=stream['error_message'] if stream['is_error'] else None))

def _forget(state, part, fork):
    state.pop('session_id', None)
    part['session_id'] = None
    if fork:
        part.update(last_failed_fork_from=fork, fork_from_session=None)

def _attempt(state, aid):
    return next(a for a in state['attempts'] if a['attempt_id'] == aid)

def launch_attempt(run, aid):
    with edit(run) as state:
        a = _attempt(state, aid)
        if a['status'] != 'claimed':
            return
        role, seq, d = a['role'], a['gate_seq'], Path(a['attempt_dir'])
        if state['next'] != role or gate(state) != seq:
            a['status'] = 'aborted_before_start'
            return audit(state, a['status'], attempt_id=aid)
        cfg, part = state['config'], state.setdefault('participants', {}).setdefault(role, {})
        provider = part.get('provider') or cfg.get('provider') or 'codex'
        pending = pending_steering(state) if role == 'worker' else []
        notes = unresolved_steering(state) if role == 'worker' else []
        resume, fork = a['expected'], a.get('fork_from')
        first = seq == 1 and not state.get('checkpoints')
        prompt = _build_worker_prompt(run, state, seq, notes, not (resume or fork), first_turn=first)
        atomic_write(d / 'prompt.md', prompt)
        try:
            child = _start(run, state, a, d, Path(cfg['cwd']), d / 'final.md', aid[:8], provider_name=provider,
                           sandbox=cfg.get('sandbox', 'workspace-write'), model=part.get('model') or cfg.get('model'),
                           effort=part.get('effort') or cfg.get('effort'), cmd_override=part.get('cmd') or cfg.get('cmd'),
                           extra_args=cfg.get('args') or [], resume_session_id=resume, fork_from_session=fork,
                           extra_env=dict(RELAY_HELPER_DEPTH='0', RELAY_ATTEMPT_ID=aid, RELAY_GATE_SEQ=str(seq)))
        except (OSError, ValueError) as exc:
            reason = config.redact_secrets(f'Failed to start worker: {exc}')
            with (d / 'stderr.log').open('a') as err:
                print(reason, file=err)
            if fork:
                _forget(state, part, fork)
            a.update(status='failed_to_start', delivery='failed', resumable=False, scope_unit=None)
            audit(state, 'failed_to_start', attempt_id=aid, reason=reason)
            return escalate(state, reason, d / 'stderr.log')
        if pending:
            a['delivered_steering'] = inject_steering(state, pending, aid, seq)
        audit(state, 'started', attempt_id=aid, provider=provider)
    _finish(child, a, d, d / 'final.md', attempt_id=aid, gate_seq=seq)

def _launcher(run, mode, key, directory, deadline=None):
    with (directory / 'launcher.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, '-m', 'agent_relay.runtime', mode, str(run), key], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                env=providers.ensure_pythonpath(dict(os.environ)))
    Thread(target=proc.wait, daemon=True).start()
    helper, until = mode == 'helper', time.monotonic() + 5
    while True:
        state = load(run)
        rec = state['helpers'][key] if helper else _attempt(state, key)
        if rec['status'] != 'claimed' or proc.returncode is not None or (helper and time.monotonic() >= until):
            return rec
        time.sleep(.05 if helper else remaining(deadline, POLL_INTERVAL))

def escalate(state, reason, evidence):
    state.update(next="user", issue=f"{reason} · {evidence}")
    audit(state, "escalated", reason=reason, evidence=str(evidence))

def helper_add(run, *, name, provider_name, brief, workspace_mode='inherit', model=None, cmd_override=None,
               sandbox=None, wt_root=None):
    invalid(int(os.environ.get("RELAY_HELPER_DEPTH", "0")) >= 1, "Recursive helper spawning is disabled (max depth=1)")
    invalid(not re.fullmatch(r'[\w-]{1,40}', name), 'Invalid helper name')
    invalid(workspace_mode not in ("inherit", "worktree"), "workspace_mode must be 'inherit' or 'worktree'")
    brief = bounded_text(brief)
    prov_spec = providers.get_provider(provider_name)
    with edit(run) as state:
        conflict(state['next'] in ('closed', 'user'), 'Cannot spawn helper while paused or closed')
        hp, helpers = state.get('helper_policy') or dict(mode='off'), state.setdefault('helpers', {})
        invalid(hp['mode'] == 'off', 'Helpers are disabled for this run (--helper-policy off)')
        invalid(hp['mode'] == 'readonly' and workspace_mode != 'inherit', 'Helper policy readonly requires --workspace inherit')
        conflict(name in helpers, f'Helper {name!r} already exists in this run')
        running = sum(h.get('status') in ('claimed', 'running') for h in helpers.values())
        conflict(running >= hp['max_concurrent'] or len(helpers) >= hp['max_total'], 'Helper limit reached')
        hid, hdir = str(uuid4()), run / "helpers" / name
        hdir.mkdir(parents=True, exist_ok=False)
        parent_ws, cfg = state.get("workspace") or {}, state.get("config") or {}
        if workspace_mode == "worktree":
            cwd, base_sha = checkpoint.create_helper_worktree(run, state, hid, wt_root or config.worktree_root())
            sandbox = sandbox or cfg.get("sandbox", "workspace-write")
        else:
            cwd = Path(parent_ws.get('worktree_path') or cfg.get('cwd') or state['scope_root'])
            base_sha = parent_ws.get('current') or parent_ws.get('base_commit')
        report_path = hdir / "report.md"
        atomic_write(hdir / 'prompt.md', f"Helper {name} for {run.name}, mode {workspace_mode}. "
                     f"Do NOT post to the main board or spawn helpers. Write findings to {report_path}.\n{brief}\n")
        helpers[name] = dict(helper_id=hid, name=name, parent_gate_seq=gate(state),
                             parent_attempt_id=os.environ.get("RELAY_ATTEMPT_ID"), provider=provider_name,
                             model=model or prov_spec.get("default_model"), cmd_override=cmd_override, sandbox=sandbox or 'safe',
                             stream_format=prov_spec["stream_format"], workspace_mode=workspace_mode, cwd=str(cwd),
                             worktree_path=str(cwd) if workspace_mode == 'worktree' else None, base_commit=base_sha,
                             head_commit=None, helper_dir=str(hdir), report_path=str(report_path), patch_path=None,
                             files=[], landed=False, landed_at=None, status="claimed",
                             pid=None, pgid=None, scope_unit=None, started_at=None, finished_at=None, exit_code=None,
                             timeout_sec=hp["timeout_sec"], brief_preview=brief[:160], error=None)
        audit(state, "helper_add", name=name, helper_id=hid, provider=provider_name, workspace=workspace_mode)
    return _launcher(run, 'helper', name, hdir)

def _launch_helper(run, name):
    with edit(run) as state:
        h = state['helpers'][name]
        if h['status'] != 'claimed':
            return
        if state['next'] in ('closed', 'user'):
            return h.update(status='cancelled', finished_at=timestamp())
        d, report = Path(h['helper_dir']), Path(h['report_path'])
        try:
            proc = _start(run, state, h, d, Path(h['cwd']), report, 'h-' + h['helper_id'][:8], provider_name=h['provider'],
                          sandbox=h['sandbox'], model=h.get('model'), cmd_override=h.get('cmd_override'),
                          extra_env=dict(RELAY_HELPER_DEPTH='1', RELAY_HELPER_NAME=name))
        except (OSError, ValueError) as exc:
            return h.update(status='failed', error=config.redact_secrets(str(exc)), finished_at=timestamp())
    _finish(proc, h, d, report, helper_id=h['helper_id'], name=name, timed_out=False)
    with edit(run) as state:
        reconcile_helpers(run, state)

def _launching(a):
    return a['status'] == 'running' and a.get('launcher_start') and pid_identity(a.get('launcher')) == a['launcher_start']

def reconcile_helpers(run, state):
    for h in state.get('helpers', {}).values():
        if h['status'] not in ('claimed', 'running'):
            continue
        d = Path(h['helper_dir'])
        if not (d / 'receipt.json').exists():
            if h['status'] == 'running' and not _launching(h) and process_liveness(h)['status'] == 'exited':
                h.update(status='failed', error='Helper launcher exited without receipt', finished_at=timestamp())
            continue
        try:
            r = json.loads((d / 'receipt.json').read_text())
            h.update(exit_code=r.get('exit_code'), finished_at=r.get('finished_at') or timestamp())
            if h.get('workspace_mode') == 'worktree':
                h.update(checkpoint.capture_helper_diff(run, state, h, d))
            error = f"Timed out after {h['timeout_sec']}s" if r.get('timed_out') else r.get('stream_error')
            if not error and h['exit_code'] != 0:
                error = f"Exited with code {h['exit_code']}"
            h.update(status='failed' if error else 'completed', error=error)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            h.update(status='failed', error=f'Invalid helper receipt or patch: {exc}')

def helper_wait(run, names=None, timeout=600):
    deadline = time.monotonic() + max(0, timeout)
    while True:
        with edit(run) as state:
            reconcile_helpers(run, state)
            helpers = state.get('helpers', {})
            targets = names or helpers
            missing = set(targets) - helpers.keys()
            invalid(missing, f"Unknown helper(s): {', '.join(missing)}")
            pending = [n for n in targets if helpers[n]['status'] in ('claimed', 'running')]
            if not pending:
                return {n: helpers[n] for n in targets}
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for helper(s): {', '.join(pending)}")
        time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))

def helper_kill(run, name, *, remove_worktree=False, grace=3.0):
    h = load(run).get('helpers', {}).get(name)
    invalid(not h, f'Unknown helper: {name}')
    term = terminate_process(h, grace=grace) if h['status'] == 'running' else None
    with edit(run) as state:
        rec = state['helpers'][name]
        if rec['status'] in ('claimed', 'running'):
            rec.update(status='cancelled', finished_at=timestamp())
        if remove_worktree and rec.get("workspace_mode") == "worktree":
            checkpoint.remove_helper_worktree(state["workspace"]["repo"], state["id"], rec)
            rec["worktree_path"] = None
        audit(state, "helper_kill", name=name, terminated=bool(term and term["terminated"]))
        return dict(helper=rec, termination=term)

def run_verification(run, verify_id, *, expected_sha=None, report_execution=False, request_id=None):
    with edit(run) as state:
        reconcile_verifications(run, state)
        cached = _check_idempotency(state, request_id, "verify_run", verify_id=verify_id,
                                    expected_sha=expected_sha, report_execution=report_execution)
        if cached is not None:
            return cached
        v = verification_record(state, verify_id, expected_sha, optional=True)
        if v['status'] != 'queued':
            result = dict(v, executed=False) if report_execution else dict(v)
            _record_idempotency(state, request_id, result)
            return result
        cfg, ws = state.get('verify_config') or {}, state.get('workspace') or {}
        conflict(any(v[k] != cfg.get(k) for k in ('cmd', 'policy', 'timeout_sec', 'config_digest')), 'Verification configuration changed')
        invalid(ws.get('mode') != 'git', 'Verification requires a Git workspace')
        aid, sha = str(uuid4()), v['checkpoint_sha']
        log = run / 'verifications' / f'{verify_id}_{aid[:8]}' / 'verify.log'
        log.parent.mkdir(parents=True)
        v.update(status='running', log_path=str(log))
        v['attempts'].append(dict(attempt_id=aid, started_at=timestamp(), status='running', owner_pid=os.getpid(),
                                  owner_start=pid_identity(os.getpid()), request_id=request_id))
        audit(state, 'verify_started', verify_id=verify_id, attempt_id=aid, sha=sha[:8])
    def current(s):
        return next(x for x in s['verifications'] if x['verify_id'] == verify_id)
    def started(pid):
        with edit(run) as fresh:
            rec = current(fresh)
            conflict(rec != v, 'Verification attempt changed')
            rec['attempts'][-1].update(pid=pid, pid_start=pid_identity(pid))
    try:
        with checkpoint.detached(ws['repo'], sha) as path:
            result = verification.execute(path, v['cmd'], v['timeout_sec'], log, started=started)
    except Exception as exc:
        result = dict(outcome='env_error', exit_code=None, error=f'Verification setup error ({type(exc).__name__})')
        log.write_text(result['error'] + '\n')
    with edit(run) as state:
        v, outcome = current(state), result['outcome']
        conflict(v['status'] != 'running' or v['attempts'][-1]['attempt_id'] != aid, 'Verification attempt changed')
        fields = dict(status=outcome, exit_code=result['exit_code'], finished_at=timestamp())
        v.update(result, **fields)
        v['attempts'][-1].update(fields)
        live = current_verification(state, v) and v['checkpoint_sha'] == sha and state['next'] == 'reviewer'
        audit(state, 'verify_finished', verify_id=verify_id, sha=sha[:8], outcome=outcome, is_current=live)
        if live and v['policy'] == 'auto' and outcome != 'pass':
            if outcome == 'test_failed' and state['used'] < state['limit']:
                state['used'] += 1
                tail = log.read_text(errors='replace')[-2000:] if log.exists() else ''
                body = f"Automated verification ({verify_id}, sha={sha[:8]}) failed (exit={v['exit_code']}).\nLog: {log}\n{tail}"
                state['events'].append(event(gate(state) + 1, 'reviewer', 'REVISE', body[:12000]))
                state['next'] = 'worker'
            else:
                escalate(state, f'Verification {verify_id} ended with {outcome}', log)
        result = dict(v, executed=True) if report_execution else dict(v)
        _record_idempotency(state, request_id, result)
        return result

def _valid_session_str(sid):
    text = sid.strip() if isinstance(sid, str) else ''
    return text if text and not re.search(r'^-|[\s\x00-\x1f]', text) else None

def reconcile(run, state):
    reconcile_verifications(run, state)
    reconcile_helpers(run, state)
    for a in active_attempts(state):
        d = Path(a['attempt_dir'])
        if not (d / 'receipt.json').exists() and _launching(a):
            continue
        part = state.setdefault('participants', {}).setdefault(a.get('role', 'worker'), {})
        spec = providers.get_provider(part.get('provider') or (state.get('config') or {}).get('provider') or 'codex')
        required = spec['capabilities'].get('resume') and spec['protocol'] == 'codex_exec'
        fork, expected = a.get('fork_from'), a.get('expected')
        mode = a.get('session_mode') or ('fork' if fork else 'resume' if expected else 'new')
        reason, evidence = None, d
        try:
            r = json.loads((d / 'receipt.json').read_text())
            invalid((r['attempt_id'], r['gate_seq']) != (a['attempt_id'], a['gate_seq']), 'Wrong receipt')
            sid, code = _valid_session_str(r.get('session_id')), r['exit_code']
            a.update(status='finished', delivery='sent', exit_code=code, resumable=False)
            if a.get('cancelled'):
                a['status'] = 'cancelled'
            elif code != 0:
                reason, evidence = f'Worker exited {code}', d / 'stderr.log'
            elif r.get('stream_error'):
                reason, evidence = f"Provider error: {r['stream_error']}", d / 'events.jsonl'
            elif mode == 'fork' and (not sid or sid == fork):
                reason = 'Fork failed: missing new session ID or reused parent session ID'
            elif required and not sid or mode == 'resume' and expected and sid != expected:
                reason = 'Missing or conflicting session ID'
            elif sid:
                part['session_id'] = state['session_id'] = a['resolved_session_id'] = sid
                a['resumable'] = True
                if mode == 'fork':
                    part.update(forked_from_session=fork, fork_from_session=None, session_origin='partner_fork')
                elif mode == 'new' and not part.get('session_origin'):
                    part['session_origin'] = 'relay_new'
                if mode != 'resume':
                    sync_partner(run, state, mode)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            reason = f'Invalid receipt: {exc}' if (d / 'receipt.json').exists() else 'Uncertain dispatch or missing launcher receipt'
            a['status'] = 'uncertain'
        if (reason and a['status'] == 'finished') or (mode == 'fork' and (reason or a.get('cancelled'))):
            _forget(state, part, fork)
            if mode == 'fork' and a['status'] == 'finished':
                a['fork_failed'] = True
        if not reason and not a.get('cancelled') and gate(state) == a['gate_seq']:
            reason = f"Worker exited {a['exit_code']} without advancing gate"
        audit(state, 'reconciled', attempt_id=a['attempt_id'], reason=reason)
        if reason and state['next'] not in ('user', 'closed'):
            escalate(state, reason, evidence)
        commit(run, state)

def remaining(deadline, interval):
    left = interval if deadline is None else deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Daemon expired. Reattach to the same run.")
    return min(left, interval)

def step(run, deadline=None):
    with locked(run):
        s = load(run)
        invalid(not s.get('config'), 'daemon requires an automatic run config')
        reconcile(run, s)
        turn, active = s['next'], bool(active_attempts(s))
        if turn in ('closed', 'user'):
            return active
        queued = [v for v in s.get('verifications', []) if v['status'] == 'queued' and current_verification(s, v)]
        if not queued and turn == 'worker':
            if active:
                return True
            a = claim_attempt(run, s)
        elif not queued:
            notifier = (s.get('participants') or {}).get('reviewer', {}).get('notifier')
            if not notifier or notifier.get('type') == 'manual':
                return True
            seq, notes = str(gate(s)), s.setdefault('notifications', {})
            if seq in notes:
                if notes[seq] == 'uncertain':
                    escalate(s, 'Uncertain reviewer notification', run / 'state.json')
                    commit(run, s)
                return True
            notes[seq] = 'uncertain'
            audit(s, 'notify', gate_seq=int(seq))
            commit(run, s)
    if queued:
        run_verification(run, queued[-1]['verify_id'])
    elif turn == 'worker':
        try:
            _launcher(run, 'attempt', a['attempt_id'], Path(a['attempt_dir']), deadline)
        except OSError:
            with edit(run) as state:
                attempt = _attempt(state, a['attempt_id'])
                if attempt['status'] == 'claimed':
                    attempt.update(status='failed_to_start', delivery='failed', resumable=False)
                    audit(state, 'failed_to_start', attempt_id=a['attempt_id'])
                    if gate(state) == attempt['gate_seq'] and state['next'] == 'worker':
                        escalate(state, 'Failed to start attempt launcher', Path(a['attempt_dir']))
            raise
    else:
        message = (f'Review relay {run}/state.json. Post once as reviewer --at {seq}. '
                   f'Steering: {len(pending_steering(s))} queued, {len(unresolved_steering(s))} unresolved.')
        timeout = remaining(deadline, 20)
        try:
            providers.notify_reviewer(notifier, message, timeout=timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return True
        with edit(run) as s:
            s['notifications'][seq] = 'sent'
            audit(s, 'notified', gate_seq=int(seq))
    return True

def daemon(run, timeout=3600):
    invalid(timeout < 0, "--timeout must be nonnegative")
    deadline = time.monotonic() + timeout if timeout else None
    with locked(run, ".watch-lock", nonblocking=True):
        while True:
            remaining(deadline, POLL_INTERVAL)
            if not step(run, deadline):
                print(f"NEXT_TURN: {load(run)['next']}", flush=True)
                return
            time.sleep(remaining(deadline, POLL_INTERVAL))
if __name__ == "__main__":
    launch = dict(attempt=launch_attempt, helper=_launch_helper, verify=run_verification)
    launch[sys.argv[1]](Path(sys.argv[2]), sys.argv[3])
