"""Confined dashboard reads and panel reference checks."""
import json, os, re, stat
from pathlib import Path
from . import config, panel, verification

def state_root(path):
    path = Path(path).expanduser().absolute()
    if '..' in path.parts:
        raise PermissionError('Invalid state root')
    root = path.parent.resolve() / path.name
    safe(root, root)
    if root.exists() and (not root.is_dir()):
        raise ValueError('Expected a state directory')
    return root

def safe(root, path):
    if not path.is_absolute() or not path.is_relative_to(root) or '..' in path.parts:
        raise PermissionError('Path outside state root')
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise PermissionError('Symlinks and special files are forbidden')
    return path

def read_text(root, path, limit=4 * 1024 * 1024):
    return read_bytes(root, path, limit)[0].decode('utf-8')

def read_bytes(root, path, limit):
    safe(root, path)
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        with os.fdopen(os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent), 'rb') as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise PermissionError('Expected a regular file')
            data = stream.read(limit+1)
    finally:
        os.close(parent)
    if len(data) > limit:
        raise ValueError('State file too large')
    return data, stat.S_IMODE(mode)

_PRIVATE = re.compile('(?i)(?:^|_)(?:env|environ|environment|credentials?|password|passwd|secret|token|api_?key|private_key|authorization|cookie|argv|args|cmd|command|cwd|path|repo|worktree|session_id)(?:_|$)')
_ASSIGNMENT = re.compile('(?i)\\b(?:[\\w-]{0,100}(?:passwd|private_key)|authorization|cookie)["\']?\\s*[:=]\\s*(?:bearer\\s+)?(?:"[^"\\n]*"|\'[^\'\\n]*\'|[^\\s,;]+)')
_CREDENTIAL = re.compile('(?i)\\bbearer\\s+\\S+|(?<=://)[^\\s/@]+@|-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\\Z)', re.DOTALL)

def _secret_values():
    return tuple((value for key, value in os.environ.items() if len(value) >= 6 and (config.SECRET_ENV_RE.search(key) or key.lower().endswith(('_token', '_key', '_password', '_secret')))))

def _clean(text, secrets=None):
    text = verification.redact(text)
    text = _CREDENTIAL.sub('[REDACTED]', text)
    text = _ASSIGNMENT.sub('[REDACTED]', text)
    for secret in _secret_values() if secrets is None else secrets:
        text = text.replace(secret, '[REDACTED]')
    return text

def redact(data, *, panel_fields=True):
    secrets = _secret_values()

    def visit(item):
        if isinstance(item, dict):
            if not panel_fields:
                return {k: visit(v) for k,v in item.items()}
            return {_clean(str(k), secrets): visit(v) for k, v in item.items() if k != 'config' and (not _PRIVATE.search(str(k)))}
        if isinstance(item, (list, tuple)):
            return [visit(v) for v in item]
        if isinstance(item, str):
            return _clean(item, secrets) if panel_fields else verification.redact(item)
        return item
    return visit(data)

def fields(data, names):
    return {k: data[k] for k in names.split() if k in data and (data[k] is None or isinstance(data[k], (str, bool, int, float)))}

def _checked_ref(root, actual, expected):
    if actual != str(expected):
        raise PermissionError('Unexpected stored path')
    return safe(root, expected)

def panel_dir(root, pid):
    if panel._validate_panel_id(pid) != pid:
        raise ValueError('Noncanonical panel ID')
    directory = safe(root, root / 'panels' / pid)
    for name in ('.lock', 'panel.json', 'brief.md', 'r1', 'r2', 'arbitration.json', 'arbitration.md', 'spec.json', 'spec.md'):
        safe(root, directory / name)
    return directory

def r1_path(root, directory, role):
    if not isinstance(role,str) or not re.fullmatch('[A-Za-z0-9_@-][A-Za-z0-9_.@:-]{0,255}', role):
        raise ValueError('Invalid identifier')
    return safe(root, directory / 'r1' / f"{panel._safe_role_filename(role)}.json")

def read_panel(root, pid):
    directory = panel_dir(root, pid)
    state = json.loads(read_text(root, directory / 'panel.json'))
    if state['panel_id'] != pid:
        raise ValueError('Mismatched panel ID')
    _checked_ref(root, state['panel_dir'], directory)
    for role, sub in state['r1_submissions'].items():
        _checked_ref(root, sub['path'], r1_path(root, directory, role))
    for key in ('arbitration', 'spec'):
        if state.get(key):
            for suffix in ('json', 'md'):
                _checked_ref(root, state[key][f"{key}_{suffix}"], directory / f"{key}.{suffix}")
    return state
