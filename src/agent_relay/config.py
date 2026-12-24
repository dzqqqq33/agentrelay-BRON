"""Externalized runtime configuration and secret sanitization (zero hardcoded private paths)."""
import ast, io, tokenize
from itertools import groupby
import json
from pathlib import Path
import os
import re
import shutil
import tempfile
try:
    import tomllib
except ImportError:
    tomllib = None
SECRET_ENV_RE = re.compile('(API_KEY|AUTH_TOKEN|ACCESS_TOKEN|SECRET|PASSWORD|PRIVATE_KEY|BEARER)', re.IGNORECASE)
SECRET_VALUE_RE = re.compile('\\b(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})\\b')

def _loads_toml_fallback(text):
    # Python 3.10 subset. Tokenization keeps quoted comments and nested arrays intact.
    root = current = {}
    row = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT):
                continue
            if token.type != tokenize.NEWLINE:
                row.append(token.string)
                continue
            if row[0] == '[':
                many = row[:2] == ['[', '[']
                depth = 2 if many else 1
                keys = [''.join(parts).strip("\"'") for dot, parts in groupby(row[depth:-depth], lambda t: t == '.') if not dot]
                node = root
                for key in keys[:-1]:
                    node = node.setdefault(key, {})
                    if isinstance(node, list):
                        node = node[-1]
                if many:
                    current = {}
                    node.setdefault(keys[-1], []).append(current)
                else:
                    current = node.setdefault(keys[-1], {})
            else:
                idx = row.index('=')
                key = ''.join(row[:idx]).strip("\"'")
                values = [{'true':'True', 'false':'False'}.get(t, t) for t in row[idx+1:]]
                current[key] = ast.literal_eval(' '.join(values))
            row = []
    except tokenize.TokenError as exc:
        raise ValueError('Unclosed bracket in TOML') from exc
    except (IndexError, AttributeError, SyntaxError, TypeError) as exc:
        raise ValueError('Invalid TOML statement') from exc
    return root

def loads_toml(text):
    return tomllib.loads(text) if tomllib else _loads_toml_fallback(text)

def _path(key, default):
    return Path(os.getenv(key) or default).expanduser().resolve()

def relay_home():
    return _path('RELAY_HOME', '~/.agent-relay')

def runs_root():
    return _path('RELAY_ROOT', relay_home() / 'runs')

def panels_root():
    return _path('RELAY_PANELS_ROOT', relay_home() / 'panels')

def partner_root():
    root = relay_home()
    if not os.getenv('RELAY_HOME') and os.getenv('RELAY_ROOT'):
        runs = runs_root()
        root = runs.parent if runs.name == 'runs' else runs
    return _path('RELAY_PARTNER_ROOT', root)

def worktree_root():
    return _path('RELAY_WORKTREE_ROOT', relay_home() / 'worktrees')

def providers_config_path():
    return _path('RELAY_PROVIDERS_FILE', relay_home() / 'providers.toml')

def roles_config_path():
    return _path('RELAY_ROLES_FILE', relay_home() / 'roles.toml')

def temp_dir():
    path = _path('RELAY_TMPDIR', os.getenv('TMPDIR') or tempfile.gettempdir())
    path.mkdir(parents=True, exist_ok=True)
    return path

def agentapi_path():
    return os.environ.get('RELAY_AGENTAPI') or shutil.which('agentapi') or ''

def sanitize_env_for_verify(base_env=None):
    src = base_env if base_env is not None else os.environ
    cleaned = {k:v for k, v in src.items() if not SECRET_ENV_RE.search(k)}
    tmp = str(temp_dir())
    for name in ('TMPDIR', 'TMP', 'TEMP'):
        cleaned.setdefault(name, tmp)
    return cleaned

def redact_secrets(text):
    return text and SECRET_VALUE_RE.sub('[REDACTED_SECRET]', text)

def dump_profile_sections(data):
    from . import verification

    def literal(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False).replace('\x7f', '\\u007f')
    lines = [f'name = {literal(data["name"])}']
    for section in ('arbitration', 'execution_backend', 'analysts', 'executor', 'reviewer'):
        many = section == 'analysts'
        for values in data[section] if many else [data[section]]:
            lines.extend(('', f"[[{section}]]" if many else f"[{section}]"))
            for key, value in values.items():
                if value is not None:
                    lines.append(f"{key} = {literal(value)}")
    text = '\n'.join(lines) + '\n'
    if verification.redact(text) != text or re.search('(?i)--(?:api[-_]?key|password|token|secret|auth[-_]?token)\\b|://[^/\\s"]+:[^/\\s"]+@|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----', text):
        raise ValueError('Profile contains possible credentials. Use process environment variables instead.')
    return text
