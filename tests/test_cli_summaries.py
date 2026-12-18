import json

import pytest

from agent_relay import cli, panel, pipeline


def test_compact_panel_and_full_json(tmp_path, capsys):
    def run(*args):
        assert cli.main(["panel", *args, "--state-root", str(tmp_path)]) == 0
        text = capsys.readouterr().out
        if "--json" in args:
            return json.loads(text)
        assert len(text.encode()) <= 2048 and "Next:" in text
        return text

    options = ["--repo", str(tmp_path), "--brief", "demo", "--override", "analysis.lead=host:host-lead::0.65"]
    init = run("init", "--panel-id", "demo", *options)
    assert "Lead: analysis.lead" in init and "panel_dir:" in init and "panel submit-r1" in init
    assert "profile" in run("init", "--json", *options)
    assert "Missing R1" in run("run-r1", "demo")
    assert run("run-r1", "demo", "--json")["executed"] == []
    data = dict(approach_id="A", stance_summary="Plan " + "详" * 600 + "end-marker",
                recommended_plan=["details" * 2000], files_to_change=["a"], invariants=[], risks=["risk 1"],
                evidence=[], proposed_verify_cmd="true", confidence=.9)
    path = tmp_path / "proposal.json"
    path.write_text(json.dumps(data))
    for role in ("analysis.host", "analysis.lead"):
        out = run("submit-r1", "demo", "--role", role, "--file", str(path))
        assert "Plan" in out and "end-marker" not in out
    assert "panel arbitrate" in out
    arb = run("arbitrate", "demo")
    assert "consensus" in arb and "risk 1" in arb and "panel lock-spec" in arb
    assert arb.count("Plan") == 2 and "r1/*.json" in arb and "details" not in arb
    locked = run("lock-spec", "demo")
    assert "spec.md" in locked and "pipeline execute" in locked and "Plan" in locked


@pytest.mark.parametrize("op", ["execute", "review"])
def test_pipeline_views(tmp_path, monkeypatch, capsys, op):
    sha = "a" * 40
    result = dict(panel_id="demo", status="in_review", run_path=str(tmp_path), next="reviewer",
                  verdict="REVISE", checkpoint_sha=sha, revision=4, guard_note="coverage gap",
                  verifications=[dict(checkpoint_sha=sha, delivery_seq=4, status="pass"),
                                 dict(checkpoint_sha=sha, delivery_seq=2, status="stale")],
                  rounds=[dict(summary="大" * 9000)])
    monkeypatch.setattr(pipeline, op + "_panel", lambda *a, **kw: result)
    args = ["pipeline", op, "demo", "--state-root", str(tmp_path)]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert len(out.encode()) <= 2048 and sha in out and "REVISE" in out
    assert "Verification: pass" in out and "coverage gap" in out and "pipeline review" in out
    assert cli.main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == result


@pytest.mark.parametrize("op,extra", [("challenge-r2", []), ("resolve-escalation", ["--choice", "lead"])])
def test_arbitration_receipts(tmp_path, monkeypatch, capsys, op, extra):
    state = panel.init_panel(tmp_path, brief="sample", repo=tmp_path)
    pid = state["panel_id"]
    state.update(status="ready_to_lock", arbitration=dict(decision="chosen", adopted_approach="A"))
    panel.save_panel(tmp_path, pid, state)
    receipt = dict(panel_id=pid, status="ready_to_lock", decision="chosen", r2_summary={"rationale": "resolved"})
    monkeypatch.setattr(panel, op.replace("-", "_"), lambda *a, **kw: receipt)
    args = ["panel", op, pid, "--state-root", str(tmp_path), *extra]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "chosen" in out and "resolved" in out and "lock-spec" in out
    assert cli.main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == receipt


def test_show_filters_without_clipping_json(tmp_path, capsys):
    from agent_relay import store
    run = store.init_run(root=tmp_path / "runs", wt_root=tmp_path / "trees", brief="initial",
                         worker="generic", reviewer="manual", participants={}, runtime_config=None)
    body = "中" * 1201 + "END"
    store.post_event(run, actor="worker", at=1, kind="NEED_DECISION", body=body)
    store.steer_add(run, "consider this")
    state = store.load(run)
    state["attempts"] = [dict(attempt_id="active123", status="claimed")]
    store.commit(run, state)

    def show(*args):
        assert cli.main(["show", str(run), "--after", "1", *args]) == 0
        return capsys.readouterr().out

    out = show()
    assert "Active Attempt: active123" in out and "Unresolved Steering: st-1" in out
    assert "Next: reviewer" in out and "Revision: 2" in out
    assert "initial" not in out and "#2 worker NEED_DECISION" in out
    assert "中" * 1200 + "...(truncated; full in " in out and "END" not in out
    assert "中中..." in show("--max-body-chars", "2")
    assert body in show("--full")
    assert json.loads(show("--json", "--max-body-chars", "2")) == store.snapshot(state, 1)
    with pytest.raises(SystemExit):
        show("--max-body-chars", "-1")
