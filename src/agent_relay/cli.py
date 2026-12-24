"""Command-line entrypoint for agent-relay (`relay` / `agent-relay`)."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from . import __version__, checkpoint, config, demo, observe, panel, partner, pipeline, providers, roles, runtime, server, store

def _body_limit(value):
    limit = int(value)
    if limit < 0:
        raise argparse.ArgumentTypeError('Expected a non-negative character count')
    return limit

def format_show(run, state, view, args):
    path = run.resolve() / 'board.md'
    active = ', '.join((a['attempt_id'] for a in store.active_attempts(state)))
    notes = ', '.join((item['id'] for item in store.unresolved_steering(state)))
    lines = [f"Run: {run.name}", f"Next: {state['next']}  Revision: {view['revision']}", f"Active Attempt: {active or '-'}", f"Unresolved Steering: {notes or '-'}",
            f"Board Path: {path}"]
    for event in view['events']:
        body = event['body']
        if not args.full and len(body) > args.max_body_chars:
            body = body[:args.max_body_chars] + f"...(truncated; full in {path})"
        sha = event.get('checkpoint_sha')
        lines.append(f"#{event['seq']} {event['actor']} {event['kind']}" + (f" {sha}" if sha else ''))
        lines.append(body)
    return '\n'.join(lines)

def _wait_gate(run, after, timeout):
    until = time.monotonic() + timeout
    while True:
        state = store.load(run)
        if state['events'][-1]['seq'] > after or state['next'] == 'closed':
            print(json.dumps(store.snapshot(state, after), ensure_ascii=False))
            return
        if time.monotonic() >= until:
            raise TimeoutError('Deadline reached. Gate remains on the board.')
        time.sleep(min(1.0, max(0.05, until - time.monotonic())))

def arg(*flags, **options):
    return flags, options

REPO_ARG = arg('--repo', type=Path)
PROFILE_ARG = arg('--profile', type=Path)
JSON_ARG = arg('--json', dest='as_json', action='store_true')
RUN_ARG = arg('run', type=Path)
UNBASELINED_ARG = arg('--unbaselined', action='append', default=[])
GRACE_ARG = arg('--grace', type=float, default=5.0)
TIMEOUT_ARG = arg('--timeout', type=int, default=600)
SHA_ARG = arg('--sha', required=True)
REASON_ARG = arg('--reason', required=True)
ROOT_ARG = arg('--root', dest='partner_root', type=Path)
SLOT_ARG = arg('--slot', default='default')
ALL_SLOTS_ARG = arg('--all-slots', action='store_true')
KIND_ARG = arg('--kind', choices=('main', 'fork'), default='main')
BATCH_ARG = arg('--batch', required=True)
ACTOR_ARG = arg('--actor', required=True)
OWNER_ARG = arg('--owner', dest='owner_id')
OVERRIDE_ARG = arg('--override', action='append', default=[], help='hot-swap role fields: <role>=<provider>:<model>:<effort>:<weight> or <role>.<attr>=<val>')
STATE_ROOT_ARG = arg('--state-root', type=Path, default=None)
ROLE_ARG = arg('--role', required=True)

# Each path declares its help, subcommand destination and ordered arguments.
COMMANDS = {
    'init': ('initialize a new relay board (reads brief from stdin)', None, [arg('--worker', default='codex'), arg('--reviewer', default='manual'), '--worker-model',
        arg('--worker-effort', choices=providers.EFFORTS), '--reviewer-model', '--agy-reviewer', '--notify-cmd',
        arg('--sandbox', choices=providers.SANDBOX_MODES, default='workspace-write',
                help='worker sandbox mode (default: workspace-write; use danger only in trusted isolated envs)'),
        arg('--limit', type=int, default=3), arg('--worker-cwd', type=Path), '--worker-cmd', arg('--worker-arg', action='append', default=[]), '--worker-session',
        '--fork-session', '--partner', arg('--partner-slot', default='default'), arg('--partner-mode', choices=('relay', 'debate'), default='relay'), REPO_ARG,
        arg('--worktree', action='store_true'), arg('--from-head', action='store_true'), arg('--min-free-gib', type=float, default=1.0),
        arg('--scope-file', action='append', default=[]), arg('--verify-policy', choices=('off', 'ask', 'auto'), default='off'), '--verify-cmd',
        arg('--verify-timeout', type=int, default=300), arg('--helper-policy', choices=('off', 'readonly', 'worktree'), default='off'),
        arg('--max-helpers-concurrent', type=int, default=3), arg('--max-helpers-total', type=int, default=6), arg('--helper-timeout', type=int, default=600)]),
    'providers': ('list built-in and configured providers and their verification status', None, [arg('operation', nargs='?', choices=['check']), PROFILE_ARG,
        JSON_ARG]),
    'ls': ('list active/unmerged runs and cross-worktree overlaps', None, [arg('--all', action='store_true'), JSON_ARG]),
    'status': ('show live status and stream summary for a run', None, [RUN_ARG, arg('--tail', type=int, default=10), arg('--detail', action='store_true'), JSON_ARG]),
    'tail': ('stream board and worker events for a run', None, [RUN_ARG, arg('--follow', '-f', action='store_true'), arg('--interval', type=float, default=1.0),
        arg('-n', type=int, default=15)]),
    'show': ('summarize a run and its events', None, [JSON_ARG, arg('--full', action='store_true'), arg('--max-body-chars', type=_body_limit, default=1200), RUN_ARG,
        arg('--after', type=int, default=0)]),
    'post': ('advance a gate (reads body from stdin)', None, [RUN_ARG, arg('--as', dest='actor', required=True, choices=('worker', 'reviewer', 'user')),
        arg('--at', type=int, required=True), arg('--red', action='store_true'), UNBASELINED_ARG, arg('--kill', action='store_true'), GRACE_ARG,
        arg('--sha', dest='expected_sha'),
        arg('--steer-disposition', type=json.loads, action='append', metavar='JSON',
                help='repeat per injected id: READY_FOR_REVIEW adopted with evidence or rejected/deferred with reason, ACCEPT confirmed/waived with reason (keys: id, disposition, evidence or reason)'),
        arg('kind', choices=store.ACTIONS), '--request-id']),
    'wait': ('block until board advances past --after', None, [RUN_ARG, arg('--after', type=int, required=True), TIMEOUT_ARG]),
    'daemon': ('run automatic relay orchestrator loop', None, [RUN_ARG, arg('--timeout', type=int, default=3600)]),
    'steer': ('queue or clear non-interrupting soft-steering notes', None, [RUN_ARG, arg('message', nargs='?'), arg('--resume', action='store_true'),
        arg('--clear', metavar='ID|all'), arg('--expected-revision', type=int), '--request-id']),
    'cancel': ('pause/stop a run and hard-cancel scoped worker & helper trees', None, [RUN_ARG, arg('--action', choices=('PAUSE', 'STOP'), default='PAUSE'),
        GRACE_ARG, arg('--reason', default='Cancelled by user'), arg('--attempt-id', '--expected-attempt-id'),
        arg('--logical-only', action='store_true', help='stop dispatch without signalling live processes'), '--request-id']),
    'checkpoint': ('capture manual checkpoint', None, [RUN_ARG, UNBASELINED_ARG]),
    'register-file': ('register file for non-Git fallback workspace', None, [RUN_ARG, arg('path', type=Path)]),
    'rollback': ('recover or reset worktree to a checkpoint', None, [RUN_ARG, arg('--to', required=True), arg('--apply', action='store_true', exclusive=True),
        arg('--dest', type=Path, exclusive=True)]),
    'land': ('apply ONLY the accepted checkpoint SHA onto target branch', None, [RUN_ARG, '--commit-msg', '--sync-cmd', arg('--clean', action='store_true'),
        arg('--dry-run', action='store_true'), arg('--retry-sync', action='store_true'), arg('--verify-cmd', exclusive=True),
        arg('--approve-reverify', action='store_true', help='authorize configured ask command on a moved target', exclusive=True),
        arg('--skip-reverify', action='store_true', help='record a manual candidate verification waiver', exclusive=True), '--skip-reverify-reason',
        arg('--sync-timeout', type=float, default=300)]),
    'workspace': ('manage workspace lifecycle', 'operation', []),
    'workspace mark': (None, None, [RUN_ARG, arg('--status', required=True, choices=('merged', 'archived'))]),
    'workspace clean': (None, None, [RUN_ARG, arg('--force', action='store_true')]),
    'gc': ('clean old merged/archived worktrees', None, [arg('--older-than', type=int, required=True)]),
    'verify': ('approve, waive, or run out-of-lock SHA-bound verification gates', 'vop', []),
    'verify approve': (None, None, [RUN_ARG, 'verify_id', SHA_ARG, arg('--no-run', action='store_true'), '--request-id']),
    'verify waive': (None, None, [RUN_ARG, 'verify_id', SHA_ARG, REASON_ARG, '--request-id']),
    'verify run': (None, None, [RUN_ARG, 'verify_id', '--sha', '--request-id']),
    'helper': ('spawn, wait, inspect, land, or kill depth-1 subagent helpers', 'hop', []),
    'helper add': (None, None, [RUN_ARG, arg('--name', required=True), arg('--provider', required=True), '--model', arg('--cmd', dest='cmd_override'),
        arg('--workspace', choices=('inherit', 'worktree'), default='inherit'), arg('--sandbox', choices=providers.SANDBOX_MODES), '--brief']),
    'helper status': (None, None, [RUN_ARG, JSON_ARG]),
    'helper wait': (None, None, [RUN_ARG, '--names', TIMEOUT_ARG]),
    'helper diff': (None, None, [RUN_ARG, 'name']),
    'helper land': (None, None, [RUN_ARG, 'name']),
    'helper kill': (None, None, [RUN_ARG, 'name', arg('--remove-worktree', action='store_true')]),
    'partner': ('manage 1:1 long-lived partner session bindings, forks, and handoffs', 'pop', []),
    'partner resolve': ('resolve resume/fork/new/handoff action for an owner', None, [ROOT_ARG, 'owner_id', SLOT_ARG,
        arg('--mode', choices=('relay', 'dispatch', 'debate', 'panel_r1', 'review', 'handoff'), default='relay'), '--provider', JSON_ARG]),
    'partner show': ('show partner record and live busy state', None, [ROOT_ARG, 'owner_id', SLOT_ARG, ALL_SLOTS_ARG, JSON_ARG]),
    'partner record-launch': ('record a main or fork session launch', None, [ROOT_ARG, 'owner_id', SLOT_ARG, KIND_ARG, '--provider', '--session-id', '--relay-run',
        '--task-ref', arg('--pid', type=int), '--status-file', arg('--consume-handoff', action='store_true'), arg('--consume-backflow', action='store_true'),
        arg('--backflow-id', action='append'), '--attempt']),
    'partner backflow': ('track and recover individual partner summaries', 'bf_action', []),
    'partner backflow list': (None, None, [ROOT_ARG, 'owner_id', SLOT_ARG]),
    'partner backflow resolve': (None, None, [ROOT_ARG, 'owner_id', SLOT_ARG, 'note_id', BATCH_ARG, ACTOR_ARG, arg('--reason', required=False),
        arg('disposition', choices=partner.DISPOSITIONS), '--evidence', '--resolved-run', '--resolved-sha']),
    'partner backflow requeue': (None, None, [ROOT_ARG, 'owner_id', SLOT_ARG, 'note_id', BATCH_ARG, ACTOR_ARG, REASON_ARG, '--delivered-run', '--attempt']),
    'partner record-finish': ('record completion of a main or fork session', None, [ROOT_ARG, 'owner_id', SLOT_ARG, KIND_ARG, '--session-id', '--relay-run',
        '--task-ref', '--backflow', arg('--clear-active', action='store_true')]),
    'partner prepare-handoff': ('prepare lazy handoff from old owner to new owner', None, [ROOT_ARG, arg('--old-owner', required=True),
        arg('--new-owner', required=True), SLOT_ARG, ALL_SLOTS_ARG, '--summary', '--handoff-file', '--provider']),
    'partner reset': ('reset primary partner binding while preserving fork history', None, [ROOT_ARG, 'owner_id', SLOT_ARG,
        arg('--clear-handoff', action='store_true')]),
    'partner list-forks': ('list disposable fork sessions (all_forks - all_primaries)', None, [ROOT_ARG, OWNER_ARG, arg('--slot', default=None), JSON_ARG]),
    'roles': ('inspect declarative role/model/effort/weight profiles & overrides', 'rop', []),
    'roles show': ('display resolved workflow profile', None, [PROFILE_ARG, OVERRIDE_ARG, JSON_ARG]),
    'roles save-default': ('save a reusable TOML profile', None, [PROFILE_ARG, OVERRIDE_ARG, JSON_ARG, arg('--output', type=Path)]),
    'panel': ('multi-agent blind analysis, tiered arbitration, and spec locking', 'nop', []),
    'panel init': ('initialize a new blind analysis panel', None, [STATE_ROOT_ARG, arg('--mode', choices=('standard', 'research'), default='standard'),
        arg('--min-debate-rounds', type=int, choices=range(1, 6)), arg('--brief', required=True), arg('--repo', type=Path, required=True), OWNER_ARG, PROFILE_ARG,
        arg('--override', action='append', default=[]), '--verify-cmd', '--panel-id', arg('--approaches', action='append', default=[]),
        arg('--default-approach-id', default=None), JSON_ARG]),
    'panel submit-round': ("record one analyst's debate response", None, [STATE_ROOT_ARG, 'panel_id',
        arg('--round', dest='round_number', type=int, choices=range(2, 6), required=True), JSON_ARG, arg('--file', type=Path, required=True), ROLE_ARG,
        '--checked-by']),
    'panel run-round': ('run pending external analysts', None, [STATE_ROOT_ARG, 'panel_id',
        arg('--round', dest='round_number', type=int, choices=range(2, 6), required=False), JSON_ARG, arg('--roles', action='append')]),
    'panel submit-r1': ('submit validated R1 JSON for a role (e.g. host)', None, [STATE_ROOT_ARG, 'panel_id', '--checked-by', ROLE_ARG,
        arg('--file', dest='json_file', type=Path, required=True), '--session-id', JSON_ARG]),
    'panel run-r1': ('run non-host R1 analysts in parallel (blind)', None, [STATE_ROOT_ARG, 'panel_id', arg('--roles', action='append', default=[]), JSON_ARG]),
    'panel arbitrate': ('run tiered evidence-weighted arbitration', None, [STATE_ROOT_ARG, 'panel_id', arg('--auto-r2', action='store_true'), JSON_ARG]),
    'panel challenge-r2': ("run or ingest Lead's Round-2 verification", None, [STATE_ROOT_ARG, 'panel_id', '--checked-by',
        arg('--file', dest='response_file', type=Path), JSON_ARG]),
    'panel resolve-escalation': ('resolve an escalated panel', None, [STATE_ROOT_ARG, 'panel_id', arg('--choice', choices=('lead', 'challenger'), required=True),
        '--approach-id', arg('--note', default=''), JSON_ARG]),
    'panel lock-spec': ('lock immutable spec.json/spec.md with SHA-256 digest', None, [STATE_ROOT_ARG, 'panel_id', JSON_ARG]),
    'panel status': ('show panel state', None, [STATE_ROOT_ARG, 'panel_id', JSON_ARG]),
    'panel show': (None, None, [STATE_ROOT_ARG, 'panel_id', JSON_ARG]),
    'pipeline': ('execute locked spec in worktree and run read-only final review', 'xop', []),
    'pipeline execute': ('run Executor on locked spec via agent-relay', None, [STATE_ROOT_ARG, 'panel_id', REPO_ARG,
        arg('--sandbox', choices=('safe', 'workspace-write', 'danger')), arg('--verify-policy', choices=('off', 'ask', 'auto')), '--verify-cmd',
        arg('--override', action='append', default=[]), '--relay-bin', arg('--timeout', type=int, default=None), JSON_ARG]),
    'pipeline attach': ('attach to an existing execution run without re-initializing', None, [STATE_ROOT_ARG, 'panel_id', '--relay-bin',
        arg('--timeout', type=int, default=None)]),
    'pipeline audit-delegation': ('audit native subagent delegation in latest attempt stream', None, [STATE_ROOT_ARG, 'panel_id', '--relay-bin']),
    'pipeline review': ('run automated read-only CLI Reviewer (with REVISE loop)', None, [STATE_ROOT_ARG, 'panel_id',
        arg('--auto-approve-verify', action='store_true'), arg('--auto-land', action='store_true'), arg('--max-rounds', type=int, default=3), '--commit-msg',
        arg('--override', action='append', default=[]), '--relay-bin', arg('--timeout', type=int, default=None), JSON_ARG]),
    'pipeline status': ('inspect combined panel & relay execution status', None, [STATE_ROOT_ARG, 'panel_id', '--relay-bin', JSON_ARG]),
    'serve': ('launch zero-dependency loopback web dashboard', None, [arg('--run', dest='run_id', exclusive=True), arg('run', nargs='?', type=Path, exclusive=True),
        arg('--port', type=int, default=None), arg('--open', dest='open_browser', action='store_true'),
        arg('--panel-control', action='store_true', help='enable authenticated human interventions on overview panels only'), arg('--readonly', action='store_true')]),
    'demo': ('run zero-API-key offline end-to-end demo', None, [arg('--keep', action='store_true')]),
}

def build_parser():
    parser = argparse.ArgumentParser(prog='relay', description='File-backed Git worktree relay')
    parser.add_argument('--version', action='version', version=f'agent-relay {__version__}')
    branches = {'': parser.add_subparsers(dest='command', required=True)}
    for path, (help_text, dest, arguments) in COMMANDS.items():
        parent, _, name = path.rpartition(' ')
        command = branches[parent].add_parser(name, help=help_text)
        if dest:
            branches[path] = command.add_subparsers(dest=dest, required=True)
        group = None
        for item in arguments:
            flags, options = arg(item) if isinstance(item, str) else item
            if options.get('exclusive'):
                group = group or command.add_mutually_exclusive_group()
                group.add_argument(*flags, **{k:v for k, v in options.items() if k != 'exclusive'})
            else:
                command.add_argument(*flags, **options)
    return parser

def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))

def main(argv=None):
    args = build_parser().parse_args(argv)
    runs_root = config.runs_root()
    wt_root = config.worktree_root()
    try:
        if args.command == 'providers':
            if args.operation == 'check':
                prof = roles.load_profile(args.profile)
                rows = [providers.check_role(role) for role in (*prof.analysts, prof.executor, prof.reviewer)]
                if args.as_json:
                    emit(rows)
                else:
                    for row in rows:
                        keys = ' '.join((f"{k}={v}" for k, v in row['keys'].items()))
                        print((f"{row['role_id']} {row['provider']} transport={row['transport']} "
                              f"fallback_from={row['fallback_from'] or '-'} "
                              f"cli={row['cli'] or '-'}:{row['cli_status']} {keys} {row['advice']}").rstrip())
                return 0
            provs = providers.load_providers()
            if args.as_json:
                emit(provs)
            else:
                print(f"{'PROVIDER':<12} {'CLI':<10} {'RESUME':<7} {'FORK':<6} {'STATUS':<20} {'MODEL':<18} NOTES")
                print('-' * 105)
                for name, sp in sorted(provs.items()):
                    caps = sp.get('capabilities') or {}
                    res_s = 'yes' if caps.get('resume') else 'no'
                    frk_s = 'yes' if caps.get('fork') else 'no'
                    print((f"{name:<12} {sp['cli'] or '-':<10} {res_s:<7} {frk_s:<6} "
                        f"{sp['verification_status']:<20} {sp.get('default_model') or '-':<18} {sp['notes']}"))
        elif args.command == 'init':
            extra_args = providers.validate_extra_args(args.worker_arg)
            w_prov = args.worker if args.worker in providers.load_providers() else 'generic'
            w_spec = providers.get_provider(w_prov)
            if w_spec['protocol'] == providers.HTTP_PROTOCOL:
                raise ValueError('HTTP is read-only. Select a tool CLI worker such as codex or deepseek via Claude Code.')
            w_caps = w_spec.get('capabilities') or {}
            if args.worker_effort:
                providers.translate_effort(w_prov, args.worker_effort)
            worker_session = providers.validate_session_id(args.worker_session, label='--worker-session')
            fork_from_session = providers.validate_session_id(args.fork_session, label='--fork-session')
            if worker_session is not None and fork_from_session is not None:
                raise ValueError('--worker-session and --fork-session are mutually exclusive')
            if worker_session is not None and (not w_caps.get('resume', False)):
                raise ValueError(f"Provider {w_prov!r} does not support native session resume (--worker-session)")
            if fork_from_session is not None and (not w_caps.get('fork', False)):
                raise ValueError(f"Provider {w_prov!r} does not support native session fork (--fork-session)")
            brief = store.read_body()
            p_root = config.partner_root()
            session_origin = 'partner_resume' if worker_session else 'partner_fork' if fork_from_session else None
            partner_meta = None
            if args.partner:
                p_slot = args.partner_slot or partner.DEFAULT_SLOT
                if session_origin:
                    decision = dict(action='resume' if worker_session else 'fork', reason='explicit_flag')
                else:
                    decision = partner.resolve_partner(p_root, args.partner, mode=args.partner_mode, provider=w_prov, slot=p_slot)
                action, reason = decision['action'], decision['reason']
                if action == 'resume':
                    worker_session = decision.get('session_id', worker_session)
                elif action == 'fork':
                    fork_from_session = decision.get('fork_from_session', fork_from_session)
                consume_handoff = action == 'new_with_handoff'
                notes = decision.get('pending_backflow', []) if action == 'resume' else []
                busy = decision.get('busy') or reason == 'provider_no_fork_fallback' or args.partner_mode == 'debate'
                partner_kind = 'fork' if fork_from_session or (busy and not worker_session and not consume_handoff) else 'main'
                session_origin = {'resume':'partner_resume', 'fork':'partner_fork'}.get(action, 'relay_new')
                partner_meta = dict(owner_id=args.partner, slot=p_slot, mode=args.partner_mode, kind=partner_kind, action=action,
                    reason=reason, partner_root=str(p_root), backflow_notes=notes, steer_hint=decision.get('steer_hint'),
                    inherit_handoff=decision.get('inherit_handoff') if consume_handoff else None)
            notifier = {'type': 'manual'}
            if args.agy_reviewer:
                notifier = {'type': 'antigravity', 'target': str(args.agy_reviewer)}
            elif args.notify_cmd:
                notifier = {'type': 'command', 'cmd': args.notify_cmd}
            participants = {'worker': {'provider': w_prov, 'model': args.worker_model or w_spec.get('default_model'), 'effort': args.worker_effort,
                    'cmd': args.worker_cmd, 'capabilities': w_caps, 'session_id': worker_session, 'fork_from_session': fork_from_session, 'forked_from_session': None,
                    'session_origin': session_origin}, 'reviewer': {'provider': args.reviewer, 'model': args.reviewer_model, 'notifier': notifier, 'session_id': None}}
            auto_cfg = None
            has_session_binding = bool(args.worker_session or args.fork_session or args.partner)
            if args.worker_cwd or args.worker_cmd or args.worker_arg or args.worker_effort or ((args.worktree or has_session_binding) and w_prov != 'manual'):
                cwd = (args.repo or args.worker_cwd or Path.cwd()).resolve(strict=True)
                auto_cfg = dict(cwd=str(cwd), provider=w_prov, model=args.worker_model or w_spec.get('default_model'), effort=args.worker_effort, cmd=args.worker_cmd,
                        sandbox=args.sandbox, args=extra_args)
            run = store.init_run(root=runs_root, wt_root=wt_root, brief=brief, worker=args.worker, reviewer=args.reviewer, participants=participants,
                    runtime_config=auto_cfg, limit=args.limit, agy_reviewer=args.agy_reviewer, verify_policy=args.verify_policy, verify_cmd=args.verify_cmd,
                    verify_timeout=args.verify_timeout, helper_policy=args.helper_policy, max_helpers_concurrent=args.max_helpers_concurrent,
                    max_helpers_total=args.max_helpers_total, helper_timeout=args.helper_timeout, repo=args.repo, worker_cwd=args.worker_cwd, worktree=args.worktree,
                    from_head=args.from_head, min_free_gib=args.min_free_gib, scope_files=args.scope_file, partner=partner_meta)
            if args.partner:
                partner.record_launch(p_root, args.partner, kind=partner_kind, provider=w_prov, session_id=worker_session if partner_kind == 'main' else None,
                        relay_run=str(run.resolve()) if partner_kind == 'main' else None, consume_handoff=consume_handoff, consume_backflow=bool(notes),
                        backflow_ids=[n['id'] for n in partner_meta['backflow_notes']], slot=args.partner_slot or partner.DEFAULT_SLOT)
            print(run)
        elif args.command == 'ls':
            data = observe.list_runs(runs_root, include_all=args.all)
            print(json.dumps(data, ensure_ascii=False, indent=2) if args.as_json else observe.format_list(data))
        elif args.command == 'status':
            info = observe.run_detail(args.run, tail_n=args.tail) if args.detail else observe.run_status(args.run, tail_n=args.tail)
            print(json.dumps(info, ensure_ascii=False, indent=2) if args.as_json or args.detail else observe.format_status(info))
        elif args.command == 'tail':
            try:
                observe.tail_run(args.run, follow=args.follow, interval=args.interval, last_n=args.n)
            except KeyboardInterrupt:
                pass
        elif args.command == 'show':
            with store.locked(args.run):
                st = store.load(args.run)
                b = store.board(st)
                if not (args.run / 'board.md').exists() or (args.run / 'board.md').read_text(encoding='utf-8') != b:
                    store.atomic_write(args.run / 'board.md', b)
            view = store.snapshot(st, args.after)
            print(json.dumps(view, ensure_ascii=False) if args.as_json else format_show(args.run, st, view, args))
        elif args.command == 'post':
            body = store.read_body()
            res = store.post_event(args.run, actor=args.actor, at=args.at, kind=args.kind, body=body, red=args.red, unbaselined=args.unbaselined, kill=args.kill,
                    grace=args.grace, expected_sha=args.expected_sha, request_id=args.request_id, steer_dispositions=args.steer_disposition)
            print(json.dumps(res, ensure_ascii=False))
        elif args.command == 'wait':
            _wait_gate(args.run, args.after, args.timeout)
        elif args.command == 'daemon':
            runtime.daemon(args.run.resolve(), timeout=args.timeout)
        elif args.command == 'steer':
            if args.clear:
                res = store.steer_clear(args.run, args.clear, request_id=args.request_id)
            else:
                body = args.message if args.message is not None else store.read_body()
                res = store.steer_add(args.run, body, resume=args.resume, expected_revision=args.expected_revision, request_id=args.request_id)
            emit(res)
        elif args.command == 'cancel':
            res = store.cancel_run(args.run, action=args.action, grace=args.grace, body=args.reason, expected_attempt_id=args.attempt_id, hard_kill=not args.logical_only,
                    request_id=args.request_id)
            emit(res)
        elif args.command == 'land':
            res = checkpoint.land(args.run, commit_msg=args.commit_msg, sync_cmd=args.sync_cmd, sync_timeout=args.sync_timeout, do_clean=args.clean, dry_run=args.dry_run,
                    retry_sync=args.retry_sync, verify_cmd=args.verify_cmd, approve_reverify=args.approve_reverify, skip_reverify=args.skip_reverify,
                    skip_reverify_reason=args.skip_reverify_reason)
            emit(res)
        elif args.command in ('workspace', 'checkpoint', 'rollback', 'register-file'):
            with store.edit(args.run) as st:
                ws = st.get('workspace')
                if args.command == 'register-file':
                    if st['next'] == 'closed':
                        raise ValueError('Closed workspace')
                    if not ws:
                        scope = st.get('scope_root') or (st.get('config') or {}).get('cwd') or str(Path.cwd())
                        ws = dict(mode='files', root=scope, lifecycle='active', updated=store.timestamp(), files={})
                        st.update(workspace=ws, checkpoints=[])
                    checkpoint.register(ws, args.path)
                elif not ws:
                    raise ValueError('Workspace required')
                elif args.command == 'checkpoint':
                    dest, _ = checkpoint.capture(args.run, st, None, '', args.unbaselined)
                    print(dest)
                elif args.command == 'rollback':
                    out = checkpoint.rollback(args.run, st, to=args.to, apply=args.apply, dest=args.dest)
                    if out:
                        print(out)
                elif args.operation == 'mark':
                    if ws['lifecycle'] not in ('accepted', 'stopped', 'archived', 'merged'):
                        raise ValueError('Close workspace before marking')
                    ws.update(lifecycle=args.status, updated=store.timestamp())
                else:
                    checkpoint.clean(args.run, st, force=args.force)
        elif args.command == 'gc':
            if args.older_than < 0:
                raise ValueError('--older-than must be nonnegative')
            for f in runs_root.glob('*/state.json'):
                with store.locked(f.parent):
                    st = store.load(f.parent)
                    ws = st.get('workspace', {})
                    if ws.get('mode') != 'git' or ws.get('lifecycle') not in ('merged', 'archived', 'cleaned'):
                        continue
                    age = datetime.now(timezone.utc) - datetime.fromisoformat(ws['updated'])
                    if age.days >= args.older_than:
                        try:
                            checkpoint.clean(f.parent, st, force=False)
                        except ValueError as exc:
                            print(f"Skipped {f.parent}: {exc}", file=sys.stderr)
                            continue
                        store.commit(f.parent, st)
        elif args.command == 'verify':
            if args.vop == 'approve':
                res = store.verify_approve(args.run, args.verify_id, expected_sha=args.sha, request_id=args.request_id)
                if not args.no_run and res.get('changed'):
                    res['run_result'] = runtime.run_verification(args.run, args.verify_id, expected_sha=args.sha,
                            request_id=f"run:{args.request_id}" if args.request_id else None)
            elif args.vop == 'waive':
                res = store.verify_waive(args.run, args.verify_id, expected_sha=args.sha, reason=args.reason, request_id=args.request_id)
            elif args.vop == 'run':
                res = runtime.run_verification(args.run, args.verify_id, expected_sha=args.sha, request_id=args.request_id)
            emit(res)
        elif args.command == 'helper':
            if args.hop == 'add':
                brief = args.brief if args.brief is not None else store.read_body()
                res = runtime.helper_add(args.run, name=args.name, provider_name=args.provider, brief=brief, workspace_mode=args.workspace, model=args.model,
                        cmd_override=args.cmd_override, sandbox=args.sandbox, wt_root=wt_root)
                emit(res)
            elif args.hop == 'status':
                with store.edit(args.run) as st:
                    runtime.reconcile_helpers(args.run, st)
                helpers = observe._summarize_helpers(st)
                if args.as_json:
                    emit(helpers)
                else:
                    for h in helpers:
                        print(f"{h['name']:<16} {h['provider']:<10} {h['workspace_mode']:<9} {h['status']:<10} landed={h['landed']} files={len(h['files'])}")
            elif args.hop == 'wait':
                names = [x.strip() for x in args.names.split(',') if x.strip()] if args.names else None
                res = runtime.helper_wait(args.run, names=names, timeout=args.timeout)
                emit(res)
            elif args.hop == 'diff':
                st = store.load(args.run)
                h = (st.get('helpers') or {}).get(args.name)
                if not h:
                    raise ValueError(f"Unknown helper: {args.name}")
                pp = h.get('patch_path')
                print(Path(pp).read_text(encoding='utf-8', errors='replace') if pp and Path(pp).exists() else '(no patch)')
            elif args.hop == 'land':
                with store.edit(args.run) as st:
                    h = (st.get('helpers') or {}).get(args.name)
                    if not h:
                        raise ValueError(f"Unknown helper: {args.name}")
                    res = checkpoint.land_helper_patch(st, h)
                    store.audit(st, 'helper_landed', name=args.name, files=res['files'])
                emit(res)
            elif args.hop == 'kill':
                res = runtime.helper_kill(args.run, args.name, remove_worktree=args.remove_worktree)
                emit(res)
        elif args.command == 'partner':
            p_root = args.partner_root.expanduser().resolve() if args.partner_root else config.partner_root()
            fields = {k:v for k, v in vars(args).items() if k not in ('command', 'pop', 'partner_root', 'as_json', 'bf_action')}
            actions = {'resolve': partner.resolve_partner, 'record-launch': partner.record_launch,
                       'record-finish': partner.record_finish, 'prepare-handoff': partner.prepare_handoff,
                       'reset': partner.reset_partner, 'list-forks': partner.list_forks}
            if args.pop == 'show':
                fn = partner.list_owner_slots if fields.pop('all_slots') else partner.show_partner
                if args.all_slots:
                    fields.pop('slot')
            elif args.pop == 'backflow':
                if args.bf_action == 'list':
                    rec = partner.show_partner(p_root, **fields)
                    emit(rec['pending_backflow'] + rec['delivered_backflow'])
                    return 0
                fields['batch_id'] = fields.pop('batch')
                fn = partner.resolve_backflow if args.bf_action == 'resolve' else partner.requeue_backflow
            else:
                fn = actions[args.pop]
                if args.pop == 'record-launch':
                    fields.update(backflow_ids=fields.pop('backflow_id'), consume_backflow=args.consume_backflow or bool(args.backflow_id))
            emit(fn(p_root, **fields))
        elif args.command == 'roles':
            source = roles.profile_path(args.profile)
            prof = roles.load_profile(source, overrides=args.override)
            if args.rop == 'save-default':
                for role in (*prof.analysts, prof.executor, prof.reviewer):
                    spec = providers.get_provider(role.provider)
                    if role.stage == 'execution' and spec['protocol'] == providers.HTTP_PROTOCOL:
                        raise ValueError('HTTP profiles require a tool CLI for execution')
                    role.env.clear()
                path = roles.save_profile(prof, args.output or config.roles_config_path())
                if args.as_json:
                    emit({'path': str(path), 'profile': prof.to_dict()})
                else:
                    print(f"Saved {path}")
                    for role in prof.all_roles().values():
                        print(f"{role.role_id}  {role.provider}:{role.model or '-'}  effort={role.effort or '-'}")
            elif args.as_json:
                out = observe.roles_summary(prof)
                out['source'] = str(source or 'built-in default')
                emit(out)
            else:
                print(f"Source: {source or 'built-in default'}")
                print(observe.format_roles_table(prof))
        elif args.command in ('panel', 'pipeline'):
            sroot = args.state_root.expanduser().resolve() if args.state_root else config.relay_home()
            op = args.nop if args.command == 'panel' else args.xop
            actions = {'init': panel.init_panel, 'submit-r1': panel.submit_r1, 'run-r1': panel.run_r1,
                       'submit-round': panel.submit_round, 'run-round': panel.run_round, 'arbitrate': panel.arbitrate,
                       'challenge-r2': panel.challenge_r2, 'resolve-escalation': panel.resolve_escalation,
                       'lock-spec': panel.lock_spec, 'show': panel.panel_status, 'execute': pipeline.execute_panel,
                       'attach': pipeline.attach_panel, 'audit-delegation': pipeline.audit_delegation,
                       'review': pipeline.review_panel, 'status': panel.panel_status if args.command == 'panel' else pipeline.pipeline_status}
            aliases = {'role':'role_id', 'override':'overrides', 'approaches':'approach_options'}
            fields = {aliases.get(k, k):v for k, v in vars(args).items() if k not in ('command', 'nop', 'xop', 'state_root', 'as_json')}
            if 'roles' in fields:
                fields['role_ids'] = [r.strip() for item in fields.pop('roles') or [] for r in item.split(',') if r.strip()] or None
            if op == 'submit-round':
                fields['payload'] = json.loads(fields.pop('file').read_text(encoding='utf-8'))
            res = actions[op](sroot, **fields)
            if getattr(args, 'as_json', False) or op in ('status', 'show', 'audit-delegation', 'attach'):
                emit(res)
            elif args.command == 'panel':
                print(observe.panel_summary(sroot, op, res, args.state_root))
            else:
                print(observe.pipeline_summary(res, args.state_root))
        elif args.command == 'serve':
            bound = args.run.resolve() if args.run else None
            if args.run_id is not None:
                if not server.RUN_ID_RE.fullmatch(args.run_id):
                    raise ValueError('Expected a run UUID')
                bound = (runs_root / args.run_id).resolve()
                if bound.parent != runs_root or bound.name != args.run_id or (not (bound / 'state.json').is_file()):
                    raise ValueError('Unknown run UUID')
            if args.panel_control and (args.readonly or bound is not None):
                raise ValueError('--panel-control requires overview mode without --readonly')
            writable = (bound is not None or args.panel_control) and (not args.readonly)
            server.serve_forever(root=runs_root, bound_run=bound, writable=writable, port=args.port, open_browser=args.open_browser, panel_control=args.panel_control)
        elif args.command == 'demo':
            demo.run_demo(keep=args.keep)
            return 0
    except (ValueError, OSError, TimeoutError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    return 0
if __name__ == '__main__':
    raise SystemExit(main())
