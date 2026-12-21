"""Cross-platform Git worktree checkpoints, SHA-locked landing, rollback, and helper snapshots."""
import base64
from contextlib import ExitStack
import difflib
import errno
import fnmatch
import fcntl
import math
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from uuid import uuid4

from . import config, verification
from .store import ConflictError, atomic_write, audit, commit, latest_delivery_event, load, locked, timestamp, verify_digest

LIMIT = 2 * 1024**2
CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
EXCLUDE = (
    "*.pyc", "*.onnx", "*.bin", "*.uint8", "*.fp4", "*.pt", "*.ckpt",
    "credentials.json", ".env", "*.env", "*.log",
)


def _is_ephemeral_cache(rel_path: str) -> bool:
    p = Path(rel_path)
    return bool(CACHE_DIRS.intersection(p.parts)) or p.suffix == ".pyc"
COVERAGE = "Coverage: registered paths only (non-Git fallback mode; cannot prove no writes outside scope)"
REMOTE_FS_TYPES = {"nfs", "nfs4", "cifs", "smbfs", "fuse.sshfs"}


def _git_env(index=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    env["GIT_LITERAL_PATHSPECS"] = "1"
    return env


def _git_argv(repo, *args):
    return [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsync=all",
        "-c", "user.name=agent-relay", "-c", "user.email=agent-relay@localhost",
        "-C", str(repo), *args,
    ]


def git(repo, *args, index=None, data=None) -> bytes:
    p = subprocess.run(_git_argv(repo, *args), env=_git_env(index), input=data, capture_output=True)
    if p.returncode:
        raise ValueError(os.fsdecode(p.stderr).strip() or f"git {args[0]} failed")
    return p.stdout


def local_fs_check(path: Path) -> bool:
    """Reject known network filesystems; return True if proven local, False if platform cannot verify."""
    path = Path(path).resolve()
    while not path.exists() and path != path.parent:
        path = path.parent
    mountinfo = Path("/proc/self/mountinfo")
    if mountinfo.exists():
        mounts = []
        for line in mountinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if " - " not in line:
                continue
            fields, info = line.split(" - ", 1)
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields.split()[4]))
            if path.is_relative_to(mount):
                mounts.append((len(mount.parts), info.split()[0]))
        if not mounts:
            return False
        fstype = sorted(mounts, key=lambda item: item[0])[-1][1]
        if fstype in REMOTE_FS_TYPES:
            raise ValueError(f"Network filesystem not supported for Git worktree ({fstype}): {path}")
        return True
    # macOS / non-proc fallback: best-effort df check, never crash due to missing /proc
    try:
        if platform.system() == "Darwin":
            proc = subprocess.run(["df", "-T", "nfs,smbfs", str(path)], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0 and len(proc.stdout.strip().splitlines()) > 1:
                raise ValueError(f"Network filesystem not supported for Git worktree: {path}")
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def initialize(
    *,
    repo: Path | None,
    worker_cwd: Path | None,
    worktree: bool,
    from_head: bool,
    min_free_gib: float,
    scope_files: list[str],
    state: dict,
    worktree_root: Path,
) -> None:
    cwd = (repo or worker_cwd or Path.cwd()).resolve(strict=True)
    if worktree:
        if not (repo or worker_cwd) or scope_files:
            raise ValueError("--worktree requires --repo or --worker-cwd and excludes --scope-file")
        repo_root = Path(os.fsdecode(git(cwd, "rev-parse", "--show-toplevel")).strip())
        common = os.fsdecode(git(repo_root, "rev-parse", "--git-common-dir")).strip()
        verified = all(local_fs_check(p) for p in (repo_root, repo_root / common, worktree_root))
        worktree_root.mkdir(parents=True, exist_ok=True)
        free_gib = shutil.disk_usage(worktree_root).free / 2**30
        if not math.isfinite(min_free_gib) or not 0 <= min_free_gib <= free_gib:
            raise ValueError(f"Insufficient disk space ({free_gib:.1f} GiB free < {min_free_gib} GiB required)")
        if git(repo_root, "status", "--porcelain", "-uall") and not from_head:
            raise ValueError("Dirty repository. Commit first or pass --from-head")
        base = git(repo_root, "rev-parse", "HEAD").decode().strip()
        wt_path = worktree_root.resolve() / state["id"]
        git(repo_root, "worktree", "add", "--detach", str(wt_path), base)
        ws = dict(
            mode="git",
            repo=str(repo_root),
            worktree_path=str(wt_path),
            base_commit=base,
            head=base,
            current=base,
            accepted_sha=None,
            accepted_rev=None,
            local_fs_verified=verified,
            git_dir=os.fsdecode(git(wt_path, "rev-parse", "--absolute-git-dir")).strip(),
        )
        if state.get("config"):
            state["config"]["cwd"] = str(wt_path)
    else:
        ws = dict(mode="files", root=str(cwd), files={})
    ws.update(lifecycle="active", updated=timestamp())
    state.update(workspace=ws, checkpoints=[])
    for path in scope_files:
        register(ws, path)


def read_file(root: Path, path) -> tuple[bytes | None, int | None]:
    path = root / path
    if not path.is_relative_to(root) or ".." in path.parts:
        raise ValueError(f"Unsafe path: {path}")
    parts = path.relative_to(root).parts
    if not parts:
        raise ValueError(f"Expected a file: {path}")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root, directory_flags)
        stack.callback(os.close, directory)
        try:
            for component in parts[:-1]:
                directory = os.open(component, directory_flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None, None
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > LIMIT:
            raise ValueError(f"Special or oversized file: {path}")
        data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError(f"Oversized file: {path}")
        return data, stat.S_IMODE(st.st_mode)


def register(ws: dict, path) -> None:
    if ws["mode"] != "files":
        raise ValueError("Registration requires a file workspace")
    root = Path(ws["root"])
    data, mode = read_file(root, path)
    name = str((root / path).relative_to(root))
    files = ws["files"]
    if name in files:
        return
    size = len(data or b"")
    if size + sum(f["size"] for f in files.values()) > 50 * 1024**2:
        raise ValueError("Snapshot limit exceeded")
    files[name] = dict(
        existed=data is not None, size=size, mode=mode,
        data=base64.b64encode(data or b"").decode(),
    )


def names(raw: bytes) -> list[str]:
    return list(map(os.fsdecode, raw.rstrip(b"\0").split(b"\0"))) if raw else []


def tree_at(worktree_path: Path, base_commit: str, temp_dir: Path) -> tuple[str, list[str]]:
    path = Path(worktree_path)
    index = temp_dir / "index"
    git(path, "read-tree", base_commit, index=index)
    if any(row.startswith(b"160000 ") for row in git(path, "ls-files", "-s", "-z", index=index).split(b"\0")):
        raise ValueError("Submodule contents require a separate workspace")
    # Update all tracked paths. An explicit "." can fail to match on an
    # empty base tree. Untracked files go through the filters below.
    git(path, "add", "-u", index=index)
    tracked = set(names(git(path, "ls-files", "--cached", "-z")))
    indexed = set(names(git(path, "ls-files", "--cached", "-z", index=index)))
    additions = [
        os.fsencode(n) for n in sorted(tracked - indexed)
        if os.path.lexists(path / n) and not (path / n).is_dir()
    ]
    if additions:
        git(path, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            index=index, data=b"\0".join(additions) + b"\0")
    others = names(git(path, "ls-files", "-z", "--others", "--exclude-standard", index=index))
    excluded = names(git(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", index=index))
    add = []
    for name in others:
        file = path / name
        st = file.lstat()
        if (
            _is_ephemeral_cache(name)
            or any(fnmatch.fnmatch(file.name, p) for p in EXCLUDE)
            or not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode))
            or st.st_size > LIMIT
        ):
            excluded.append(name)
        else:
            add.append(os.fsencode(name))
    if add:
        git(path, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            index=index, data=b"\0".join(add) + b"\0")
    return git(path, "write-tree", index=index).decode().strip(), excluded


def tree(ws: dict, directory: Path) -> tuple[str, list[str]]:
    return tree_at(Path(ws["worktree_path"]), ws["base_commit"], directory)


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_bytes(path: Path, content: bytes) -> None:
    with path.open("wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def file_diff(ws: dict) -> bytes:
    chunks = []
    for name, old in ws["files"].items():
        data, mode = read_file(Path(ws["root"]), name)
        before = base64.b64decode(old["data"])
        if (data == before and mode == old["mode"]) or (data is None and not old["existed"]):
            continue
        chunks.append(f"diff --git a/{name} b/{name}\n".encode())
        if old["mode"] != mode:
            chunks.append(f"# mode {old['mode']} -> {mode}\n".encode())
        lines = difflib.diff_bytes(
            difflib.unified_diff, before.splitlines(True), (data or b"").splitlines(True),
            os.fsencode("a/" + name if old["existed"] else "/dev/null"),
            os.fsencode("b/" + name if data is not None else "/dev/null"),
        )
        for line in lines:
            chunks.append(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n")
    return b"".join(chunks)


def capture(run: Path, state: dict, seq: int | None, body: str, missing: list[str]) -> tuple[Path, dict]:
    ws = state.get("workspace", {})
    if ws.get("lifecycle") != "active":
        raise ValueError("Checkpoint requires active workspace")
    previous = state["checkpoints"]
    rev = seq if seq is not None else f"manual-{len(previous) + 1}"
    parent = run / "checkpoints"
    parent.mkdir(exist_ok=True)
    fsync_dir(run)
    dest = parent / f"rev_{rev}"
    meta = dict(rev=rev, review=str(dest / "review"), created_at=timestamp())
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        tmp = Path(temp)
        pack = tmp / "pack"
        review = pack / "review"
        review.mkdir(parents=True)
        if ws["mode"] == "git":
            if missing:
                raise ValueError("--unbaselined requires a file workspace")
            repo = ws["worktree_path"]
            base = ws["base_commit"]
            prev = previous[-1]["commit"] if previous else base
            snapshot_tree, excluded = tree(ws, tmp)
            sha = git(repo, "commit-tree", snapshot_tree, "-p", prev, "-m", f"relay {rev}").decode().strip()
            ref = f"refs/relay/{state['id']}/rev-{rev}"
            git(repo, "update-ref", ref, sha)
            meta.update(commit=sha, ref=ref, excluded_files=excluded)

            def diff(start, option):
                return git(repo, "diff", "--no-ext-diff", "--no-textconv", option, start, sha, "--")

            patch = diff(base, "--binary")
            if previous:
                write_bytes(review / "incremental.patch", diff(prev, "--binary"))
            summary = (
                f"Base {base}\nCheckpoint {sha}\nRef {ref}\n\n"
                + os.fsdecode(diff(base, "--stat"))
                + "\nExcluded files\n"
                + "\n".join(excluded)
            )
            ws["current"] = sha
        else:
            patch = file_diff(ws)
            meta["unbaselined"] = sorted(set(missing) | set(ws.get("unbaselined", [])))
            ws["unbaselined"] = meta["unbaselined"]
            summary = COVERAGE + "\n\nMissing baseline paths:\n" + "\n".join(meta["unbaselined"])
        write_bytes(review / "changes.patch", patch)
        atomic_write(review / "REVIEW.md", summary + "\n\n" + body + "\n")
        fsync_dir(pack)
        if dest.exists():
            dest.rename(tmp / "interrupted")
        pack.rename(dest)
        fsync_dir(parent)
    previous.append(meta)
    return dest, meta


def preflight(run: Path, state: dict, force: bool = False, target_sha: str | None = None) -> None:
    ws = state["workspace"]
    path = Path(ws["worktree_path"])
    if any(a["status"] == "running" for a in state.get("attempts", [])):
        raise ConflictError("Running attempt")
    if any(h.get("status") == "running" for h in state.get("helpers", {}).values()):
        raise ConflictError("Running helper subagent")
    if path.resolve() != path or Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel")).strip()) != path:
        raise ValueError("Workspace location changed")
    if os.fsdecode(git(path, "rev-parse", "--absolute-git-dir")).strip() != ws["git_dir"]:
        raise ValueError("Expected isolated worktree")
    if git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() != b"HEAD":
        raise ValueError("Conflict: worktree is on a branch")
    if force:
        return
    with tempfile.TemporaryDirectory(dir=run) as temp:
        snapshot_tree, excluded = tree(ws, Path(temp))
    ref_sha = target_sha or ws["current"]
    dirty = names(git(path, "diff", "--name-only", "-z", ref_sha, snapshot_tree))
    staged = names(git(path, "diff", "--cached", "--name-only", "-z", "HEAD"))
    non_cache_excluded = [e for e in excluded if not _is_ephemeral_cache(e)]
    if git(path, "rev-parse", "HEAD").decode().strip() != ws["head"] or dirty or non_cache_excluded or staged:
        raise ConflictError("Conflict: HEAD/index/worktree " + repr(sorted(set(dirty + non_cache_excluded + staged))))


def rollback(run: Path, state: dict, *, to: str, apply: bool = False, dest: Path | None = None) -> Path | None:
    ws = state["workspace"]
    target = next((c for c in state["checkpoints"] if str(c["rev"]) == str(to)), None)
    if ws["mode"] != "git" or not target:
        raise ValueError("Expected a Git checkpoint")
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


def changed_files(ws: dict) -> list[str]:
    if ws.get("mode") != "git":
        return []
    path = Path(ws["worktree_path"])
    if not path.exists():
        return []
    files = set(names(git(path, "diff", "--name-only", "-z", ws["base_commit"], "HEAD")))
    files.update(names(git(path, "diff", "--name-only", "-z", "HEAD")))
    files.update(names(git(path, "diff", "--cached", "--name-only", "-z", "HEAD")))
    for name in names(git(path, "ls-files", "-z", "--others", "--exclude-standard")):
        f = path / name
        if "__pycache__" in f.parts or any(fnmatch.fnmatch(f.name, p) for p in EXCLUDE):
            continue
        files.add(name)
    return sorted(files)


def _resolve_accepted_sha(state: dict) -> tuple[str, str | int]:
    ws = state["workspace"]
    if ws.get("accepted_sha"):
        return ws["accepted_sha"], ws.get("accepted_rev", "accepted")
    ev = latest_delivery_event(state)
    if ev and ev.get("checkpoint_sha"):
        return ev["checkpoint_sha"], ev.get("checkpoint_rev", ev["seq"])
    raise ValueError("No accepted checkpoint SHA found to land")


def _run_sync(run, state, cmd, timeout):
    ws = state["workspace"]
    ws.update(sync_status="running", sync_cmd=cmd, last_sync_error=None, sync_error=None)
    commit(run, state)
    try:
        with tempfile.TemporaryDirectory(dir=config.temp_dir()) as tmp:
            log = Path(tmp) / "sync.log"
            result = verification.execute(Path(ws["repo"]), cmd, timeout, log)
            ok = result["outcome"] == "pass"
            out = log.read_text(errors="replace").strip()[-4096:]
            if not ok:
                out = f"{result['outcome']} (exit {result['exit_code']}) {out}".strip()
    except OSError as exc:
        ok, out = False, type(exc).__name__
    error = None if ok else out
    ws.update(sync_status="ok" if ok else "failed", last_sync_error=error, sync_error=error, updated=timestamp())
    commit(run, state)
    return ok, out


def _target(repo: Path) -> tuple[str, str]:
    ref = git(repo, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
    if not ref.startswith("refs/heads/"):
        raise ConflictError("Target repo is detached; checkout a branch first")
    return ref.removeprefix("refs/heads/"), git(repo, "rev-parse", "HEAD").decode().strip()


def _check_target(repo: Path, branch: str, head: str) -> None:
    if git(repo, "status", "--porcelain", "-uall"):
        raise ConflictError("Target repo has uncommitted changes; inspect the index and worktree")
    if _target(repo) != (branch, head):
        raise ConflictError("Target branch or HEAD changed; retry land to reverify")


def _check_tree(repo: Path, expected: str) -> None:
    if git(repo, "write-tree").decode().strip() != expected or git(repo, "diff-files", "--name-only"):
        raise ConflictError("Index or tracked files differ from the candidate tree")


def _check_commit(repo: Path, sha: str, parent: str, tree_sha: str) -> None:
    if git(repo, "show", "-s", "--format=%P %T", sha).decode().split() != [parent, tree_sha]:
        raise ConflictError("Landed commit parent or tree differs from verified candidate")


def _candidate_commit(repo: Path, parent: str, tree_sha: str, message: str) -> str:
    # Use the operator's identity, not checkpoint.git's synthetic author.
    proc = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", tree_sha, "-p", parent, "-m", message],
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        capture_output=True, text=True,
    )
    if proc.returncode:
        raise ConflictError("Cannot create candidate commit; check Git identity and configuration")
    return proc.stdout.strip()


def _apply_candidate(run: Path, state: dict, repo: Path, intent: dict, patch: bytes) -> None:
    """Reserve HEAD and its referent before touching the real index.

    Closing stdin without a commit aborts the prepared Git transaction.
    """
    parent = intent["target_prev_head"]
    branch = intent["target_branch"]
    sha = intent.get("commit_sha")
    update = f"update HEAD {sha} {parent}" if sha else f"verify HEAD {parent}"
    with subprocess.Popen(
        _git_argv(repo, "update-ref", "--stdin"), env=_git_env(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    ) as proc:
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
            if _target(repo) != (branch, parent):
                raise ConflictError("Target moved during apply; inspect staged changes")
            output, _ = proc.communicate("commit\n")
            if proc.returncode or output != "commit: ok\n":
                raise ConflictError("Target ref update failed; inspect HEAD and staged changes")
        except BrokenPipeError as exc:
            raise ConflictError("Target ref transaction interrupted; inspect HEAD and index") from exc
    if sha:
        _check_target(repo, branch, sha)
        _check_commit(repo, sha, parent, intent["candidate_tree_sha"])


def _reverify(run: Path, state: dict, locks: ExitStack | None, patch: bytes,
              branch: str, head: str, sha: str, cmd: str, policy: str) -> dict:
    """Record the pinned tree, run without the CLI lock, then reconcile fresh board state."""
    ws = state["workspace"]
    repo = Path(ws["repo"])
    cfg = state.get("verify_config") or {}
    timeout = int(cfg.get("timeout_sec", 300))
    aid = str(uuid4())
    log = run / "candidate_verifications" / aid / "verify.log"
    record = dict(
        attempt_id=aid, target_branch=branch, target_head=head, accepted_sha=sha,
        base_commit=ws["base_commit"], started_at=timestamp(), outcome="running", exit_code=None,
        candidate_tree_sha=None, cmd=config.redact_secrets(cmd), timeout_sec=timeout, policy=policy,
        config_digest=verify_digest(cmd, policy, timeout), log_path=str(log),
    )
    result = dict(outcome="env_error", exit_code=None)
    try:
        log.parent.mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix="relay_candidate_", dir=config.temp_dir()) as temp:
            path = Path(temp)
            git(repo, "worktree", "add", "--detach", temp, head)
            try:
                if patch:
                    git(path, "apply", "--index", data=patch)
                record["candidate_tree_sha"] = git(path, "write-tree").decode().strip()
                state.setdefault("candidate_verifications", []).append(record)
                commit(run, state)
                if locks is not None:
                    locks.close()
                result = verification.execute(path, cmd, timeout, log)
                if result["outcome"] == "pass":
                    _check_tree(path, record["candidate_tree_sha"])
                    if git(path, "rev-parse", "HEAD").decode().strip() != head:
                        raise ConflictError("Verification moved candidate HEAD")
            finally:
                git(repo, "worktree", "remove", "--force", temp)
    except ConflictError as exc:
        result.update(outcome="tree_changed", error=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result.update(outcome="env_error", error=f"Candidate setup or cleanup failed ({type(exc).__name__})")
    finally:
        if locks is not None:
            locks.close()
            locks.enter_context(locked(run))
            fresh = load(run)
            state.clear()
            state.update(fresh)

    attempts = state.setdefault("candidate_verifications", [])
    saved = next((a for a in attempts if a["attempt_id"] == aid), None)
    if saved != record and result["outcome"] == "pass":
        raise ConflictError("Candidate verification record changed; retry land")
    if saved is None:
        attempts.append(record)
        saved = record
    saved.update(result, finished_at=timestamp())
    audit(state, "candidate_verified", attempt_id=aid, outcome=result["outcome"])
    commit(run, state)
    if result["outcome"] != "pass":
        raise ConflictError(f"Candidate verification {result['outcome']} ({aid}); "
                            f"{result.get('error', 'inspect verify.log')}")
    if (state.get("next") != "closed" or state.get("workspace") != ws
            or _resolve_accepted_sha(state)[0] != sha or (state.get("verify_config") or {}) != cfg):
        raise ConflictError("Accepted workspace or verification configuration changed; retry land")
    preflight(run, state)
    _check_target(repo, branch, head)
    return saved


def land(
    run: Path,
    state: dict | None = None,
    *,
    commit_msg: str | None = None,
    sync_cmd: str | None = None,
    do_clean: bool = False,
    dry_run: bool = False,
    retry_sync: bool = False,
    sync_timeout: float = 300,
    mcp: bool = False,
    verify_cmd: str | None = None,
    approve_reverify: bool = False,
    skip_reverify: bool = False,
    skip_reverify_reason: str | None = None,
) -> dict:
    """Omit state for short CLI locks. Existing callers supplying state own its lock."""
    if sum((verify_cmd is not None, approve_reverify, skip_reverify)) > 1:
        raise ValueError("Choose only one candidate verification override")
    if verify_cmd is not None and not verify_cmd.strip():
        raise ValueError("--verify-cmd must not be empty")
    if skip_reverify_reason is not None and not skip_reverify:
        raise ValueError("--skip-reverify-reason requires --skip-reverify")
    if dry_run and retry_sync:
        raise ValueError("--dry-run cannot retry sync")
    if not math.isfinite(sync_timeout) or sync_timeout <= 0:
        raise ValueError("Invalid sync timeout")
    with ExitStack() as target_lock, ExitStack() as stack:
        locks = stack if state is None else None
        if state is None:
            stack.enter_context(locked(run))
            state = load(run)
        ws = state.get("workspace") or {}
        if mcp and (retry_sync or skip_reverify or sync_cmd or ws.get("land_intent")):
            raise PermissionError("Recovery and sync require manual inspection")
        if ws.get("mode") == "git":
            fd = os.open(ws["repo"], os.O_RDONLY | os.O_DIRECTORY)
            target_lock.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise
                raise ConflictError("Another land owns this target worktree") from exc
        return _land(
            run, state, locks, commit_msg=commit_msg, sync_cmd=sync_cmd, do_clean=do_clean,
            dry_run=dry_run, retry_sync=retry_sync, verify_cmd=verify_cmd,
            approve_reverify=approve_reverify, skip_reverify=skip_reverify,
            skip_reverify_reason=skip_reverify_reason, sync_timeout=sync_timeout,
        )


def _land(run: Path, state: dict, locks: ExitStack | None, *, commit_msg: str | None,
          sync_cmd: str | None, do_clean: bool, dry_run: bool, retry_sync: bool,
          verify_cmd: str | None, approve_reverify: bool, skip_reverify: bool,
          skip_reverify_reason: str | None, sync_timeout: float) -> dict:
    ws = state.get("workspace")
    if not ws or ws.get("mode") != "git":
        raise ValueError("Land requires a Git worktree workspace")
    repo = Path(ws["repo"])

    # Path A: Retry failed post-commit sync without re-applying Git patch
    if retry_sync:
        if ws.get("lifecycle") not in ("merged", "cleaned"):
            raise ValueError("--retry-sync requires an already-merged workspace")
        if ws.get("sync_status") != "failed" or not ws.get("landed_commit"):
            raise ConflictError("Retry requires an explicitly failed sync")
        cmd_to_run = sync_cmd or ws.get("sync_cmd")
        if not cmd_to_run:
            raise ValueError("No sync command recorded or provided")
        ok, out = _run_sync(run, state, cmd_to_run, sync_timeout)
        if not ok:
            raise ValueError(f"Sync retry failed: {out}")
        cleaned = False
        if do_clean and ws["lifecycle"] != "cleaned":
            clean(run, state, force=False)
            commit(run, state)
            cleaned = True
        return dict(
            repo=str(repo),
            branch=ws.get("landed_branch"),
            landed_commit=ws.get("landed_commit"),
            synced=True,
            sync_output=out,
            cleaned=cleaned,
            recovered=False,
        )

    if state["next"] != "closed" or ws.get("lifecycle") != "accepted":
        raise ValueError("Land requires an accepted (closed) delivery")
    if sync_cmd and not commit_msg:
        raise ValueError("--sync-cmd requires --commit-msg so only committed changes are synced")

    accepted_sha, accepted_rev = _resolve_accepted_sha(state)
    wt = Path(ws["worktree_path"])
    branch, prev_head = _target(repo)
    patch = git(wt, "diff", "--no-ext-diff", "--no-textconv", "--binary", ws["base_commit"], accepted_sha, "--")
    files = names(git(wt, "diff", "--name-only", "-z", ws["base_commit"], accepted_sha, "--"))
    result = dict(
        repo=str(repo), branch=branch, checkpoint_rev=accepted_rev, accepted_sha=accepted_sha,
        files=files, dry_run=bool(dry_run), committed=False, commit_sha=None,
        synced=False, cleaned=False, recovered=False,
    )

    # A published commit can outlive a crash before the merged board write.
    intent = ws.get("land_intent")
    if intent:
        if intent["accepted_sha"] != accepted_sha or intent["target_branch"] != branch:
            raise ConflictError("Previous land intent for another delivery or branch; inspect before retry")
        parent = intent["target_prev_head"]
        if prev_head == parent and intent.get("candidate_tree_sha"):
            if intent.get("commit_requested") or intent.get("commit_sha"):
                raise ConflictError("Unresolved commit intent; inspect HEAD and index")
            _check_tree(repo, intent["candidate_tree_sha"])
            result.update(recovered=True, candidate_tree_sha=intent["candidate_tree_sha"],
                          candidate_attempt_id=intent.get("candidate_attempt_id"))
            if dry_run:
                return result
        if prev_head != parent:
            _check_target(repo, branch, prev_head)
            if intent.get("candidate_tree_sha"):
                if prev_head != intent.get("commit_sha"):
                    raise ConflictError("Target changed after land intent; inspect before retry")
                _check_commit(repo, prev_head, parent, intent["candidate_tree_sha"])
                result.update(candidate_tree_sha=intent["candidate_tree_sha"],
                              candidate_attempt_id=intent["candidate_attempt_id"])
            else:
                applied = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", parent, prev_head, "--")
                if applied != patch or git(repo, "show", "-s", "--format=%P", prev_head).decode().strip() != parent:
                    raise ConflictError("Target differs from previous land intent; inspect before retry")
            result.update(recovered=True, committed=True, commit_sha=prev_head)
            sync_cmd = sync_cmd or intent.get("sync_cmd")
            if dry_run:
                return result

    if not result["recovered"]:
        preflight(run, state)
        _check_target(repo, branch, prev_head)
        if patch:
            git(repo, "apply", "--check", "--index", data=patch)
        if dry_run:
            return result

        cfg = state.get("verify_config") or {}
        policy = "explicit" if verify_cmd is not None else cfg.get("policy", "off")
        cmd = verify_cmd or (cfg.get("cmd") if policy in ("ask", "auto") else None)
        candidate = None
        if skip_reverify:
            audit(state, "candidate_waived", target_branch=branch, target_head=prev_head,
                  accepted_sha=accepted_sha, skip_reverify=True,
                  reason=config.redact_secrets(skip_reverify_reason or ""))
            result["skip_reverify"] = True
        elif prev_head != ws["base_commit"] and cmd:
            if policy == "ask" and not approve_reverify:
                raise ConflictError("Target moved; authorize candidate tests with --approve-reverify or --verify-cmd")
            candidate = _reverify(run, state, locks, patch, branch, prev_head, accepted_sha, cmd, policy)
            ws = state["workspace"]
            result.update(candidate_tree_sha=candidate["candidate_tree_sha"],
                          candidate_attempt_id=candidate["attempt_id"])

        intent = dict(target_branch=branch, target_prev_head=prev_head, accepted_sha=accepted_sha,
                      started_at=timestamp(), sync_cmd=sync_cmd)
        if candidate:
            tree_sha = candidate["candidate_tree_sha"]
            intent.update(candidate_tree_sha=tree_sha, candidate_attempt_id=candidate["attempt_id"])
            if commit_msg and files:
                intent["commit_sha"] = _candidate_commit(repo, prev_head, tree_sha, commit_msg)
        if candidate:
            _apply_candidate(run, state, repo, intent, patch)
            result.update(committed=bool(intent.get("commit_sha")), commit_sha=intent.get("commit_sha"))
        else:
            with tempfile.TemporaryDirectory(dir=config.temp_dir()) as tmp:
                index = Path(tmp) / "index"
                git(repo, "read-tree", prev_head, index=index)
                if patch:
                    git(repo, "apply", "--cached", index=index, data=patch)
                tree = git(repo, "write-tree", index=index).decode().strip()
            _check_target(repo, branch, prev_head)
            intent.update(candidate_tree_sha=tree, candidate_attempt_id=None, commit_requested=bool(commit_msg and files))
            ws["land_intent"] = intent
            commit(run, state)
            if patch:
                git(repo, "apply", "--index", data=patch)
            _check_tree(repo, tree)
            if _target(repo) != (branch, prev_head):
                raise ConflictError("Target moved during apply; inspect staged changes")
            if commit_msg and files:
                env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
                proc = subprocess.run(
                    ["git", "-C", str(repo), "commit", "-m", commit_msg],
                    env=env, capture_output=True, text=True,
                )
                if proc.returncode:
                    raise ValueError(proc.stderr.strip() or proc.stdout.strip() or "git commit failed")
                result["commit_sha"] = git(repo, "rev-parse", "HEAD").decode().strip()
                intent["commit_sha"] = result["commit_sha"]
                commit(run, state)
                _check_commit(repo, intent["commit_sha"], prev_head, tree)
                _check_target(repo, branch, intent["commit_sha"])
                _check_tree(repo, tree)
                result["committed"] = True
            result.update(candidate_tree_sha=tree, candidate_attempt_id=None)

    if result.get("candidate_tree_sha"):
        ws.update(candidate_tree_sha=result["candidate_tree_sha"],
                  candidate_attempt_id=result["candidate_attempt_id"])
    # Persist merged state IMMEDIATELY after Git commit before running external sync command
    ws.update(
        lifecycle="merged",
        updated=timestamp(),
        landed_branch=branch,
        landed_commit=result["commit_sha"],
        sync_cmd=sync_cmd,
        sync_status="pending" if sync_cmd and result["committed"] else "none",
        sync_error=None, last_sync_error=None,
    )
    ws.pop("land_intent", None)
    audit(state, "land_recovered" if result["recovered"] else "landed",
          accepted_sha=accepted_sha[:8], landed_commit=result["commit_sha"])
    commit(run, state)

    if sync_cmd and result["committed"]:
        ok, out = _run_sync(run, state, sync_cmd, sync_timeout)
        if not ok:
            raise ValueError(
                f"Git commit {result['commit_sha'][:8] if result['commit_sha'] else ''} succeeded and state marked merged, "
                f"but sync failed (rerun with --retry-sync): {out}"
            )
        result["synced"] = True
        result["sync_output"] = out

    if do_clean:
        clean(run, state, force=False)
        commit(run, state)
        result["cleaned"] = True
    return result


# ---------- Helper subagent worktree lifecycle ----------

def create_helper_worktree(run: Path, state: dict, helper_id: str, wt_root: Path) -> tuple[Path, str]:
    ws = state.get("workspace")
    if not ws or ws.get("mode") != "git":
        raise ValueError("Helper worktree mode requires a Git worktree parent run")
    parent_wt = Path(ws["worktree_path"])
    repo = Path(ws["repo"])
    wt_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=run) as temp:
        snap_tree, _ = tree(ws, Path(temp))
    base_sha = git(parent_wt, "commit-tree", snap_tree, "-p", ws["base_commit"], "-m", f"helper base {helper_id[:8]}").decode().strip()
    ref = f"refs/relay/{state['id']}/helper-base-{helper_id[:8]}"
    git(repo, "update-ref", ref, base_sha)
    helper_wt = wt_root.resolve() / f"{state['id']}_h_{helper_id[:8]}"
    git(repo, "worktree", "add", "--detach", str(helper_wt), base_sha)
    return helper_wt, base_sha


def capture_helper_diff(run: Path, state: dict, helper: dict, helper_dir: Path) -> dict:
    if helper.get("workspace_mode") != "worktree" or not helper.get("worktree_path"):
        return dict(head_commit=None, files=[], patch_path=None)
    hwt = Path(helper["worktree_path"])
    if not hwt.exists():
        return dict(head_commit=None, files=[], patch_path=None)
    with tempfile.TemporaryDirectory(dir=helper_dir) as temp:
        snap_tree, excluded = tree_at(hwt, helper["base_commit"], Path(temp))
    head_sha = git(hwt, "commit-tree", snap_tree, "-p", helper["base_commit"], "-m", f"helper {helper['name']}").decode().strip()
    ref = f"refs/relay/{state['id']}/helper-head-{helper['helper_id'][:8]}"
    git(state["workspace"]["repo"], "update-ref", ref, head_sha)
    patch = git(hwt, "diff", "--no-ext-diff", "--no-textconv", "--binary", helper["base_commit"], head_sha, "--")
    files = names(git(hwt, "diff", "--name-only", "-z", helper["base_commit"], head_sha, "--"))
    patch_path = helper_dir / "changes.patch"
    write_bytes(patch_path, patch)
    return dict(head_commit=head_sha, files=files, excluded=excluded, patch_path=str(patch_path))


def land_helper_patch(state: dict, helper: dict) -> dict:
    if state["next"] in ("user", "closed"):
        raise ConflictError(f"Cannot land helper while parent run is {state['next']}")
    if helper.get("workspace_mode") != "worktree":
        raise ValueError("Only worktree helpers can be landed")
    if helper.get("status") != "completed":
        raise ConflictError(f"Helper {helper['name']} is not completed (status={helper.get('status')})")
    if helper.get("landed"):
        return dict(name=helper["name"], already_landed=True, files=helper.get("files", []))
    patch_path = Path(helper.get("patch_path") or "")
    if not patch_path.exists():
        raise ValueError(f"Helper patch not found: {patch_path}")
    patch = patch_path.read_bytes()
    parent_wt = Path(state["workspace"]["worktree_path"])
    if patch:
        try:
            git(parent_wt, "apply", "--check", data=patch)
            git(parent_wt, "apply", data=patch)
        except ValueError:
            git(parent_wt, "apply", "--check", "--3way", data=patch)
            git(parent_wt, "apply", "--3way", data=patch)
            git(parent_wt, "reset", "-q", "HEAD", "--")
    helper["landed"] = True
    helper["landed_at"] = timestamp()
    return dict(name=helper["name"], already_landed=False, files=helper.get("files", []))


def remove_helper_worktree(repo: str, run_id: str, helper: dict) -> None:
    wt = helper.get("worktree_path")
    if wt and Path(wt).exists():
        try:
            git(repo, "worktree", "remove", "--force", wt)
        except ValueError:
            shutil.rmtree(wt, ignore_errors=True)
            try:
                git(repo, "worktree", "prune")
            except ValueError:
                pass
    for kind in ("helper-base", "helper-head"):
        ref = f"refs/relay/{run_id}/{kind}-{helper['helper_id'][:8]}"
        try:
            git(repo, "update-ref", "-d", ref)
        except ValueError:
            pass


def clean(run: Path, state: dict, force: bool = False) -> None:
    ws = state["workspace"]
    if ws["mode"] != "git":
        raise ValueError("Expected Git worktree")
    path = Path(ws["worktree_path"])
    if any(a["status"] == "running" for a in state.get("attempts", [])):
        raise ConflictError("Running attempt")
    if any(h.get("status") == "running" for h in state.get("helpers", {}).values()):
        raise ConflictError("Running helper subagent")
    if path.exists():
        preflight(run, state, force)
    if ws["lifecycle"] not in ("merged", "archived", "cleaned") and not force:
        raise ValueError("Mark merged or archived first")
    for h in state.get("helpers", {}).values():
        remove_helper_worktree(ws["repo"], state["id"], h)
    listed = git(ws["repo"], "worktree", "list", "--porcelain", "-z").split(b"\0")
    if path.exists() or b"worktree " + os.fsencode(path) in listed:
        git(ws["repo"], "worktree", "remove", "--force", str(path))
    prefix = f"refs/relay/{state['id']}/"
    for ref in git(ws["repo"], "for-each-ref", "--format=%(refname)", prefix).splitlines():
        git(ws["repo"], "update-ref", "-d", os.fsdecode(ref))
    ws.update(lifecycle="cleaned", updated=timestamp())
