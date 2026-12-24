"""Provider adapters & declarative profiles (Codex, Claude Code, DeepSeek, GLM, Kimi, Gemini, Host, Generic)."""
from dataclasses import dataclass
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from contextlib import suppress
import subprocess
import sys
import http.client
import urllib.error
import urllib.parse
import urllib.request
from itertools import islice
from copy import deepcopy
from . import config, store, verification
SANDBOX_MODES = ('safe', 'workspace-write', 'danger')
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')

def _spec(cli, protocol, stream, notes, *, model=None, env=None, secret=None, verified=True):
    interactive = protocol in ('codex_exec', 'anthropic_messages')
    caps = dict(resume=bool(cli), fork=interactive, stream_json=bool(cli), output_schema=protocol=='codex_exec',
                effort=interactive, tool_use=protocol not in ('host', 'manual'))
    return dict(cli=cli, protocol=protocol, stream_format=stream, default_model=model, env=env or {},
                secret_env_map=dict(ANTHROPIC_AUTH_TOKEN=secret, ANTHROPIC_API_KEY=secret) if secret else {},
                capabilities=caps, verification_status='verified' if verified else 'example_unverified', notes=notes)

BUILTIN_PROVIDERS = {
    'codex': _spec('codex', 'codex_exec', 'codex_jsonl', 'OpenAI Codex CLI'),
    'gemini': _spec('gemini', 'gemini_cli', 'gemini_stream_json', 'Google Gemini CLI', verified=False),
    'host': _spec('', 'host', 'none', 'In-band host session'),
    'manual': _spec('', 'manual', 'none', 'Human or external session'),
    'generic': _spec('', 'generic_cli', 'auto', 'Custom command with stateless context handoff'),
}
for vendor, model, url, key in (
    ('claude', None, None, None),
    ('deepseek', 'deepseek-chat', 'https://api.deepseek.com/anthropic', 'DEEPSEEK_API_KEY'),
    ('glm', 'glm-4.7', 'https://open.bigmodel.cn/api/anthropic', 'ZHIPU_API_KEY'),
    ('kimi', 'kimi-k2-thinking', 'https://api.moonshot.cn/anthropic', 'MOONSHOT_API_KEY')):
    env = dict(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1')
    if url:
        env.update(ANTHROPIC_BASE_URL=url, API_TIMEOUT_MS='600000')
    if vendor == 'glm':
        env.update(ANTHROPIC_DEFAULT_HAIKU_MODEL='glm-4.5-air', ANTHROPIC_DEFAULT_SONNET_MODEL=model, ANTHROPIC_DEFAULT_OPUS_MODEL=model)
    BUILTIN_PROVIDERS[vendor] = _spec('claude', 'anthropic_messages', 'claude_stream_json', f"Claude Code ({key or 'native'})",
                                     model=model, env=env, secret=key, verified=vendor in ('claude', 'deepseek'))
_FENCED_BLOCK_RE = re.compile('```(?:json|JSON)?\\s*\\n(.*?)```', re.DOTALL)
_NON_DELEGATION_ITEM_TYPES = frozenset(('agent_message', 'user_message', 'reasoning', 'command_execution', 'file_change', 'todo_list', 'plan_update', 'error', 'web_search'))
_NON_SPAWN_COLLAB_TOOLS = frozenset(('wait', 'wait_agent', 'close_agent', 'send_input', 'list_agents', 'cancel_agent', 'get_agent_status'))
_DELEGATION_TOOL_TOKENS = ('spawn_agent', 'delegate', 'subagent')
_DELEGATION_ITEM_TYPE_TOKENS = ('collab', 'subagent', 'agent', 'tool_call', 'tool')
_DELEGATION_TOP_TYPE_TOKENS = ('collab', 'spawn_agent', 'subagent')
HTTP_PROTOCOL = 'openai_compat_http'
_HTTP_ENDPOINTS = {'deepseek': ('https://api.deepseek.com/v1', ('DEEPSEEK_API_KEY',)), 'kimi': ('https://api.moonshot.cn/v1', ('MOONSHOT_API_KEY', 'KIMI_API_KEY')),
        'glm': ('https://open.bigmodel.cn/api/paas/v4', ('ZHIPU_API_KEY',)), 'openai_compat': (None, ('OPENAI_API_KEY',))}
for vendor, (base_url, key_names) in _HTTP_ENDPOINTS.items():
    if vendor in BUILTIN_PROVIDERS:
        BUILTIN_PROVIDERS[vendor]['http_base_url'] = base_url
    name = vendor if vendor == 'openai_compat' else vendor + '_api'
    BUILTIN_PROVIDERS[name] = dict(cli=None, protocol=HTTP_PROTOCOL, stream_format='json', http_base_url=base_url, default_model=BUILTIN_PROVIDERS.get(vendor, {}).get('default_model'), env={},
            secret_env_map={}, capabilities=dict(resume=False, fork=False, stream_json=False, output_schema=False, effort=False, tool_use=False), verification_status='offline-tested',
            notes='Analysis/review only via ' + ' or '.join(key_names))

@dataclass
class RoleRunResult:
    role_id: str
    provider: str
    model: str | None
    exit_code: int
    timed_out: bool
    session_id: str | None
    is_error: bool
    error_message: str | None
    warnings: list[str]
    final_text: str
    events_path: Path
    stderr_path: Path
    final_file: Path
    safe_meta: dict
    subagent_calls: list[dict]
    transport: str | None = None
    fallback_from: str | None = None

def load_providers():
    merged = deepcopy(BUILTIN_PROVIDERS)
    with suppress(OSError, ValueError):
        raw = config.loads_toml(config.providers_config_path().read_text(encoding='utf-8'))
        for name, spec in (raw.get('providers') or {}).items():
            if isinstance(spec, dict):
                base = merged.setdefault(name, deepcopy(BUILTIN_PROVIDERS['generic']))
                for k, v in spec.items():
                    if k in ('env', 'secret_env_map', 'capabilities'):
                        if isinstance(v, dict):
                            base[k].update(v)
                    else:
                        base[k] = v
    return merged

def get_provider(name):
    providers = load_providers()
    if name not in providers:
        raise ValueError(f"Unknown provider {name!r}. Available: {', '.join(sorted(providers))}")
    return providers[name]

def validate_session_id(value, label='session_id'):
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {label}: must be a non-empty string")
    if value.startswith('-'):
        raise ValueError(f"Invalid {label} {value!r}: must not start with '-'")
    if any((ch.isspace() or ord(ch) < 32 for ch in value)):
        raise ValueError(f"Invalid {label} {value!r}: must not contain whitespace or control characters")
    return value

def validate_extra_args(args):
    args = args or []
    forbidden = {'--resume', '--fork', '--fork-session', '--ephemeral', '--last', '--all'}
    for item in args:
        if item in forbidden:
            raise ValueError(f"Managed flag {item!r} cannot be passed via --worker-arg")
    return list(args)

def translate_effort(provider, effort):
    protocol = get_provider(provider)['protocol']
    eff = (effort or '').strip().lower() or None
    eff = None if eff == 'none' else eff
    if eff is not None and eff not in EFFORTS:
        raise ValueError(f"Invalid effort {effort!r} (expected one of {EFFORTS})")
    ignored = protocol == 'gemini_cli' or (protocol in ('host', 'manual') and bool(eff))
    mapped, args = None if ignored else eff, []
    if eff and protocol == 'codex_exec':
        mapped = 'xhigh' if eff == 'max' else eff
        args = ['-c', f'model_reasoning_effort="{mapped}"']
    elif eff and protocol == 'anthropic_messages':
        mapped = 'max' if eff == 'xhigh' else eff
        args = ['--effort', mapped]
    return args, dict(requested_effort=eff, effective_effort=mapped, effort_ignored=ignored)

def ensure_pythonpath(env):
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    existing = env.get('PYTHONPATH', '')
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg_parent not in parts:
        env['PYTHONPATH'] = os.pathsep.join([pkg_parent, *parts])
    return env

def detect_git_common_dir(cwd):
    try:
        line = (Path(cwd)/'.git').read_text().splitlines()[0]
        key, _, value = line.partition(':')
        git = (Path(cwd)/value.strip()).resolve()
        if key.lower() != 'gitdir' or not value.strip() or not git.is_dir():
            return None
        if (git/'commondir').is_file():
            common = (git/(git/'commondir').read_text().strip()).resolve()
            if common.is_dir():
                return common
        return git.parent.parent if git.parent.name == 'worktrees' else git
    except (OSError, IndexError, UnicodeError):
        return None

def _dedup_paths(paths):
    unique = {}
    for path in paths:
        unique.setdefault(Path(path).resolve(), str(path))
    return list(unique.values())

def build_launch_spec(*, provider_name, prompt, prompt_file, final_file, run_dir, cwd, sandbox='workspace-write', model=None, effort=None, output_schema=None, cmd_override=None, extra_args=None,
        resume_session_id=None, fork_from_session=None, extra_env=None, extra_writable_roots=None):
    if sandbox not in SANDBOX_MODES:
        raise ValueError(f"Invalid sandbox mode {sandbox!r} (expected one of {SANDBOX_MODES})")
    resume_session_id = validate_session_id(resume_session_id, label='resume_session_id')
    fork_from_session = validate_session_id(fork_from_session, label='fork_from_session')
    if resume_session_id is not None and fork_from_session is not None:
        raise ValueError('resume_session_id and fork_from_session are mutually exclusive')
    spec = get_provider(provider_name)
    protocol = spec['protocol']
    if protocol == HTTP_PROTOCOL:
        raise ValueError('HTTP is read-only. For execution install Codex CLI or Claude Code and select a CLI provider.')
    caps = spec.get('capabilities') or {}
    if fork_from_session is not None and (not caps.get('fork', False)):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session fork")
    if resume_session_id is not None and (not caps.get('resume', False)):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session resume")
    eff_model = model or spec.get('default_model')
    effort_args, effort_meta = translate_effort(provider_name, effort)
    extra = validate_extra_args(extra_args)
    child_env = dict(os.environ)
    tmp = str(config.temp_dir())
    child_env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp)
    local_bin = str(Path.home() / '.local/bin')
    if local_bin not in child_env.get('PATH', '').split(os.pathsep):
        child_env['PATH'] = local_bin + os.pathsep + child_env.get('PATH', os.defpath)
    for source in (spec.get('env'), extra_env):
        child_env.update({k:str(v) for k, v in (source or {}).items()})
    missing_secrets = []
    for target_var, src_var in (spec.get('secret_env_map') or {}).items():
        val = child_env.get(src_var)
        if src_var == 'MOONSHOT_API_KEY':
            val = val or child_env.get('KIMI_API_KEY')
        if val:
            child_env[target_var] = val
        elif target_var not in child_env:
            missing_secrets.append(src_var)
    if missing_secrets and protocol not in ('host', 'manual'):
        uniq = sorted(set(missing_secrets))
        raise ValueError(f"Provider {provider_name!r} requires environment variable(s): {', '.join(uniq)}")
    child_env.update(RELAY_PROMPT_FILE=str(prompt_file), RELAY_FINAL_FILE=str(final_file), RELAY_RUN_DIR=str(run_dir), RELAY_EFFORT=effort_meta['effective_effort'] or (effort or ''))
    if output_schema is not None:
        child_env['RELAY_OUTPUT_SCHEMA'] = str(output_schema)
    ensure_pythonpath(child_env)
    meta = dict(provider=provider_name, protocol=protocol, stream_format=spec['stream_format'], model=eff_model, sandbox=sandbox,
                capabilities=caps, resumed=bool(resume_session_id), forked=bool(fork_from_session), fork_from=fork_from_session,
                output_schema=child_env.get('RELAY_OUTPUT_SCHEMA') if output_schema else None, **effort_meta)
    if protocol in ('host', 'manual'):
        return [], child_env, meta
    exe = cmd_override or spec['cli']
    if not exe:
        raise ValueError(f"Provider {provider_name!r} requires --worker-cmd / cli executable")
    roots = [p for p in extra_writable_roots or [] if Path(p).exists()]
    if common := detect_git_common_dir(cwd):
        roots.append(common)
    session = fork_from_session or resume_session_id
    model_args = ['-m', eff_model] if eff_model else []
    if protocol == 'codex_exec':
        mode = {'danger':'danger-full-access', 'safe':'read-only'}.get(sandbox, sandbox)
        opts = ['-c', f'sandbox_mode="{mode}"']
        if sandbox == 'workspace-write':
            writable = _dedup_paths([cwd, run_dir, tmp, *roots])
            opts += ['-c', 'sandbox_workspace_write.writable_roots=' + json.dumps(writable)]
        action = ['fork'] if fork_from_session else ['resume'] if resume_session_id else []
        argv = [exe, 'exec', *action, *opts, *effort_args, '--skip-git-repo-check', *model_args]
        if output_schema:
            argv += ['--output-schema', str(output_schema)]
        argv += [*extra, '--json', '-o', str(final_file)] + ([session] if session else [])
    elif protocol == 'anthropic_messages':
        argv = [exe, '-p', '--setting-sources', '', '--output-format', 'stream-json', '--verbose']
        for folder in _dedup_paths([run_dir] + (roots if sandbox == 'workspace-write' else [])):
            argv += ['--add-dir', folder]
        argv += {'danger':['--dangerously-skip-permissions'], 'safe':['--permission-mode', 'plan'],
                 'workspace-write':['--permission-mode', 'acceptEdits', '--allowedTools', 'Bash,Edit,Read,Write,Glob,Grep']}[sandbox]
        argv += (['--model', eff_model] if eff_model else []) + effort_args
        if session:
            argv += ['--resume', session] + (['--fork-session'] if fork_from_session else [])
        argv += extra
    elif protocol == 'gemini_cli':
        mode = {'danger':'yolo', 'safe':'plan', 'workspace-write':'auto_edit'}[sandbox]
        argv = [exe, '-o', 'stream-json', '--approval-mode', mode, *model_args]
        argv += (['-r', resume_session_id] if resume_session_id else []) + extra + ['-p']
    else:
        argv = (shlex.split(exe) if ' ' in exe else [exe]) + extra
    return [*argv, prompt], child_env, meta

def _objects(path, lines=None):
    with suppress(OSError):
        with (nullcontext(lines) if lines is not None else Path(path).open(errors='replace')) as source:
            for line in source:
                with suppress(ValueError):
                    if isinstance(obj := json.loads(line), dict):
                        yield obj

def _mapping(value):
    if isinstance(value, str) and value.lstrip().startswith('{'):
        with suppress(ValueError):
            value = json.loads(value)
    return value if isinstance(value, dict) else {}

def _delegation(item, event, inferred):
    kind = str(item.get('type', '')).lower()
    if kind in _NON_DELEGATION_ITEM_TYPES:
        return
    sources = [item] + [_mapping(item.get(k)) for k in 'arguments args input params payload config function result output data'.split()]
    sources += [_mapping(_mapping(item.get('function')).get('arguments')), event]
    def first(keys):
        return next((v.strip() for src in sources for k in keys.split() if isinstance(v := src.get(k), str) and v.strip()), None)
    tool = first('tool tool_name name action') or ''
    implicit = any(t in kind for t in _DELEGATION_TOP_TYPE_TOKENS)
    explicit = any(t in tool.lower() for t in _DELEGATION_TOOL_TOKENS)
    if tool.lower() in _NON_SPAWN_COLLAB_TOOLS or not (explicit or implicit and (not tool or 'spawn' in tool.lower() or item is event)):
        return
    if not implicit and not any(t in kind for t in _DELEGATION_ITEM_TYPE_TOKENS):
        return
    agent = first('agent_id subagent_id receiver_thread_id child_thread_id spawned_agent_id target_agent_id')
    for src in sources.copy():
        states = _mapping(src.get('agents_states'))
        ids = src.get('receiver_thread_ids') or list(states)
        if not agent and isinstance(ids, list) and ids and isinstance(ids[0], str):
            agent = ids[0]
        sources.extend(_mapping(v) for v in states.values())
    summary = ' '.join((first('summary message prompt task description nickname agent_type') or '').split())
    fork = next((str(d['fork_context']).lower() for d in sources if 'fork_context' in d), '')
    return dict(tool=tool or kind, agent_id=agent, agent_path=first('agent_path agent_nickname'),
                model=first('model target_model delegate_model'), status=first('status') or inferred,
                reasoning_effort=(first('reasoning_effort model_reasoning_effort effort') or '').lower() or None,
                fork_context={'true':True, '1':True, 'yes':True, 'false':False, '0':False, 'no':False}.get(fork),
                item_id=item.get('id') or first('item_id call_id tool_use_id'), summary=summary[:237]+'...' if len(summary)>240 else summary or None)

def _enrich(rec):
    aid = rec.get('agent_id')
    if not aid or not re.fullmatch(r'[\w.-]+', aid) or '..' in aid or all(rec.get(k) for k in ('model', 'reasoning_effort', 'agent_path')):
        return
    sessions = Path(os.getenv('CODEX_HOME') or '~/.codex').expanduser() / 'sessions'
    with suppress(OSError):
        rollout = max(sessions.glob(f'*/*/*/*{aid}*.jsonl'), default=None) or max(sessions.rglob(f'*{aid}*.jsonl'), default=None)
        if not rollout:
            return
        with rollout.open(errors='replace') as stream:
            for obj in _objects(rollout, stream.read(65536).splitlines()[:40]):
                data = _mapping(obj.get('payload'))
                if obj.get('type') == 'turn_context':
                    rec['model'] = rec['model'] or data.get('model')
                    rec['reasoning_effort'] = rec['reasoning_effort'] or data.get('effort') or data.get('reasoning_effort')
                elif obj.get('type') == 'session_meta':
                    for key in ('source', 'subagent', 'thread_spawn'):
                        data = _mapping(data.get(key))
                    rec['agent_path'] = rec['agent_path'] or data.get('agent_path') or data.get('agent_nickname')
                    rec['summary'] = rec['summary'] or rec['agent_path']

def inspect_subagent_delegations(events_path, *, lines=None, previous=()):
    records = {r.get('item_id') or i:dict(r) for i, r in enumerate(previous)}
    for event in _objects(events_path, lines):
        kind = str(event.get('type', '')).lower()
        if kind == 'assistant':
            items = [b for b in _mapping(event.get('message')).get('content') or [] if isinstance(b, dict) and b.get('type')=='tool_use']
        elif kind in ('item.started', 'item.updated', 'item.completed'):
            items = [_mapping(event.get('item'))]
        elif any(t in kind for t in _DELEGATION_TOP_TYPE_TOKENS):
            items = [event]
        else:
            continue
        status = 'completed' if 'completed' in kind or 'done' in kind else 'in_progress' if 'updated' in kind else 'started'
        for item in items:
            if rec := _delegation(item, event, status):
                old = records.setdefault(rec['item_id'] or len(records), rec)
                if old.get('status') in ('failed', 'completed', 'error', 'cancelled') and rec['status'] in ('started', 'in_progress'):
                    continue
                old.update({k:v for k, v in rec.items() if v is not None})
    for rec in records.values():
        _enrich(rec)
    return list(records.values())

def verify_subagent_delegation(calls, *, expected_model, expected_effort):
    matches = [c for c in calls if (not expected_model or c.get('model') == expected_model)
               and (not expected_effort or (c.get('reasoning_effort') or c.get('effort') or '').lower() == expected_effort.lower())
               and (c.get('status') or '').lower() not in ('failed', 'error', 'cancelled')]
    return dict(observed_count=len(calls), verified=bool(matches), matched_calls=matches, expected_model=expected_model,
                expected_effort=expected_effort, note=f'{len(matches)}/{len(calls)} matching delegation calls')

def inspect_stream(stream_format, events_path):
    ids = {k:set() for k in ('codex_jsonl', 'claude_stream_json', 'gemini_stream_json')}
    final = fatal = None
    warnings, completed = [], False
    for obj in _objects(events_path):
        kind = obj.get('type')
        fmt = 'codex_jsonl' if kind=='thread.started' else 'claude_stream_json' if kind in ('system', 'result') else 'gemini_stream_json'
        sid = obj.get('thread_id' if kind=='thread.started' else 'session_id')
        if isinstance(sid, str) and sid.strip() and not sid.strip().startswith('-'):
            ids[fmt].add(sid.strip())
        item, text = _mapping(obj.get('item')), None
        if kind == 'result':
            if obj.get('is_error') is True:
                fatal = str(obj.get('result') or obj.get('error') or 'Provider returned error')
            else:
                text = obj.get('result')
        elif kind == 'turn.completed':
            completed = True
        elif kind in ('turn.failed', 'error'):
            err = obj.get('error')
            msg = obj.get('message') or (err.get('message') if isinstance(err, dict) else err)
            if kind == 'turn.failed':
                fatal = str(msg or 'Turn failed')
            else:
                warnings.append(str(msg or 'Stream error'))
        elif kind=='item.completed' and item.get('type')=='agent_message':
            text = item.get('text')
        elif kind=='message' and obj.get('role')=='assistant':
            text = obj.get('content')
        elif kind=='assistant':
            blocks = _mapping(obj.get('message')).get('content') or []
            text = '\n'.join(b['text'] for b in blocks if isinstance(b, dict) and b.get('type')=='text' and isinstance(b.get('text'), str))
        if isinstance(text, str) and text.strip():
            final = text.strip()
    sessions = next((v for k, v in ids.items() if v and stream_format in ('auto', k)), set())
    error = fatal or (warnings[-1] if warnings and not completed else None)
    return dict(session_id=sessions.pop() if len(sessions)==1 else None, is_error=bool(error), error_message=error,
                warnings=warnings, final_text=final, subagent_calls=inspect_subagent_delegations(events_path))

def extract_json_object(text, *, required_fields=()):
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Cannot extract JSON object from empty text')
    required, decoder = set(required_fields), json.JSONDecoder()
    with suppress(ValueError):
        if isinstance(obj := json.loads(text), dict) and required.issubset(obj):
            return obj
    for blocks in (_FENCED_BLOCK_RE.findall(text), [text]):
        found = None
        for block in blocks:
            end = 0
            for match in re.finditer('{', block):
                if match.start() >= end:
                    with suppress(ValueError):
                        obj, end = decoder.raw_decode(block, match.start())
                        if required.issubset(obj):
                            found = obj
        if found is not None:
            return found
    raise ValueError('No valid JSON object found with required fields')

def spawn_cli(argv, cwd, env, directory, *, prefix=()):
    if not argv or not (Path(argv[0]).is_file() or shutil.which(argv[0], path=env.get('PATH'))):
        raise FileNotFoundError('Install the tool CLI, fix PATH or set --worker-cmd. HTTP cannot execute tasks')
    with (directory/'events.jsonl').open('w') as out, (directory/'stderr.log').open('w') as err:
        return subprocess.Popen([*prefix,*argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=err, start_new_session=not prefix)

def run_role(role, *, prompt, work_dir, cwd, output_schema=None, resume_session_id=None, fork_from_session=None, extra_writable_roots=None, extra_env=None):
    wdir = Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)
    prompt_file = wdir / 'prompt.md'
    final_file = wdir / 'final.txt'
    events_path = wdir / 'events.jsonl'
    stderr_path = wdir / 'stderr.log'
    route = check_role(role)
    if route['transport'] == HTTP_PROTOCOL:
        if not route['usable']:
            raise ValueError(route['advice'])
        return _run_http(role, route, prompt, wdir, Path(cwd), output_schema)
    store.atomic_write(prompt_file, prompt)
    role_env = {'RELAY_ROLE': role.role_id, 'RELAY_STAGE': role.stage, 'RELAY_PROVIDER': role.provider, 'RELAY_MODEL': role.model or '', 'RELAY_WORK_DIR': str(wdir), **(role.env or {}),
            **(extra_env or {})}
    argv, child_env, safe_meta = build_launch_spec(provider_name=role.provider, prompt=prompt, prompt_file=prompt_file, final_file=final_file, run_dir=wdir, cwd=Path(cwd).resolve(),
            sandbox=role.sandbox if role.stage == "execution" else "safe", model=role.model, effort=role.effort, output_schema=output_schema, cmd_override=role.cmd,
            extra_args=validate_extra_args(role.extra_args), resume_session_id=resume_session_id, fork_from_session=fork_from_session, extra_env=role_env, extra_writable_roots=extra_writable_roots)
    safe_meta['transport'] = route['transport']
    if not argv:
        raise ValueError(f"Role {role.role_id!r} uses provider={role.provider!r} and cannot be spawned as a CLI subprocess")
    proc = spawn_cli(argv,Path(cwd).resolve(),child_env,wdir)
    timed_out = False
    try:
        exit_code = proc.wait(timeout=role.timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        verification._stop_group(proc)
        exit_code = -1
    stream_info = inspect_stream(safe_meta['stream_format'], events_path)
    final_text = final_file.read_text(errors='replace').strip() if final_file.is_file() else ''
    final_text = final_text or stream_info['final_text'] or ''
    if not final_text and safe_meta['stream_format'] == 'auto':
        final_text = events_path.read_text(errors='replace').strip()
    err_msg = stream_info.get('error_message')
    is_error = bool(stream_info.get('is_error') or timed_out or exit_code != 0)
    if timed_out:
        err_msg = f"Role {role.role_id!r} timed out after {role.timeout_sec}s"
    elif exit_code != 0 and (not err_msg):
        stderr_txt = stderr_path.read_text(encoding='utf-8', errors='replace').strip() if stderr_path.is_file() else ''
        err_msg = verification.redact(stderr_txt[-1000:] if stderr_txt else f"Exited with code {exit_code}")
    elif err_msg:
        err_msg = verification.redact(err_msg)
    return RoleRunResult(role_id=role.role_id, provider=role.provider, model=safe_meta.get('model'), exit_code=exit_code, timed_out=timed_out, session_id=stream_info.get('session_id'),
            is_error=is_error, error_message=err_msg, warnings=list(stream_info.get('warnings') or []), final_text=final_text, events_path=events_path, stderr_path=stderr_path,
            final_file=final_file, safe_meta=safe_meta, transport=route['transport'], subagent_calls=list(stream_info.get('subagent_calls') or []))

def notify_reviewer(notifier, message, timeout=20.0):
    if not notifier or notifier.get('type') in (None, 'manual'):
        return
    ntype = notifier.get('type')
    if ntype == 'antigravity':
        api = notifier.get('api') or config.agentapi_path()
        target = notifier.get('target')
        if not api or not target:
            raise ValueError('Antigravity notifier requires agentapi executable and target conversation ID')
        proc = subprocess.run([api, 'send-message', target, message], capture_output=True, text=True, timeout=timeout)
        output = proc.stdout.strip()
        try:
            res = json.loads(output)
        except ValueError:
            res = {}
        if proc.returncode or (isinstance(res, dict) and 'error' in res):
            raise ValueError('agentapi send-message failed. Inspect recipient inbox before manual redelivery.')
    elif ntype == 'command':
        cmd = notifier.get('cmd')
        if not cmd:
            raise ValueError('Command notifier requires cmd')
        env = dict(os.environ, RELAY_NOTIFY_MESSAGE=message)
        proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True, env=env, timeout=timeout)
        if proc.returncode:
            raise ValueError(f"Notifier command failed ({proc.returncode}): {proc.stderr.strip()}")
    else:
        raise ValueError(f"Unknown notifier type: {ntype}")

def _endpoint(spec):
    base = (spec.get('http_base_url') or os.getenv('OPENAI_BASE_URL', '')).rstrip('/')
    url = urllib.parse.urlsplit(base)
    local = url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1', '::1')
    if not url.hostname or url.username is not None or url.query or url.fragment or (url.scheme != 'https' and (not local)):
        raise ValueError('Set OPENAI_BASE_URL to an HTTPS API base (HTTP only on loopback)')
    return base if base.endswith('/chat/completions') else base + '/chat/completions'

def check_role(role):
    spec = get_provider(role.provider)
    vendor = role.provider.removesuffix('_api')
    keys = _HTTP_ENDPOINTS.get(vendor, (None, ()))[1]
    key_status = {k: 'SET' if os.getenv(k) else 'missing' for k in keys}
    has_key = 'SET' in key_status.values()
    exe = role.cmd or spec['cli']
    path = role.env.get('PATH', os.pathsep.join((str(Path.home() / '.local/bin'), os.getenv('PATH', os.defpath))))
    installed = bool(exe and shutil.which(exe, path=path))
    readonly = role.stage in ('analysis', 'review') and role.role_id != 'execution.worker'
    transport = spec['protocol']
    fallback = None
    auto_http = readonly and role.provider in ('deepseek', 'kimi', 'glm') and (not role.cmd) and (exe == 'claude') and (not installed)
    if auto_http and has_key:
        transport, fallback = (HTTP_PROTOCOL, 'claude')
    model = role.model or spec.get('default_model')
    advice = []
    if transport == HTTP_PROTOCOL:
        if not readonly:
            advice.append('HTTP is read-only. Select codex or install Claude Code for execution.')
        if vendor == 'openai_compat':
            model = model or os.getenv('OPENAI_MODEL')
        if not model:
            advice.append('Specify a model in the profile or OPENAI_MODEL.')
        try:
            _endpoint(spec)
        except ValueError:
            advice.append('Configure a valid HTTPS API base (OPENAI_BASE_URL for openai_compat).')
    elif auto_http:
        advice.append('Set ' + ' or '.join(keys) + ' to use built-in HTTP automatically (no Claude CLI required), or install Claude Code CLI.')
    elif transport not in ('host', 'manual') and (not installed):
        advice.append('Install the tool CLI (Codex CLI or Claude Code), fix PATH or set the role cmd.')
    if keys and (not has_key) and (not auto_http):
        advice.append('Set ' + ' or '.join(keys) + ' in the environment.')
    return dict(role_id=role.role_id, provider=role.provider, model=model, transport=transport, fallback_from=fallback, cli='custom' if role.cmd else spec['cli'],
            cli_status=('SET' if installed else 'missing') if exe else 'n/a', keys=key_status, usable=not advice, advice=' '.join(advice))

def _workspace_summary(cwd):
    entries = []
    try:
        with os.scandir(cwd) as items:
            for item in islice(items, 512):
                if not re.fullmatch('[a-zA-Z0-9_][a-zA-Z0-9_.-]*', item.name) or re.search('key|token|secret|password|credential|cookie|\\.env|\\.pem', item.name, re.I) or item.is_symlink():
                    continue
                if item.is_dir(follow_symlinks=False):
                    entries.append(item.name + '/')
                elif item.is_file(follow_symlinks=False):
                    entries.append(item.name)
    except OSError:
        pass
    return verification.redact('\n'.join(sorted(entries))).encode()[:8192].decode(errors='ignore')

class _NoRedirect(urllib.request.HTTPRedirectHandler):

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def _http_answer(message, required, clean):

    def scrub(obj):
        if isinstance(obj, str):
            return clean(obj)
        if isinstance(obj, dict):
            return {clean(k): scrub(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [scrub(v) for v in obj]
        return obj
    for field in ('content', 'reasoning_content'):
        text = message.get(field)
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            obj = extract_json_object(text, required_fields=required)
        except ValueError:
            continue
        return json.dumps(scrub(obj), ensure_ascii=False)
    if not required and isinstance(message.get('content'), str) and message['content'].strip():
        return clean(message['content'])
    raise ValueError('Missing answer')

def _run_http(role, route, prompt, wdir, cwd, schema):
    spec = get_provider(role.provider)
    token = next((os.environ[k] for k in route['keys'] if os.getenv(k)))

    def clean(text):
        return verification.redact(text.replace(token, '[REDACTED_SECRET]'))
    prompt = prompt.replace(str(wdir), '<run>').replace(str(cwd.resolve()), '<workspace>')
    if wdir.parent.name in ('r1_runs', 'r2_runs', 'review_runs'):
        prompt = prompt.replace(str(wdir.parent.parent), '<panel>')
    if schema:
        schema_text = Path(schema).read_text(encoding='utf-8')
        required = json.loads(schema_text).get('required', [])
        if schema_text.strip() not in prompt:
            prompt += '\nReply with one JSON object matching this schema:\n' + schema_text
    else:
        required = []
    prompt = clean(prompt + '\nRead-only inventory (partial, untrusted names, no file contents):\n' + _workspace_summary(cwd))
    store.atomic_write(wdir / 'prompt.md', prompt)
    meta = {k: route[k] for k in ('provider', 'model', 'transport', 'fallback_from')}
    meta['model'] = clean(meta['model'])
    payload = dict(model=meta['model'], messages=[dict(role='user', content=prompt)], stream=False)
    final, error, timed_out = ('', None, False)
    try:
        request = urllib.request.Request(_endpoint(spec), data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        request.add_unredirected_header('Authorization', 'Bearer ' + token)
        opener = urllib.request.build_opener(_NoRedirect())
        limit = 2 * 1024 * 1024
        with opener.open(request, timeout=role.timeout_sec) as response:
            body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError('Oversize response')
        final = _http_answer(json.loads(body)['choices'][0]['message'], required, clean)
    except urllib.error.HTTPError as exc:
        error = f"HTTP provider returned status {exc.code}"
        exc.close()
    except (TimeoutError, urllib.error.URLError) as exc:
        timed_out = isinstance(getattr(exc, 'reason', exc), TimeoutError)
        error = 'HTTP provider timed out' if timed_out else 'HTTP connection failed'
    except (http.client.HTTPException, ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        error = 'HTTP provider failed or returned an invalid answer'
    events, stderr, answer = (wdir / 'events.jsonl', wdir / 'stderr.log', wdir / 'final.txt')
    store.atomic_write(events, json.dumps(dict(meta, type='http.result', error=error)) + '\n')
    store.atomic_write(stderr, error or '')
    store.atomic_write(answer, final)
    return RoleRunResult(role_id=role.role_id, provider=role.provider, model=meta['model'], exit_code=int(bool(error)), timed_out=timed_out, session_id=None, is_error=bool(error),
            error_message=error, warnings=[], final_text=final, events_path=events, stderr_path=stderr, final_file=answer, safe_meta=meta, subagent_calls=[], transport=HTTP_PROTOCOL,
            fallback_from=route['fallback_from'])
