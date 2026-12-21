import errno
import fcntl
import json
import os
from pathlib import Path
from unittest.mock import patch
import subprocess
import sys

import pytest

from agent_relay import checkpoint, observe, panel, pipeline, roles, store, weights
from test_mcp_server import call, git_repo, new_run


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    monkeypatch.setenv("RELAY_FRESHNESS_STAMP", str(tmp_path / "stamp.json"))


def test_freshness_and_failed_panel(tmp_path):
    stamp = tmp_path / "stamp.json"
    check = weights.check_benchmarks_freshness
    assert not check({"snapshot_date": "2025-02-01"}, today="2025-02-01")["stale"]
    assert check({"as_of": "2025-02-01"}, today="2025-02-02")["age_days"] == 1
    assert not check({"as_of": "2025-02-01"}, today="2025-02-02")["should_remind"]
    assert check({"as_of": "2025-02-01"}, today="2025-02-02", force=True)["should_remind"]
    stamp.write_text("bad")
    assert check({"as_of": "unknown"})["reason"] == "invalid_or_unknown_as_of"
    repo = git_repo(tmp_path / "repo")
    assert check({}, stamp_path=repo / "x/stamp")["offline_fallback"]
    assert not (repo / "x").exists()
    panel.init_panel(tmp_path, brief="one", repo=repo, panel_id="demo", profile=roles.default_profile())
    with pytest.raises(ValueError, match="already exists"):
        panel.init_panel(tmp_path, brief="two", repo=repo, panel_id="demo", profile=roles.default_profile(), focus="overall")
    rec = call(tmp_path, "weights_recommend", models=["x", "y"])
    assert "should_remind" in rec["freshness"]
    cmd = ["./bin/relay", "weights", "check", "--json"]
    assert json.loads(subprocess.check_output(cmd))["first_run_today"]
    assert not json.loads(subprocess.check_output(cmd))["first_run_today"]
    assert json.loads(subprocess.check_output(cmd + ["--force"]))["first_run_today"]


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
    for field in ("retry_sync", "skip_reverify"):
        call(tmp_path, "land", denied=True, run_id=run.name, **{field: True})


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
