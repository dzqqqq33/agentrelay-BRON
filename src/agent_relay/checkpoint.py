"""Worktree snapshots, candidate verification and conditional landing."""
import base64, difflib, errno, fnmatch, fcntl, math, os, platform, re, shutil, stat, subprocess, tempfile
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from uuid import uuid4
from . import config, verification
from .store import (ConflictError, atomic_write, audit, commit, latest_delivery_event, load, locked, timestamp,
                    verify_digest, fsync_dir, conflict, invalid)
LIMIT = 2 * 1024**2
CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
EXCLUDE = ("*.pyc", "*.onnx", "*.bin", "*.uint8", "*.fp4", "*.pt", "*.ckpt",
           "credentials.json", ".env", "*.env", "*.log")

def _is_ephemeral_cache(rel_path):
    p = Path(rel_path)
    return bool(CACHE_DIRS.intersection(p.parts)) or p.suffix == ".pyc"
COVERAGE = "Coverage: registered paths only (non-Git fallback mode; cannot prove no writes outside scope)"
REMOTE_FS_TYPES = {"nfs", "nfs4", "cifs", "smbfs", "fuse.sshfs"}

def _git_env(index=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    return dict(env, GIT_LITERAL_PATHSPECS='1', **(dict(GIT_INDEX_FILE=str(index)) if index else {}))

def _git_argv(repo, *args):
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsync=all",
            "-c", "user.name=agent-relay", "-c", "user.email=agent-relay@localhost", "-C", str(repo), *args, ]

def git(repo, *args, index=None, data=None, operator=False):
    argv = ['git', '-C', str(repo), *args] if operator else _git_argv(repo, *args)
    p = subprocess.run(argv, env=_git_env(index), input=data, capture_output=True)
    invalid(p.returncode, os.fsdecode(p.stderr).strip() or f'git {args[0]} failed')
    return p.stdout

def rev(repo, *args):
    return os.fsdecode(git(repo, 'rev-parse', *args)).strip()

@contextmanager
def detached(repo, sha):
    with tempfile.TemporaryDirectory(prefix='relay_verify_', dir=config.temp_dir()) as tmp:
        git(repo, 'worktree', 'add', '--detach', tmp, sha)
        try:
            yield Path(tmp)
        finally:
            git(repo, 'worktree', 'remove', '--force', tmp)

def local_fs_check(path):
    path = Path(path).resolve()
    while not path.exists() and path != path.parent:
        path = path.parent
    mountinfo = Path("/proc/self/mountinfo")
    if mountinfo.exists():
        mounts = {}
        for line in mountinfo.read_text(errors='replace').splitlines():
            fields, sep, info = line.partition(' - ')
            if sep:
                mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields.split()[4]))
                if path.is_relative_to(mount):
                    mounts[len(mount.parts)] = info.split()[0]
        invalid(mounts and mounts[max(mounts)] in REMOTE_FS_TYPES, f'Network filesystem not supported: {path}')
        return bool(mounts)
    if platform.system() == 'Darwin':
        with suppress(OSError, subprocess.SubprocessError):
            df = subprocess.run(['df', '-T', 'nfs,smbfs', str(path)], capture_output=True, timeout=5)
            invalid(not df.returncode and len(df.stdout.strip().splitlines()) > 1, f'Network filesystem not supported: {path}')
            return True
    return False

def initialize(*, repo, worker_cwd, worktree, from_head, min_free_gib, scope_files, state, worktree_root):
    cwd = (repo or worker_cwd or Path.cwd()).resolve(strict=True)
    if worktree:
        invalid(not (repo or worker_cwd) or scope_files, "--worktree requires a repo and excludes --scope-file")
        repo_root = Path(rev(cwd, "--show-toplevel"))
        common = rev(repo_root, "--git-common-dir")
        verified = all(local_fs_check(p) for p in (repo_root, repo_root / common, worktree_root))
        worktree_root.mkdir(parents=True, exist_ok=True)
        free_gib = shutil.disk_usage(worktree_root).free / 2**30
        if not math.isfinite(min_free_gib) or not 0 <= min_free_gib <= free_gib:
            raise ValueError(f"Insufficient disk space ({free_gib:.1f} GiB free < {min_free_gib} GiB required)")
        invalid(not from_head and git(repo_root, "status", "--porcelain", "-uall"), "Dirty repository. Pass --from-head")
        base, wt_path = rev(repo_root, "HEAD"), worktree_root.resolve() / state["id"]
        git(repo_root, "worktree", "add", "--detach", str(wt_path), base)
        ws = dict(mode="git", repo=str(repo_root), worktree_path=str(wt_path), base_commit=base, head=base,
                  current=base, accepted_sha=None, accepted_rev=None, local_fs_verified=verified,
                  git_dir=rev(wt_path, "--absolute-git-dir"))
        if state.get("config"):
            state["config"]["cwd"] = str(wt_path)
    else:
        ws = dict(mode="files", root=str(cwd), files={})
    ws.update(lifecycle="active", updated=timestamp())
    state.update(workspace=ws, checkpoints=[])
    for path in scope_files:
        register(ws, path)

def read_file(root, path):
    from .panel_io import read_bytes
    try:
        return read_bytes(root, root / path, LIMIT)
    except FileNotFoundError:
        return None, None

def register(ws, path):
    invalid(ws["mode"] != "files", "Registration requires a file workspace")
    root, files = Path(ws["root"]), ws["files"]
    data, mode = read_file(root, path)
    name = str((root / path).relative_to(root))
    if name in files:
        return
    size = len(data or b"")
    invalid(size + sum(f["size"] for f in files.values()) > 50 * 1024**2, "Snapshot limit exceeded")
    files[name] = dict(existed=data is not None, size=size, mode=mode, data=base64.b64encode(data or b"").decode())

def names(raw):
    return list(map(os.fsdecode, raw.rstrip(b"\0").split(b"\0"))) if raw else []

def tree(ws, directory):
    path, index = Path(ws['worktree_path']), directory / 'index'
    def listed(*args):
        return names(git(path, 'ls-files', '-z', *args, index=index))
    def stage(files):
        if files:
            git(path, 'add', '-f', '--pathspec-from-file=-', '--pathspec-file-nul', index=index,
                data=b'\0'.join(map(os.fsencode, files)) + b'\0')
    git(path, 'read-tree', ws['base_commit'], index=index)
    invalid(any(r.startswith('160000 ') for r in listed('-s')), 'Submodule contents require a separate workspace')
    git(path, 'add', '-u', index=index)
    added = set(names(git(path, 'ls-files', '--cached', '-z'))) - set(listed('--cached'))
    stage([f for f in sorted(added) if os.path.lexists(path / f) and not (path / f).is_dir()])
    excluded, additions = listed('--others', '--ignored', '--exclude-standard'), []
    for name in listed('--others', '--exclude-standard'):
        st = (path / name).lstat()
        regular = stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)
        (excluded if _excluded(Path(name)) or not regular or st.st_size > LIMIT else additions).append(name)
    stage(additions)
    return git(path, 'write-tree', index=index).decode().strip(), excluded

def file_diff(ws):
    chunks = []
    for name, old in ws["files"].items():
        data, mode = read_file(Path(ws["root"]), name)
        before = base64.b64decode(old["data"])
        if (data == before and mode == old["mode"]) or (data is None and not old["existed"]):
            continue
        chunks.append(f"diff --git a/{name} b/{name}\n".encode())
        if old["mode"] != mode:
            chunks.append(f"# mode {old['mode']} -> {mode}\n".encode())
        lines = difflib.diff_bytes(difflib.unified_diff, before.splitlines(True), (data or b"").splitlines(True),
                                   os.fsencode("a/" + name if old["existed"] else "/dev/null"),
                                   os.fsencode("b/" + name if data is not None else "/dev/null"))
        for line in lines:
            chunks.append(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n")
    return b"".join(chunks)

def _snapshot(state, ws, tmp, label, parent):
    tree_sha, excluded = tree(ws, tmp)
    path, ref = ws['worktree_path'], f"refs/relay/{state['id']}/{label}"
    sha = git(path, 'commit-tree', tree_sha, '-p', parent, '-m', f'relay {label}').decode().strip()
    git(path, 'update-ref', ref, sha)
    return sha, ref, excluded

def _diff(repo, base, head, option='--binary'):
    return git(repo, 'diff', '--no-ext-diff', '--no-textconv', option, base, head, '--')

def _changes(ws, sha):
    repo, base = ws['worktree_path'], ws['base_commit']
    return _diff(repo, base, sha), names(git(repo, 'diff', '--name-only', '-z', base, sha, '--'))

def capture(run, state, seq, body, missing):
    ws, previous, parent = state.get("workspace", {}), state["checkpoints"], run / "checkpoints"
    invalid(ws.get("lifecycle") != "active", "Checkpoint requires active workspace")
    rev = seq if seq is not None else f"manual-{len(previous) + 1}"
    parent.mkdir(exist_ok=True)
    fsync_dir(run)
    dest = parent / f"rev_{rev}"
    meta = dict(rev=rev, review=str(dest / "review"), created_at=timestamp())
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        tmp, pack = Path(temp), Path(temp) / 'pack'
        review = pack / 'review'
        review.mkdir(parents=True)
        if ws["mode"] == "git":
            invalid(missing, "--unbaselined requires a file workspace")
            repo, base = ws['worktree_path'], ws['base_commit']
            prev = previous[-1]['commit'] if previous else base
            sha, ref, excluded = _snapshot(state, ws, tmp, f'rev-{rev}', prev)
            meta.update(commit=sha, ref=ref, excluded_files=excluded)
            patch = _diff(repo, base, sha)
            if previous:
                atomic_write(review / 'incremental.patch', _diff(repo, prev, sha))
            stats = os.fsdecode(_diff(repo, base, sha, '--stat'))
            summary = '\n'.join([f'Base {base}', f'Checkpoint {sha}', f'Ref {ref}', stats, 'Excluded files', *excluded])
            ws["current"] = sha
        else:
            patch = file_diff(ws)
            meta["unbaselined"] = sorted(set(missing) | set(ws.get("unbaselined", [])))
            ws["unbaselined"] = meta["unbaselined"]
            summary = COVERAGE + "\n\nMissing baseline paths:\n" + "\n".join(meta["unbaselined"])
        atomic_write(review / "changes.patch", patch)
        atomic_write(review / "REVIEW.md", summary + "\n\n" + body + "\n")
        fsync_dir(pack)
        if dest.exists():
            dest.rename(tmp / "interrupted")
        pack.rename(dest)
        fsync_dir(parent)
    previous.append(meta)
    return dest, meta

def preflight(run, state, force=False, *, cleaning=False):
    ws, path = state["workspace"], Path(state["workspace"]["worktree_path"])
    conflict(any(a["status"] == "running" for a in state.get("attempts", [])), "Running attempt")
    conflict(any(h.get("status") == "running" for h in state.get("helpers", {}).values()), "Running helper subagent")
    if cleaning and not path.exists():
        return
    invalid(path.resolve() != path or Path(rev(path, '--show-toplevel')) != path, 'Workspace location changed')
    invalid(rev(path, '--absolute-git-dir') != ws['git_dir'], 'Expected isolated worktree')
    invalid(git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() != b"HEAD", "Conflict: worktree is on a branch")
    if force:
        return
    with tempfile.TemporaryDirectory(dir=run) as temp:
        snapshot_tree, excluded = tree(ws, Path(temp))
    dirty = names(git(path, "diff", "--name-only", "-z", ws["current"], snapshot_tree))
    staged = names(git(path, "diff", "--cached", "--name-only", "-z", "HEAD"))
    non_cache_excluded = [e for e in excluded if not _is_ephemeral_cache(e)]
    if rev(path, "HEAD") != ws["head"] or dirty or non_cache_excluded or staged:
        raise ConflictError("Conflict: HEAD/index/worktree " + repr(sorted(set(dirty + non_cache_excluded + staged))))

def rollback(run, state, *, to, apply=False, dest=None):
    ws = state["workspace"]
    target = next((c for c in state["checkpoints"] if str(c["rev"]) == str(to)), None)
    invalid(ws["mode"] != "git" or not target, "Expected a Git checkpoint")
    preflight(run, state)
    if apply:
        path = ws["worktree_path"]
        git(path, "reset", "--hard", ws["current"])
        git(path, "reset", "--hard", target["commit"])
        ws.update(head=target["commit"], current=target["commit"])
        return None
    out = (dest or run / "checkpoints" / f"recovery_rev_{to}").resolve()
    local_fs_check(out)
    git(ws["repo"], "worktree", "add", "--detach", str(out), target["commit"])
    return out

def changed_files(ws):
    if ws.get('mode') != 'git' or not (path := Path(ws['worktree_path'])).exists():
        return []
    diffs = [(ws['base_commit'], 'HEAD'), ('HEAD',), ('--cached', 'HEAD')]
    files = {f for args in diffs for f in names(git(path, 'diff', '--name-only', '-z', *args))}
    others = names(git(path, 'ls-files', '-z', '--others', '--exclude-standard'))
    return sorted(files | {f for f in others if not _excluded(Path(f))})

def _excluded(path):
    return _is_ephemeral_cache(path) or any(fnmatch.fnmatch(path.name, p) for p in EXCLUDE)

def _resolve_accepted_sha(state):
    ws, ev = state['workspace'], latest_delivery_event(state) or {}
    if ws.get('accepted_sha'):
        return ws['accepted_sha'], ws.get('accepted_rev', 'accepted')
    invalid(not ev.get('checkpoint_sha'), 'No accepted checkpoint SHA found to land')
    return ev['checkpoint_sha'], ev.get('checkpoint_rev', ev['seq'])

def _run_sync(run, state, cmd, timeout):
    ws = state["workspace"]
    ws.update(sync_status="running", sync_cmd=cmd, last_sync_error=None, sync_error=None)
    commit(run, state)
    try:
        result = verification.execute(Path(ws['repo']), cmd, timeout, None)
        ok, out = result['outcome'] == 'pass', result['output']
        if not ok:
            out = f"{result['outcome']} (exit {result['exit_code']}) {out}".strip()
    except OSError as exc:
        ok, out = False, type(exc).__name__
    error = None if ok else out
    ws.update(sync_status="ok" if ok else "failed", last_sync_error=error, sync_error=error, updated=timestamp())
    commit(run, state)
    return ok, out

def _target(repo):
    ref = rev(repo, "--symbolic-full-name", "HEAD")
    conflict(not ref.startswith("refs/heads/"), "Target repo is detached; checkout a branch first")
    return ref.removeprefix("refs/heads/"), rev(repo, "HEAD")

def _check_target(repo, branch, head):
    conflict(git(repo, "status", "--porcelain", "-uall"), "Target repo has uncommitted changes")
    conflict(_target(repo) != (branch, head), "Target branch or HEAD changed; retry land to reverify")

def _check_tree(repo, expected):
    conflict(git(repo, 'write-tree').strip() != expected.encode() or git(repo, 'diff-files', '--name-only'), 'Tree changed')

def _check_commit(repo, sha, parent, tree_sha):
    if git(repo, "show", "-s", "--format=%P %T", sha).decode().split() != [parent, tree_sha]:
        raise ConflictError("Landed commit parent or tree differs from verified candidate")

def _apply_candidate(run, state, repo, intent, patch):
    parent, branch = intent["target_prev_head"], intent["target_branch"]
    sha = intent.get("commit_sha")
    update = f"update HEAD {sha} {parent}" if sha else f"verify HEAD {parent}"
    with subprocess.Popen(_git_argv(repo, "update-ref", "--stdin"), env=_git_env(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
        try:
            proc.stdin.write(f"start\n{update}\nprepare\n")
            proc.stdin.flush()
            if proc.stdout.readline() != "start: ok\n" or proc.stdout.readline() != "prepare: ok\n":
                raise ConflictError("Cannot lock expected target HEAD; retry land to reverify")
            _check_target(repo, branch, parent)
            state["workspace"]["land_intent"] = intent
            commit(run, state)
            if patch:
                git(repo, "apply", "--index", data=patch)
            _check_tree(repo, intent["candidate_tree_sha"])
            conflict(_target(repo) != (branch, parent), "Target moved during apply; inspect staged changes")
            output, _ = proc.communicate("commit\n")
            conflict(proc.returncode or output != "commit: ok\n", "Target ref update failed; inspect HEAD and index")
        except BrokenPipeError as exc:
            raise ConflictError("Target ref transaction interrupted; inspect HEAD and index") from exc
    if sha:
        _check_target(repo, branch, sha)
        _check_commit(repo, sha, parent, intent["candidate_tree_sha"])

def _reverify(run, state, locks, patch, branch, head, sha, cmd, policy):
    ws, cfg, aid = state['workspace'], state.get('verify_config') or {}, str(uuid4())
    repo, timeout = Path(ws['repo']), int(cfg.get('timeout_sec', 300))
    log = run / "candidate_verifications" / aid / "verify.log"
    record = dict(attempt_id=aid, target_branch=branch, target_head=head, accepted_sha=sha,
                  base_commit=ws["base_commit"], started_at=timestamp(), outcome="running", exit_code=None,
                  candidate_tree_sha=None, cmd=config.redact_secrets(cmd), timeout_sec=timeout, policy=policy,
                  config_digest=verify_digest(cmd, policy, timeout), log_path=str(log))
    result = dict(outcome="env_error", exit_code=None)
    try:
        log.parent.mkdir(parents=True)
        with detached(repo, head) as path:
            if patch:
                git(path, 'apply', '--index', data=patch)
            record['candidate_tree_sha'] = git(path, 'write-tree').decode().strip()
            state.setdefault('candidate_verifications', []).append(record)
            commit(run, state)
            if locks is not None:
                locks.close()
            result = verification.execute(path, cmd, timeout, log)
            if result['outcome'] == 'pass':
                _check_tree(path, record['candidate_tree_sha'])
                conflict(rev(path, 'HEAD') != head, 'Verification moved candidate HEAD')
    except ConflictError as exc:
        result.update(outcome="tree_changed", error=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result.update(outcome="env_error", error=f"Candidate setup or cleanup failed ({type(exc).__name__})")
    finally:
        if locks is not None:
            locks.close()
            locks.enter_context(locked(run))
            state.clear()
            state.update(load(run))
    attempts = state.setdefault("candidate_verifications", [])
    saved = next((a for a in attempts if a["attempt_id"] == aid), None)
    conflict(saved != record and result["outcome"] == "pass", "Candidate verification record changed; retry land")
    if saved is None:
        attempts.append(record)
        saved = record
    saved.update(result, finished_at=timestamp())
    audit(state, "candidate_verified", attempt_id=aid, outcome=result["outcome"])
    commit(run, state)
    conflict(result['outcome'] != 'pass', f"Candidate verification {result['outcome']} ({aid}). Inspect {log}")
    if (state.get("next") != "closed" or state.get("workspace") != ws
            or _resolve_accepted_sha(state)[0] != sha or (state.get("verify_config") or {}) != cfg):
        raise ConflictError("Accepted workspace or verification configuration changed; retry land")
    preflight(run, state)
    _check_target(repo, branch, head)
    return saved

@contextmanager
def _landing(run, state):
    # The repo directory stays locked even while candidate tests release the board.
    with ExitStack() as target, ExitStack() as board:
        locks = board if state is None else None
        if state is None:
            board.enter_context(locked(run))
            state = load(run)
        ws = state.get('workspace') or {}
        invalid(ws.get('mode') != 'git', 'Land requires a Git worktree workspace')
        fd = os.open(ws['repo'], os.O_RDONLY | os.O_DIRECTORY)
        target.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise
            raise ConflictError('Another land owns this target worktree') from exc
        yield state, locks

def _recover(repo, branch, head, sha, patch, intent, result):
    conflict(intent['accepted_sha'] != sha or intent['target_branch'] != branch, 'Previous land intent for another target')
    parent, tree_sha = intent['target_prev_head'], intent.get('candidate_tree_sha')
    if head == parent:
        if not tree_sha:
            return
        conflict(intent.get('commit_requested') or intent.get('commit_sha'), 'Unresolved commit intent; inspect HEAD and index')
        _check_tree(repo, tree_sha)
    else:
        _check_target(repo, branch, head)
        if tree_sha:
            conflict(head != intent.get('commit_sha'), 'Target changed after land intent; inspect before retry')
            _check_commit(repo, head, parent, tree_sha)
        else:
            actual = git(repo, 'show', '-s', '--format=%P', head).decode().strip()
            conflict(actual != parent or _diff(repo, parent, head) != patch, 'Target differs from previous land intent')
        result.update(committed=True, commit_sha=head)
    if tree_sha:
        result.update(candidate_tree_sha=tree_sha, candidate_attempt_id=intent.get('candidate_attempt_id'))
    result['recovered'] = True

def _install(run, state, repo, intent, patch, message, candidate):
    head, branch = intent['target_prev_head'], intent['target_branch']
    if candidate:
        tree_sha = candidate['candidate_tree_sha']
    else:
        with tempfile.TemporaryDirectory(dir=config.temp_dir()) as tmp:
            index = Path(tmp) / 'index'
            git(repo, 'read-tree', head, index=index)
            if patch:
                git(repo, 'apply', '--cached', index=index, data=patch)
            tree_sha = git(repo, 'write-tree', index=index).decode().strip()
    intent.update(candidate_tree_sha=tree_sha, candidate_attempt_id=(candidate or {}).get('attempt_id'))
    if candidate and message:
        intent['commit_sha'] = git(repo, 'commit-tree', tree_sha, '-p', head, '-m', message, operator=True).decode().strip()
    if not candidate:
        intent['commit_requested'] = bool(message)
    _apply_candidate(run, state, repo, intent, patch)
    if message and not candidate:
        # Ordinary commits retain the operator's hooks and signing configuration.
        conflict(_target(repo) != (branch, head), 'Target moved before commit')
        git(repo, 'commit', '-m', message, operator=True)
        intent['commit_sha'] = rev(repo, 'HEAD')
        commit(run, state)
        _check_commit(repo, intent['commit_sha'], head, tree_sha)
        _check_target(repo, branch, intent['commit_sha'])
        _check_tree(repo, tree_sha)

def land(run, state=None, *, commit_msg=None, sync_cmd=None, do_clean=False, dry_run=False, retry_sync=False,
         sync_timeout=300, verify_cmd=None, approve_reverify=False, skip_reverify=False, skip_reverify_reason=None):
    invalid(sum((verify_cmd is not None, approve_reverify, skip_reverify)) > 1, 'Choose only one verification override')
    invalid(verify_cmd is not None and not verify_cmd.strip(), '--verify-cmd must not be empty')
    invalid(skip_reverify_reason is not None and not skip_reverify, '--skip-reverify-reason requires --skip-reverify')
    invalid(dry_run and retry_sync, '--dry-run cannot retry sync')
    invalid(not math.isfinite(sync_timeout) or sync_timeout <= 0, 'Invalid sync timeout')
    with _landing(run, state) as (state, locks):
        ws = state['workspace']
        repo = Path(ws['repo'])
        if retry_sync:
            invalid(ws['lifecycle'] not in ('merged', 'cleaned'), '--retry-sync requires an already-merged workspace')
            conflict(ws.get('sync_status') != 'failed' or not ws.get('landed_commit'), 'Retry requires a failed sync')
            sync_cmd = sync_cmd or ws.get('sync_cmd')
            invalid(not sync_cmd, 'No sync command recorded or provided')
            result = dict(repo=str(repo), branch=ws.get('landed_branch'), landed_commit=ws['landed_commit'],
                          cleaned=False, recovered=False)
        else:
            invalid(state['next'] != 'closed' or ws['lifecycle'] != 'accepted', 'Land requires an accepted (closed) delivery')
            invalid(sync_cmd and not commit_msg, '--sync-cmd requires --commit-msg')
            sha, revision = _resolve_accepted_sha(state)
            branch, head = _target(repo)
            patch, files = _changes(ws, sha)
            result = dict(repo=str(repo), branch=branch, checkpoint_rev=revision, accepted_sha=sha, files=files,
                          dry_run=bool(dry_run), committed=False, commit_sha=None, synced=False, cleaned=False, recovered=False)
            if intent := ws.get('land_intent'):
                _recover(repo, branch, head, sha, patch, intent, result)
            if not result['recovered']:
                preflight(run, state)
                _check_target(repo, branch, head)
                if patch:
                    git(repo, 'apply', '--check', '--index', data=patch)
            if dry_run:
                return result
            if result['recovered']:
                sync_cmd = sync_cmd or intent.get('sync_cmd')
            else:
                cfg = state.get('verify_config') or {}
                policy = 'explicit' if verify_cmd is not None else cfg.get('policy', 'off')
                cmd = verify_cmd or (cfg.get('cmd') if policy in ('ask', 'auto') else None)
                candidate = None
                if skip_reverify:
                    audit(state, 'candidate_waived', target_branch=branch, target_head=head, accepted_sha=sha,
                          skip_reverify=True, reason=config.redact_secrets(skip_reverify_reason or ''))
                    result['skip_reverify'] = True
                elif head != ws['base_commit'] and cmd:
                    conflict(policy == 'ask' and not approve_reverify, 'Target moved; authorize tests with --approve-reverify')
                    candidate = _reverify(run, state, locks, patch, branch, head, sha, cmd, policy)
                    ws = state['workspace']
                intent = dict(target_branch=branch, target_prev_head=head, accepted_sha=sha, started_at=timestamp(), sync_cmd=sync_cmd)
                _install(run, state, repo, intent, patch, commit_msg if files else None, candidate)
                result.update(committed=bool(intent.get('commit_sha')), commit_sha=intent.get('commit_sha'),
                              candidate_tree_sha=intent['candidate_tree_sha'], candidate_attempt_id=intent['candidate_attempt_id'])
            if 'candidate_tree_sha' in result:
                ws.update(candidate_tree_sha=result['candidate_tree_sha'], candidate_attempt_id=result['candidate_attempt_id'])
            ws.update(lifecycle='merged', updated=timestamp(), landed_branch=branch, landed_commit=result['commit_sha'],
                      sync_cmd=sync_cmd, sync_status='pending' if sync_cmd and result['committed'] else 'none',
                      sync_error=None, last_sync_error=None)
            ws.pop('land_intent', None)
            audit(state, 'land_recovered' if result['recovered'] else 'landed', accepted_sha=sha[:8], landed_commit=result['commit_sha'])
            commit(run, state)
        if sync_cmd and (retry_sync or result['committed']):
            ok, out = _run_sync(run, state, sync_cmd, sync_timeout)
            invalid(not ok, f'Commit merged but sync failed (rerun with --retry-sync): {out}')
            result.update(synced=True, sync_output=out)
        if do_clean and ws['lifecycle'] != 'cleaned':
            clean(run, state)
            commit(run, state)
            result['cleaned'] = True
        return result

def create_helper_worktree(run, state, helper_id, wt_root):
    ws = state.get("workspace")
    invalid(not ws or ws.get("mode") != "git", "Helper worktree mode requires a Git worktree parent run")
    wt_root.mkdir(parents=True, exist_ok=True)
    helper_wt = wt_root.resolve() / f"{state['id']}_h_{helper_id[:8]}"
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        base, _, _ = _snapshot(state, ws, Path(tmp), 'helper-base-' + helper_id[:8], ws['base_commit'])
    git(ws['repo'], 'worktree', 'add', '--detach', str(helper_wt), base)
    return helper_wt, base

def capture_helper_diff(run, state, helper, helper_dir):
    path = helper.get('worktree_path')
    if helper.get('workspace_mode') != 'worktree' or not path or not Path(path).exists():
        return dict(head_commit=None, files=[], patch_path=None)
    with tempfile.TemporaryDirectory(dir=helper_dir) as tmp:
        label = 'helper-head-' + helper['helper_id'][:8]
        head, _, excluded = _snapshot(state, helper, Path(tmp), label, helper['base_commit'])
    patch, files = _changes(helper, head)
    atomic_write(helper_dir / 'changes.patch', patch)
    return dict(head_commit=head, files=files, excluded=excluded, patch_path=str(helper_dir / 'changes.patch'))

def land_helper_patch(state, helper):
    conflict(state['next'] in ('user', 'closed'), 'Parent run paused or closed')
    invalid(helper['workspace_mode'] != 'worktree', 'Only worktree helpers can be landed')
    conflict(helper['status'] != 'completed', 'Helper is not completed')
    result = dict(name=helper['name'], already_landed=bool(helper.get('landed')), files=helper.get('files', []))
    if not result['already_landed']:
        path, repo = Path(helper.get('patch_path') or ''), state['workspace']['worktree_path']
        invalid(not path.is_file(), f'Helper patch not found: {path}')
        if patch := path.read_bytes():
            try:
                git(repo, 'apply', '--check', data=patch)
                git(repo, 'apply', data=patch)
            except ValueError:
                git(repo, 'apply', '--check', '--3way', data=patch)
                git(repo, 'apply', '--3way', data=patch)
                git(repo, 'reset', '-q', 'HEAD', '--')
        helper.update(landed=True, landed_at=timestamp())
    return result

def remove_helper_worktree(repo, run_id, helper):
    wt = helper.get("worktree_path")
    if wt and Path(wt).exists():
        git(repo, 'worktree', 'remove', '--force', wt)
    for kind in ('helper-base', 'helper-head'):
        with suppress(ValueError):
            git(repo, 'update-ref', '-d', f"refs/relay/{run_id}/{kind}-{helper['helper_id'][:8]}")

def clean(run, state, force=False):
    ws = state['workspace']
    invalid(ws['mode'] != 'git', 'Expected Git worktree')
    path = Path(ws['worktree_path'])
    preflight(run, state, force, cleaning=True)
    invalid(ws["lifecycle"] not in ("merged", "archived", "cleaned") and not force, "Mark merged or archived first")
    for h in state.get("helpers", {}).values():
        remove_helper_worktree(ws["repo"], state["id"], h)
    listed = git(ws["repo"], "worktree", "list", "--porcelain", "-z").split(b"\0")
    if path.exists() or b"worktree " + os.fsencode(path) in listed:
        git(ws["repo"], "worktree", "remove", "--force", str(path))
    prefix = f"refs/relay/{state['id']}/"
    for ref in git(ws["repo"], "for-each-ref", "--format=%(refname)", prefix).splitlines():
        git(ws["repo"], "update-ref", "-d", os.fsdecode(ref))
    ws.update(lifecycle="cleaned", updated=timestamp())
