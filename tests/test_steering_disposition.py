"""Steering delivery, evidence and authorization at the current review gate."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from agent_relay import checkpoint, observe, runtime, store


def new_run(tmp_path, **kwargs):
    return store.init_run(root=tmp_path / "runs", wt_root=tmp_path / "trees",
                          worker="generic", reviewer="manual", participants={}, runtime_config=None,
                          brief="Implement the feature", **kwargs)


def inject(run, *bodies):
    for body in bodies:
        store.steer_add(run, body)
    with store.locked(run):
        state = store.load(run)
        store.inject_steering(state, store.pending_steering(state), "manual", state["events"][-1]["seq"])
        store.commit(run, state)


def post(run, actor, at, kind, *entries, **kwargs):
    return store.post_event(run, actor=actor, at=at, kind=kind, body="Summary",
                            steer_dispositions=list(entries) or None, **kwargs)


ADOPT = dict(id="st-1", disposition="adopted", evidence="Added a regression test")
WAIVE = dict(id="st-1", disposition="waived", reason="Requirement withdrawn")
CONFIRM = dict(id="st-1", disposition="confirmed", reason="Reviewed tradeoff")


@pytest.mark.parametrize("kind,actor", [("NEED_DECISION", "reviewer"), ("BLOCKED", "user")])
def test_intermediate_request_and_missing_disposition(tmp_path, kind, actor):
    run = new_run(tmp_path)
    inject(run, "Document limits")
    post(run, "worker", 1, kind)
    assert store.load(run)["steering"][0]["status"] == "injected"
    with pytest.raises(ValueError):
        post(run, actor, 2, "ACCEPT")
    post(run, actor, 2, "ANSWER")
    state = store.load(run)
    prompt = runtime._build_worker_prompt(run, state, 3, store.unresolved_steering(state), stateless=False)
    assert "Document limits" in prompt and "--steer-disposition" in prompt
    post(run, "worker", 3, "READY_FOR_REVIEW")
    assert store.load(run)["steering"][0]["status"] == "addressed"
    detail = observe.run_status(run)
    assert detail["pending_steering_count"] == 0
    assert detail["unresolved_steering_ids"] == ["st-1"]
    assert "1 unresolved" in (run / "board.md").read_text()
    with pytest.raises(store.ConflictError, match="st-1"):
        post(run, "reviewer", 4, "ACCEPT")
    post(run, "reviewer", 4, "ACCEPT", WAIVE)
    assert store.load(run)["steering"][0]["disposed_by"] == "reviewer"


@pytest.mark.parametrize("actor", ["reviewer", "user"])
def test_queued_requires_delivery_or_audited_clear(tmp_path, actor):
    run = new_run(tmp_path)
    store.steer_add(run, "Keep API")
    post(run, "worker", 1, "READY_FOR_REVIEW", red=actor == "user")
    for entries in [[], [WAIVE]]:
        with pytest.raises(store.ConflictError):
            post(run, actor, 2, "ACCEPT", *entries)
    store.steer_clear(run, "all")
    assert store.load(run)["steering"][0]["cancelled_by"] == "user"
    post(run, actor, 2, "ACCEPT")


@pytest.mark.parametrize("decision,actor", [("rejected", "reviewer"), ("deferred", "user")])
def test_confirmation_is_explicit_atomic_and_idempotent(tmp_path, decision, actor):
    run = new_run(tmp_path)
    inject(run, "Add API", "Update docs")
    entry = dict(id="st-1", disposition=decision, reason="Breaks compatibility")
    post(run, "worker", 1, "READY_FOR_REVIEW", entry, red=actor == "user")
    for entries in [[], [CONFIRM], [CONFIRM, CONFIRM], [dict(CONFIRM, reason=" ")]]:
        with pytest.raises(ValueError):
            post(run, actor, 2, "ACCEPT", *entries)
        assert "confirmation" not in store.load(run)["steering"][0]
    args = (run, actor, 2, "ACCEPT", CONFIRM, dict(WAIVE, id="st-2"))
    result = post(*args, request_id="accept")
    assert post(*args, request_id="accept") == result
    note = store.load(run)["steering"][0]
    assert note["disposition"] == decision
    assert note["confirmation"]["disposed_by"] == actor
    assert note["confirmation"]["delivery_seq"] == 2
    with pytest.raises(store.ConflictError):
        post(*args)


def test_non_git_adoption_and_stale_delivery(tmp_path):
    run = new_run(tmp_path)
    inject(run, "Test")
    post(run, "worker", 1, "READY_FOR_REVIEW", ADOPT)
    assert not store.unresolved_steering(store.load(run))
    post(run, "reviewer", 2, "REVISE")
    assert store.unresolved_steering(store.load(run))
    post(run, "worker", 3, "READY_FOR_REVIEW")
    with pytest.raises(store.ConflictError):
        post(run, "reviewer", 4, "ACCEPT")
    post(run, "reviewer", 4, "REVISE")
    post(run, "worker", 5, "READY_FOR_REVIEW", ADOPT)
    post(run, "reviewer", 6, "ACCEPT")
    state = store.load(run)
    assert state["steering"][0]["delivery_seq"] == 6
    assert state["events"][1]["steer_dispositions"][0]["delivery_seq"] == 2


def test_legacy_ids_status_and_no_implicit_resolution(tmp_path):
    run = new_run(tmp_path)
    post(run, "worker", 1, "READY_FOR_REVIEW")
    with store.locked(run):
        state = store.load(run)
        state["steering"] = [dict(id="st-8", status="addressed", body="Legacy"),
                             dict(status="pending", body="Queued"), dict(body="Old"),
                             dict(status="delivered", body="Received")]
        (run / "state.json").write_text(json.dumps(state))
    assert store.steer_add(run, "New")["steering"]["id"] == "st-12"
    state = store.load(run)
    assert [s["status"] for s in state["steering"]] == ["addressed", "queued", "queued", "injected", "queued"]
    store.steer_clear(run, "all")
    with pytest.raises(store.ConflictError):
        post(run, "reviewer", 2, "ACCEPT")
    post(run, "reviewer", 2, "ACCEPT", dict(WAIVE, id="st-8"), dict(WAIVE, id="st-11"))


def test_git_validation_before_checkpoint_and_cli_binding(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    checkpoint.git(repo, "init", "-q", "-b", "main")
    checkpoint.git(repo, "commit", "--allow-empty", "-qm", "base")
    run = new_run(tmp_path, repo=repo, worktree=True, min_free_gib=0)
    inject(run, "Add test", "Update docs")
    wt = store.load(run)["workspace"]["worktree_path"]
    (Path(wt) / "test.py").write_text("assert True\n")
    (Path(wt) / ".env").write_text("excluded")
    head = checkpoint.git(wt, "rev-parse", "HEAD")
    for entries in [[WAIVE], [CONFIRM], [ADOPT, ADOPT], [dict(ADOPT, checkpoint_sha="fake")],
                    [dict(ADOPT, id="st-9")], [dict(ADOPT, evidence=None)], [dict(ADOPT, evidence="  ")]]:
        with pytest.raises(ValueError):
            post(run, "worker", 1, "READY_FOR_REVIEW", *entries)
        assert checkpoint.git(wt, "rev-parse", "HEAD") == head
    proc = subprocess.run(
        [sys.executable, "-m", "agent_relay.cli", "post", str(run), "--as", "worker", "--at", "1",
         "READY_FOR_REVIEW", "--steer-disposition", json.dumps(ADOPT),
         "--steer-disposition", json.dumps(dict(ADOPT, id="st-2", evidence="test.py"))],
        input="Ready", text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    sha = json.loads(proc.stdout)["event"]["checkpoint_sha"]
    assert checkpoint.git(wt, "ls-tree", "--name-only", sha).splitlines() == [b"test.py"]
    state = store.load(run)
    assert all(item["checkpoint_sha"] == sha for item in state["steering"])
    with pytest.raises(store.ConflictError):
        post(run, "reviewer", 2, "ACCEPT", expected_sha="stale")
    post(run, "reviewer", 2, "ACCEPT", expected_sha=sha)
