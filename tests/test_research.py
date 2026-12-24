import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_relay import cli, panel, roles


def test_research_gate_and_independent_rounds(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    prof = roles.default_profile()
    for n in (0, 6):
        with pytest.raises(ValueError):
            roles.ArbitrationPolicy(min_debate_rounds=n)
    assert roles.ArbitrationPolicy().min_debate_rounds == 1
    state = panel.init_panel(tmp_path, repo=tmp_path, brief="research", mode="research", profile=prof)
    pid = state["panel_id"]
    assert state["profile"]["arbitration"]["min_debate_rounds"] == 3
    r1 = dict(approach_id="primary_plan", stance_summary="same", recommended_plan=["initial"],
              files_to_change=[], invariants=[], risks=[], evidence=[], proposed_verify_cmd="", confidence=.8)
    for role in prof.analysts:
        panel.submit_r1(tmp_path, pid, role_id=role.role_id, payload=r1)
    assert panel.arbitrate(tmp_path, pid)["current_round"] == 2
    with pytest.raises(ValueError):
        panel.lock_spec(tmp_path, pid)
    with pytest.raises(ValueError):
        panel.submit_round(tmp_path, pid, role_id=prof.analysts[0].role_id, round_number=3, payload={})
    prompts = []
    def peer(role, **kw):
        prompts.append(kw["prompt"])
        return SimpleNamespace(final_text=json.dumps(dict(stance_summary="critique", challenges=["bias"])), is_error=False)
    monkeypatch.setattr(panel.providers, "run_role", peer)
    for role in prof.analysts:
        if role.provider in ("host", "manual"):
            panel.submit_round(tmp_path, pid, role_id=role.role_id, round_number=2,
                               payload=dict(stance_summary="hidden-stance", challenges=["bias"]))
    panel.run_round(tmp_path, pid)
    assert prompts and all("hidden-stance" not in p for p in prompts)
    assert panel.arbitrate(tmp_path, pid)["current_round"] == 3
    for role in prof.analysts:
        panel.submit_round(tmp_path, pid, role_id=role.role_id, round_number=3,
                           payload=dict(stance_summary="refined", responses=["use controls"],
                                        unresolved=["sample size"], recommended_plan=["improved"]))
    arb = panel.arbitrate(tmp_path, pid)
    assert arb["status"] == "ready_to_lock" and arb["adopted_plan"] == ["improved"]
    assert "sample size" in Path(panel.lock_spec(tmp_path, pid)["spec_md"]).read_text()


def test_limits_and_manual_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    common = ["--state-root", str(tmp_path), "--json"]
    assert cli.main(["panel", "init", "--repo", str(tmp_path), "--brief", "test", "--mode", "research",
                     "--min-debate-rounds", "2", *common]) == 0
    st = json.loads(capsys.readouterr().out)
    pid = st["panel_id"]
    assert st["profile"]["arbitration"]["min_debate_rounds"] == 2
    ids = [a["role_id"] for a in st["profile"]["analysts"]]
    payload = dict(approach_id="primary_plan", stance_summary="proposal", recommended_plan=["test"],
                   files_to_change=[], invariants=[], risks=[], evidence=[], proposed_verify_cmd="", confidence=.8)
    for rid in ids:
        panel.submit_r1(tmp_path, pid, role_id=rid, payload=payload)
    panel.arbitrate(tmp_path, pid)
    path = tmp_path / "input.json"
    path.write_text(json.dumps(dict(stance_summary="question", challenges=["bias"])))
    for rid in ids:
        assert cli.main(["panel", "submit-round", pid, "--role", rid, "--round", "2", "--file", str(path), *common]) == 0
    assert panel.arbitrate(tmp_path, pid)["unresolved"]
    panel.submit_r1(tmp_path, pid, role_id=ids[0], payload=payload)
    assert panel.load_panel(tmp_path, pid)["rounds"] == {}
    assert panel.arbitrate(tmp_path, pid)["current_round"] == 2
