"""Exercise actual worktrees and ref changes during candidate verification."""
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from agent_relay import checkpoint, runtime, store, verification


def command(code):
    return shlex.join([sys.executable, "-c", code])


@pytest.fixture
def workspace(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = checkpoint.git
    git(repo, "init", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "-C", repo, "config", key, value], check=True)
    (repo / "defaults.py").write_text("N = 1\n")
    (repo / "reader.py").write_text("value = 0\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")

    def prepare(policy="auto", moved=True, default=1, manual=False):
        run = store.init_run(
            root=tmp_path / "runs", wt_root=tmp_path / "worktrees",
            brief="read N", worker="codex", reviewer="manual",
            participants={"worker": {"provider": "codex"}, "reviewer": {"provider": "manual"}},
            runtime_config=None, repo=repo, worktree=True, min_free_gib=0,
            verify_policy=policy, verify_timeout=10,
            verify_cmd=command("import reader; assert reader.value == 1") if policy != "off" else None,
        )
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "reader.py").write_text("from defaults import N as value\n")
        delivery = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="read default")
        if policy == "ask":
            store.verify_waive(run, "v-1", expected_sha=delivery["event"]["checkpoint_sha"], reason="manual review")
        elif policy == "auto":
            assert runtime.run_verification(run, "v-1")["outcome"] == "pass"
        if manual:
            with store.locked(run):
                state = store.load(run)
                checkpoint.capture(run, state, None, "later manual snapshot", [])
                store.commit(run, state)
        store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="ok")
        if moved:
            (repo / "defaults.py").write_text(f"N = {default}  # target\n")
            git(repo, "commit", "-am", "move target")
        return run

    return repo, prepare


def test_cross_file_regression_keeps_target_and_delivery_untouched(workspace):
    repo, prepare = workspace
    run = prepare(default=2)
    before = store.load(run)
    head = checkpoint.git(repo, "rev-parse", "HEAD")
    worktrees = checkpoint.git(repo, "worktree", "list")
    with pytest.raises(store.ConflictError, match="test_failed"):
        checkpoint.land(run, commit_msg="read")
    after = store.load(run)
    assert before["verifications"] == after["verifications"]
    assert after["workspace"]["lifecycle"] == "accepted"
    attempt = after["candidate_verifications"][0]
    assert attempt["target_head"] == head.decode().strip()
    assert attempt["candidate_tree_sha"] and attempt["exit_code"] == 1
    assert "AssertionError" in Path(attempt["log_path"]).read_text()
    assert checkpoint.git(repo, "worktree", "list") == worktrees
    assert not checkpoint.git(repo, "status", "--porcelain")


@pytest.mark.parametrize("switch", [True, False])
def test_recheck_after_unlocked_verification(workspace, monkeypatch, switch):
    repo, prepare = workspace
    run = prepare()
    execute = verification.execute

    def race(*args):
        with store.locked(run, nonblocking=True):
            assert store.load(run)["candidate_verifications"][0]["candidate_tree_sha"]
        result = execute(*args)
        if switch:
            checkpoint.git(repo, "switch", "-c", "different")
        else:
            checkpoint.git(repo, "commit", "--allow-empty", "-m", "advance")
        return result

    monkeypatch.setattr(verification, "execute", race)
    with pytest.raises(store.ConflictError, match="HEAD changed"):
        checkpoint.land(run, commit_msg="read")
    assert store.load(run)["workspace"]["lifecycle"] == "accepted"
    assert not checkpoint.git(repo, "status", "--porcelain")
    assert (repo / "reader.py").read_text() == "value = 0\n"


def test_candidate_commit_and_sync_retry(workspace):
    repo, prepare = workspace
    run = prepare()
    parent = checkpoint.git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="retry-sync"):
        checkpoint.land(run, commit_msg="read", sync_cmd=command("raise SystemExit(1)"))
    state = store.load(run)
    attempt = state["candidate_verifications"][0]
    assert attempt["outcome"] == "pass"
    assert checkpoint.git(repo, "rev-parse", "HEAD^") == parent
    assert checkpoint.git(repo, "rev-parse", "HEAD^{tree}").decode().strip() == attempt["candidate_tree_sha"]
    assert state["workspace"]["candidate_tree_sha"] == attempt["candidate_tree_sha"]
    assert not checkpoint.git(repo, "status", "--porcelain")
    assert checkpoint.land(run, retry_sync=True, sync_cmd=command("pass"))["synced"]
    assert len(store.load(run)["candidate_verifications"]) == 1


def test_ask_waiver_does_not_authorize_candidate(workspace):
    repo, prepare = workspace
    run = prepare("ask")
    assert checkpoint.land(run, dry_run=True)["dry_run"]
    with pytest.raises(store.ConflictError, match="approve-reverify"):
        checkpoint.land(run)
    assert "candidate_verifications" not in store.load(run)
    result = checkpoint.land(run, approve_reverify=True)
    assert checkpoint.git(repo, "write-tree").decode().strip() == result["candidate_tree_sha"]
    assert store.load(run)["verifications"][0]["status"] == "waived"


@pytest.mark.parametrize("policy,moved,skip", [("auto", False, False), ("off", True, False), ("auto", True, True)])
def test_fast_paths(workspace, monkeypatch, policy, moved, skip):
    _, prepare = workspace
    run = prepare(policy, moved)
    monkeypatch.setattr(checkpoint, "_reverify", lambda *a: pytest.fail("unexpected verification"))
    with store.locked(run):
        checkpoint.land(run, store.load(run), skip_reverify=skip, commit_msg="read")
    if skip:
        assert any(e["kind"] == "candidate_waived" for e in store.load(run)["runtime_log"])


def test_explicit_command_environment_and_drift(workspace, monkeypatch):
    repo, prepare = workspace
    run = prepare("off")
    for key in ("TOKEN", "GITHUB_TOKEN", "MODEL_API_KEY", "GIT_OVERRIDE"):
        monkeypatch.setenv(key, "unavailable")
    with pytest.raises(store.ConflictError, match="tree_changed"):
        checkpoint.land(run, verify_cmd=command(
            "import os; assert not {'TOKEN','GITHUB_TOKEN','MODEL_API_KEY','GIT_OVERRIDE'} & os.environ.keys(); "
            "open('reader.py','w').write('other')"
        ))
    assert not checkpoint.git(repo, "status", "--porcelain")
    assert store.load(run)["candidate_verifications"][0]["exit_code"] == 0
    with pytest.raises(store.ConflictError, match="env_error"):
        checkpoint.land(run, verify_cmd="missing_candidate_test_executable")
    assert len(store.load(run)["candidate_verifications"]) == 2


def test_candidate_timeout(workspace):
    repo, prepare = workspace
    run = prepare("off")
    with store.locked(run):
        state = store.load(run)
        state["verify_config"]["timeout_sec"] = 1
        store.commit(run, state)
    with pytest.raises(store.ConflictError, match="timeout"):
        checkpoint.land(run, verify_cmd=command("import time; time.sleep(30)"))
    assert not checkpoint.git(repo, "status", "--porcelain")
    assert store.load(run)["candidate_verifications"][0]["exit_code"] == -1


def test_recovery_checks_commit_before_marking_merged(workspace, monkeypatch):
    repo, prepare = workspace
    run = prepare()
    commit = checkpoint.commit

    def crash(run, state):
        if state["workspace"]["lifecycle"] == "merged":
            raise RuntimeError("interrupted")
        commit(run, state)

    with monkeypatch.context() as m:
        m.setattr(checkpoint, "commit", crash)
        with pytest.raises(RuntimeError, match="interrupted"):
            checkpoint.land(run, commit_msg="read")
    sha = checkpoint.git(repo, "rev-parse", "HEAD").decode().strip()
    assert store.load(run)["workspace"]["land_intent"]["commit_sha"] == sha
    assert checkpoint.land(run, dry_run=True)["recovered"]
    assert store.load(run)["workspace"]["lifecycle"] == "accepted"
    recovered = checkpoint.land(run)
    assert recovered["recovered"] and recovered["commit_sha"] == sha
    assert len(store.load(run)["candidate_verifications"]) == 1


def test_atomic_update_rejects_late_race_before_applying(workspace, monkeypatch):
    repo, prepare = workspace
    run = prepare()
    apply = checkpoint._apply_candidate

    def late_race(*args):
        checkpoint.git(repo, "commit", "--allow-empty", "-m", "last moment advance")
        apply(*args)

    with monkeypatch.context() as m:
        m.setattr(checkpoint, "_apply_candidate", late_race)
        with pytest.raises(store.ConflictError, match="expected target HEAD"):
            checkpoint.land(run, commit_msg="read")
    assert not checkpoint.git(repo, "status", "--porcelain")
    assert "land_intent" not in store.load(run)["workspace"]
    assert checkpoint.land(run, commit_msg="retry")["committed"]
    first, second = store.load(run)["candidate_verifications"]
    assert first["target_head"] != second["target_head"]


def test_workspace_changed_while_unlocked(workspace, monkeypatch):
    repo, prepare = workspace
    run = prepare()
    execute = verification.execute

    def change_board(*args):
        with store.locked(run, nonblocking=True):
            state = store.load(run)
            state["workspace"]["lifecycle"] = "archived"
            store.commit(run, state)
        return execute(*args)

    monkeypatch.setattr(verification, "execute", change_board)
    with pytest.raises(store.ConflictError, match="workspace"):
        checkpoint.land(run, commit_msg="read")
    assert store.load(run)["workspace"]["lifecycle"] == "archived"
    assert not checkpoint.git(repo, "status", "--porcelain")


def test_manual_checkpoint_cannot_replace_missing_legacy_delivery(workspace):
    repo, prepare = workspace
    run = prepare("off", manual=True)
    with store.locked(run):
        state = store.load(run)
        state["workspace"].pop("accepted_sha")
        state["events"][-1].pop("accepted_sha", None)
        store.latest_delivery_event(state).pop("checkpoint_sha")
        store.commit(run, state)
    with pytest.raises(ValueError, match="No accepted checkpoint SHA"):
        checkpoint.land(run, commit_msg="read")
    assert not checkpoint.git(repo, "status", "--porcelain")
