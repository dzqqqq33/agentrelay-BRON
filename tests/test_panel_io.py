import json
from types import SimpleNamespace

import pytest

from agent_relay import panel, panel_io, roles, server


def test_confined_reads(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    file = home / "data"
    file.write_text("abcd")
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    assert panel_io.state_root(alias / "home") == home
    assert panel_io.read_text(home, file, 4) == "abcd"
    with pytest.raises(ValueError, match="too large"):
        panel_io.read_text(home, file, 3)
    with pytest.raises(PermissionError):
        panel_io.state_root(alias)
    with pytest.raises(PermissionError):
        panel_io.read_text(home, home / ".." / "home" / "data")
    monkeypatch.setenv("SERVICE_TOKEN", "private-content")
    assert panel_io.redact({"env": {}, "summary": ["private-content"]}) == {"summary": ["[REDACTED_SECRET]"]}


def test_panel_round_trip_and_locked_resources(tmp_path):
    pid = "panel-test"
    outside = tmp_path / "outside"
    outside.write_text("NOT_THE_BRIEF")
    prof = roles.default_profile()
    panel.init_panel(tmp_path, panel_id=pid, repo=tmp_path, profile=prof,
                     literal_brief=True, brief="@" + str(outside))
    directory = panel.panel_dir(tmp_path, pid)
    assert (directory / "brief.md").read_text().strip() == "@" + str(outside)
    with pytest.raises(ValueError):
        panel.lock_spec(tmp_path, pid)
    with pytest.raises(ValueError):
        panel.arbitrate(tmp_path, pid)
    proposed = "echo r1-proposal"
    payload = dict(approach_id="primary_plan", stance_summary="agree", recommended_plan=["add tests"],
                   files_to_change=["test.py"], invariants=["keep API"], risks=[], evidence=[],
                   proposed_verify_cmd=proposed, confidence=0.9)
    for analyst in prof.analysts:
        with pytest.raises(ValueError, match="confidence"):
            panel.submit_r1(tmp_path, pid, role_id=analyst.role_id, payload=dict(payload, confidence=True))
        panel.submit_r1(tmp_path, pid, role_id=analyst.role_id, payload=payload, allow_verify_proposal=False)
        path = panel_io.r1_path(tmp_path, directory, analyst.role_id)
        assert json.loads(path.read_text())["proposed_verify_cmd"] == proposed
    saved = path.rename(tmp_path / "saved")
    path.symlink_to(saved)
    with pytest.raises(PermissionError):
        panel_io.read_panel(tmp_path, pid)
    saved.replace(path)
    panel.arbitrate(tmp_path, pid)
    panel.lock_spec(tmp_path, pid)
    for name in ("arbitration.json", "spec.json"):
        assert not json.loads((directory / name).read_text())["verify_cmd"]

    srv = SimpleNamespace(root=tmp_path / "runs", bound_run=None)
    assert server._panel_detail(srv, pid)["spec_summary"] == "add tests"
    state = panel_io.read_panel(tmp_path, pid)
    source = directory / "panel.json"
    original = source.read_text()
    state["spec"]["spec_md"] = str(outside)
    source.write_text(json.dumps(state))
    with pytest.raises(PermissionError):
        server._panel_detail(srv, pid)
    source.write_text(original)
    spec = directory / "spec.md"
    saved = spec.rename(tmp_path / "spec")
    spec.symlink_to(saved)
    with pytest.raises(PermissionError):
        server._panel_detail(srv, pid)
    saved.replace(spec)
    text = spec.read_text()
    assert proposed not in text
    spec.write_text(text + "unexpected change")
    with pytest.raises(ValueError, match="spec.md"):
        server._panel_detail(srv, pid)
    spec.write_text(text)
    (directory / "spec.json").write_text("{}")
    with pytest.raises(ValueError, match="digest"):
        server._panel_detail(srv, pid)
