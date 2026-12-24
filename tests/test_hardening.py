import errno
import fcntl
import os
from pathlib import Path
from unittest.mock import patch
import shlex
import subprocess
import sys

import pytest

from agent_relay import checkpoint, observe, panel, pipeline, roles, runtime, store, verification


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))


def new_run(home, brief="实现功能", **kwargs):
    return store.init_run(
        root=home / "runs", wt_root=home / "worktrees", brief=brief,
        worker="generic", reviewer="manual", participants={}, runtime_config=None, **kwargs,
    )


def git_repo(repo):
    repo.mkdir(parents=True)
    git = checkpoint.git
    git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "-C", repo, "config", key, value], check=True)
    (repo / "target").write_text("1")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo


def test_duplicate_panel(tmp_path):
    repo = git_repo(tmp_path / "repo")
    panel.init_panel(tmp_path, brief="one", repo=repo, panel_id="demo", profile=roles.default_profile())
    with pytest.raises(ValueError, match="already exists"):
        panel.init_panel(tmp_path, brief="two", repo=repo, panel_id="demo", profile=roles.default_profile())


def test_header_boundaries_and_resume_noise(tmp_path):
    path = tmp_path / "stderr"
    path.write_text("Authorization: Basic " + "X"*20000 + "\nCoOKie: hidden\nSet-Cookie: hidden\nreal failure")
    tail = observe._stderr_tail(path)
    assert "XXX" not in str(tail) and "hidden" not in str(tail)
    run = new_run(tmp_path)
    info = observe.run_status(run)
    info["stderr_tail"] = tail + ["- To disable approval prompts use approval_policy"]
    text = observe.format_status(info)
    assert "real failure" in text and "approval_policy" not in text


def test_fast_land_lock_timeout_and_sync_gate(tmp_path):
    repo = git_repo(tmp_path / "repo")
    run = new_run(tmp_path, repo=repo, worktree=True, min_free_gib=0)
    (Path(store.load(run)["workspace"]["worktree_path"]) / "extra").write_text("new")
    store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="done")
    store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="ok")
    fd = os.open(repo, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(store.ConflictError, match="Another land"):
            checkpoint.land(run)
    finally:
        os.close(fd)
    with store.locked(run):
        state = store.load(run)
        with patch.object(fcntl, "flock", side_effect=PermissionError(errno.EACCES, "busy")):
            with pytest.raises(store.ConflictError, match="Another land"):
                checkpoint.land(run, state)
        with patch.object(fcntl, "flock", side_effect=PermissionError(errno.EPERM, "denied")):
            with pytest.raises(PermissionError):
                checkpoint.land(run, state)
    with pytest.raises(ValueError, match="timeout"):
        checkpoint.land(run, commit_msg="change", sync_cmd=f"{sys.executable} -c 'import time;time.sleep(5)'", sync_timeout=.1)
    state = store.load(run)
    ws = state["workspace"]
    assert ws["sync_status"] == "failed" and "timeout" in ws["last_sync_error"]
    assert ws["candidate_tree_sha"] == checkpoint.git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    for status in ("ok", "none", "pending", "running", None):
        ws["sync_status"] = status
        with pytest.raises(store.ConflictError):
            checkpoint.land(run, state, retry_sync=True)


def test_panel_invalidation_launch_and_review(tmp_path):
    pid = panel.init_panel(tmp_path, brief="test", repo=tmp_path, profile=roles.default_profile())["panel_id"]
    payload = dict(approach_id="A", stance_summary="ok", recommended_plan=["change"], files_to_change=["x"],
                   invariants=[], risks=[], confidence=.9, proposed_verify_cmd="", evidence=[])
    for role in ("analysis.lead", "analysis.host"):
        panel.submit_r1(tmp_path, pid, role_id=role, payload=payload)
    panel.arbitrate(tmp_path, pid)
    panel.submit_r1(tmp_path, pid, role_id="analysis.host", payload=dict(payload, stance_summary="changed"))
    assert panel.load_panel(tmp_path, pid)["arbitration"] is None
    with pytest.raises(ValueError):
        panel.lock_spec(tmp_path, pid)
    panel.arbitrate(tmp_path, pid)
    spec = Path(panel.lock_spec(tmp_path, pid)["spec_md"])
    text = spec.read_text()
    spec.write_text(text + "injected")
    with pytest.raises(ValueError, match="spec.md"):
        panel.verify_locked_spec(tmp_path, pid)
    spec.write_text(text)

    class Backend:
        def init_run(self, **kwargs):
            assert panel.load_panel(tmp_path, pid)["execution"]["operation_id"]
            with pytest.raises(ValueError, match="launching"):
                pipeline.execute_panel(tmp_path, pid, backend=self)
            return tmp_path

        def run_until_gate(self, *args, **kwargs):
            assert panel.load_panel(tmp_path, pid)["execution"]["run_path"] == str(tmp_path)
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        pipeline.execute_panel(tmp_path, pid, backend=Backend())
    detail = dict(locked_sha="a"*40, revision=3, diff={"changes_patch": {"text": "x"*40001}},
                  verifications=[dict(status="running", delivery_seq=2, checkpoint_sha="a"*40)])
    assert not pipeline._verification_busy(detail)
    prompt = pipeline._build_review_prompt(panel_id=pid, round_num=1, detail=detail, spec_md=text)
    assert "truncated" in prompt and "next_cursor" in prompt and "checkpoint_sha=" + "a"*40 in prompt


def test_interrupted_verifier_requires_fresh_approval(tmp_path):
    repo = git_repo(tmp_path / "repo")
    run = new_run(tmp_path, repo=repo, worktree=True, min_free_gib=0, verify_policy="ask",
                  verify_cmd="true", verify_timeout=5)
    sha = store.post_event(run, actor="worker", kind="READY_FOR_REVIEW", at=1, body="done")["event"]["checkpoint_sha"]
    store.verify_approve(run, "v-1", expected_sha=sha)
    with patch.object(verification, "execute", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        runtime.run_verification(run, "v-1", request_id="interrupted")
    state = store.load(run)
    state["verifications"][0]["attempts"][0]["owner_start"] = "stale"
    store.commit(run, state)
    assert runtime.run_verification(run, "v-1", request_id="interrupted")["status"] == "unknown"
    assert not runtime.run_verification(run, "v-1", report_execution=True)["executed"]
    store.verify_approve(run, "v-1", expected_sha=sha)
    result = runtime.run_verification(run, "v-1", request_id="retry")
    assert result["status"] == "pass" and "pid_start" in result["attempts"][-1]
    assert runtime.run_verification(run, "v-1", request_id="retry") == result


def test_pre_authorized_verification_failure(tmp_path):
    repo = git_repo(tmp_path / "repo")
    run = new_run(tmp_path, repo=repo, worktree=True, min_free_gib=0, verify_policy="auto",
                  verify_cmd=shlex.join([sys.executable, "-c", "raise SystemExit(2)"]), verify_timeout=10)
    store.post_event(run, actor="worker", kind="READY_FOR_REVIEW", at=1, body="try")
    result = runtime.run_verification(run, "v-1", report_execution=True)
    assert result["executed"] and result["status"] == "test_failed" and result["exit_code"] == 2
    assert store.load(run)["next"] == "worker"
    with pytest.raises(store.ConflictError):
        store.post_event(run, actor="reviewer", kind="ACCEPT", at=2, body="ok")


def test_sidecar_json_contracts(tmp_path):
    import json

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH="src", RELAY_ROOT=str(tmp_path / "runs"))

    def relay(*args):
        output = subprocess.run(["./bin/relay", *args], input="test", text=True, capture_output=True,
                                cwd=root, env=env, timeout=30)
        assert output.returncode == 0, output.stderr
        return json.loads(output.stdout)

    run = new_run(tmp_path)
    listing = relay("ls", "--json")
    assert listing["runs"][0]["id"] == run.name and listing["overlaps"] == []
    detail = relay("status", run, "--detail", "--tail", "40")
    assert detail["revision"] == 1 and detail["full_events"][0]["kind"] == "BRIEF"
    assert {"board_events", "workspace", "stream", "helpers", "verifications", "diff", "locked_sha"} <= detail.keys()
    sid = relay("steer", run)["steering"]["id"]
    assert relay("steer", run, "--clear", "all")["cleared"] == [sid]
    paused = relay("cancel", run, "--action", "PAUSE", "--logical-only")
    assert paused["next"] == "user" and not paused["hard_kill"] and paused["revision"] == 2
    reply = relay("post", run, "--as", "user", "--at", "2", "STOP")
    assert reply["next"] == "closed" and reply["event"]["actor"] == "user"
    for mode in ("approve", "waive"):
        repo = git_repo(tmp_path / mode)
        run = new_run(tmp_path, repo=repo, worktree=True, min_free_gib=0, verify_policy="ask", verify_cmd="true")
        (Path(store.load(run)["workspace"]["worktree_path"]) / "target").write_text("2")
        sha = store.post_event(run, actor="worker", kind="READY_FOR_REVIEW", at=1, body="ready")["event"]["checkpoint_sha"]
        extra = ["--reason", "manual check"] if mode == "waive" else []
        result = relay("verify", mode, run, "v-1", "--sha", sha, *extra)
        assert result["verification"]["checkpoint_sha"] == sha
        if mode == "approve":
            assert result["run_result"]["outcome"] == "pass"
        else:
            assert result["verification"]["waived_reason"] == "manual check"


def test_cached_partial_stream_and_single_state_read(tmp_path):
    events = tmp_path / "events.jsonl"
    events.write_text('{"type":"turn.started"}\n{"type":"turn.com')
    assert observe.parse_events(events)["turns"] == 0
    assert observe.parse_events(events)["bytes_read"] == 0
    with events.open("a") as stream:
        stream.write('pleted","usage":{"output_tokens":3}}\n')
    parsed = observe.parse_events(events)
    assert parsed["total_events"] == 2 and parsed["usage"]["output_tokens"] == 3
    run = new_run(tmp_path)
    with patch.object(store, "load", wraps=store.load) as load:
        detail = observe.run_detail(run)
    load.assert_called_once_with(run)
    assert detail["revision"] == detail["full_events"][-1]["seq"]


def test_recycled_pid_between_signals():
    import signal

    record = dict(attempt_id="one", pid=123, pgid=123, pid_start="original")
    with patch.object(runtime, "pid_identity", side_effect=["original", "replacement"]), patch("os.killpg") as kill:
        result = runtime.terminate_process(record, grace=0)
    kill.assert_called_once_with(123, signal.SIGTERM)
    assert result["status"] == "unknown" and not result["terminated"]


def test_registered_file_snapshot_rejects_symlink(tmp_path):
    repo = tmp_path / "files"
    repo.mkdir()
    (repo / "sample").write_text("before\n")
    run = new_run(tmp_path, repo=repo, scope_files=["sample"])
    (repo / "sample").write_text("after\n")
    with store.edit(run) as state:
        dest, _ = checkpoint.capture(run, state, None, "review", [])
    assert "+after" in (dest / "review/changes.patch").read_text()
    (repo / "sample").rename(repo / "other")
    (repo / "sample").symlink_to(repo / "other")
    with pytest.raises(PermissionError):
        checkpoint.capture(run, state, None, "unsafe", [])
