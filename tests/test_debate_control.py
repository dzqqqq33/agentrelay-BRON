"""Regression coverage for moderated research panels."""
import json
from types import SimpleNamespace

import pytest

from agent_relay import debate_control as controls, panel, roles, server, store


HOST = "analysis.host"
PEER = "analysis.lead"
R2 = dict(stance_summary="critique", challenges=["why?"])
R3 = dict(stance_summary="changed", responses=["because"], dispositions=["partial"])


@pytest.fixture
def root(tmp_path):
    root = tmp_path.resolve()
    profile = roles.default_profile()
    panel.init_panel(root, panel_id="study", brief="test", repo=root, mode="research", profile=profile)
    for role in profile.analysts:
        panel.submit_r1(root, "study", role_id=role.role_id, payload=dict(
            approach_id=role.role_id, stance_summary="start", recommended_plan=["first"],
            files_to_change=[], invariants=[], risks=[], proposed_verify_cmd="", confidence=.8, evidence=[]))
    panel.arbitrate(root, "study")
    return root


def change(root, action, **kwargs):
    rev = controls.revision(panel.load_panel(root, "study"))
    return controls.control(root, dict(id="study", action=action, revision=rev, **kwargs))


def submit(root, role, n, **payload):
    return panel.submit_round(root, "study", round_number=n, role_id=role, payload=payload)


def test_revised_camp_and_answer_mapping(root):
    submit(root, HOST, 2, **R2)
    change(root, "ask", text="additional evidence?")
    submit(root, PEER, 2, **R2)
    with pytest.raises(ValueError, match="user_answers"):
        submit(root, HOST, 3, **R3)
    with pytest.raises(ValueError, match="disposition"):
        submit(root, HOST, 3, **dict(R3, dispositions=[]))
    submit(root, HOST, 3, **R3, user_answers={"q1": "first"})
    with pytest.raises(ValueError, match="recommended_plan"):
        submit(root, PEER, 3, **R3, approach_id=HOST)
    submit(root, PEER, 3, **R3, approach_id=HOST, recommended_plan=["update"], user_answers={"q1": "second"})
    arb = panel.arbitrate(root, "study")
    assert arb["decision"] == "consensus" and arb["adopted_approach"] == HOST
    view = server._panel_detail(SimpleNamespace(root=root / "runs", bound_run=None), "study")
    assert view["rounds"][0]["entries"][1]["approach_id"] == PEER
    answer = view["rounds"][2]["entries"][1]
    assert answer["user_answers"] == {"q1": "second"} and answer["dispositions"] == ["partial"]
    assert answer["responding_to"] == [HOST + ": why?"]


def test_pause_during_provider_call_rejects_late_reply(root, monkeypatch):
    change(root, "ask", target=PEER, text="measure cost")
    submit(root, HOST, 2, **R2)

    def peer(role, **kw):
        assert "measure cost" in kw["prompt"] and "user_answers" in kw["prompt"]
        change(root, "pause")
        with pytest.raises(ValueError):
            panel.arbitrate(root, "study")
        change(root, "resume")
        return SimpleNamespace(is_error=False, final_text=json.dumps(dict(R2, user_answers={"q1": "ok"})))

    monkeypatch.setattr(panel.providers, "run_role", peer)
    with pytest.raises(ValueError, match="inputs changed"):
        panel.run_round(root, "study")
    assert PEER not in panel.load_panel(root, "study")["rounds"]["2"]
    submit(root, PEER, 2, **R2, user_answers={"q1": "new"})


def test_moderation_reweight_decide_lock_fork(root):
    for rid in [HOST, PEER]:
        submit(root, rid, 2, **R2)
    for rid in [HOST, PEER]:
        submit(root, rid, 3, **R3)
    panel.arbitrate(root, "study")
    with pytest.raises(ValueError):
        change(root, "weights", weights={HOST: 1, PEER: 99.5})
    change(root, "weights", weights={HOST: 70, PEER: 30})
    with pytest.raises(ValueError):
        panel.lock_spec(root, "study")
    assert panel.arbitrate(root, "study")["adopted_approach"] == HOST
    change(root, "decide", text="operator chooses alternative", target=PEER)
    with pytest.raises(ValueError):
        panel.arbitrate(root, "study")
    panel.lock_spec(root, "study")
    old, spec, _ = panel.verify_locked_spec(root, "study")
    assert spec["adopted_approach"] == PEER and spec["minority_dissent"][0]["role_id"] == HOST
    with pytest.raises(ValueError):
        change(root, "stop")
    pid = change(root, "followup", text="try again")
    assert panel.verify_locked_spec(root, "study")[0] == old
    new = panel.load_panel(root, pid)
    assert new["current_round"] == 4 and new["parent_panel"] == "study" and new["spec"] is None
    assert panel.round_questions(new, 4, HOST) == {"q3": "try again"}
    assert new["rounds"] == old["rounds"]


def test_stale_actions_invalid_targets_extension_and_stop(root):
    stale = controls.revision(panel.load_panel(root, "study"))
    change(root, "extend", text="compare alternatives")
    with pytest.raises(store.ConflictError):
        controls.control(root, dict(id="study", revision=stale, action="stop"))
    with pytest.raises(ValueError):
        change(root, "ask", target="nobody", text="lost")
    change(root, "extend")
    assert panel.load_panel(root, "study")["profile"]["arbitration"]["min_debate_rounds"] == 5
    with pytest.raises(ValueError):
        change(root, "extend")
    change(root, "stop")
    with pytest.raises(ValueError):
        submit(root, HOST, 2, **R2)
    with pytest.raises(ValueError):
        change(root, "resume")
