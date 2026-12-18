import json
from pathlib import Path

import pytest

from agent_relay import cli, config, panel, roles, store

CONFIG = Path(__file__).resolve().parents[1] / "configs"
EXAMPLE = CONFIG / "codex-deepseek.example.toml"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path / "relay"))
    monkeypatch.setenv("RELAY_FRESHNESS_STAMP", str(tmp_path / "stamp.json"))
    monkeypatch.delenv("RELAY_ROLES_FILE", raising=False)


def test_legacy_and_override(tmp_path):
    old = tmp_path / "old.toml"
    old.write_text(EXAMPLE.read_text().replace("ask_focus = true", ""))
    prof = roles.load_profile(old)
    updated = prof.apply_overrides(["benchmarks.ask_focus=false", "execution.worker=::medium"])
    assert prof.benchmarks.ask_focus is True
    assert updated.benchmarks.ask_focus is False
    assert updated.apply_overrides(["benchmarks.ask_focus=true"]).benchmarks.ask_focus is True
    with pytest.raises(ValueError, match="ask_focus"):
        prof.apply_overrides(["benchmarks.ask_focus=sometimes"])


@pytest.mark.parametrize("name", ["roles", "codex-deepseek", "multi-model-kimi"])
def test_round_trip_all_sections(tmp_path, name):
    prof = roles.load_profile(CONFIG / f"{name}.example.toml")
    assert prof.benchmarks.ask_focus is True
    prof.name = 'Unicode Ω # "quoted"'
    prof.executor.delegate_fork_context = True
    prof.executor.extra_args = ['a,b', 'say "hello"', "文件", "back\\slash"]
    prof.execution_backend.verify_cmd = 'python -c "print(1)"'
    prof.benchmarks.ask_focus = False
    path = roles.save_profile(prof, tmp_path / "a" / "roles.toml")
    assert roles.load_profile(path).to_dict() == prof.to_dict()
    assert roles.WorkflowProfile.from_dict(config._loads_toml_fallback(path.read_text())).to_dict() == prof.to_dict()
    assert not path.stat().st_mode & 0o077


def test_environment_excluded_and_atomic_failure(tmp_path, monkeypatch, capsys):
    prof = roles.default_profile()
    prof.reviewer.env = {"LABEL": "local-only-value"}
    source = tmp_path / "input.json"
    source.write_text(json.dumps(prof.to_dict()))
    assert "local-only-value" not in roles.render_profile_toml(prof)
    assert cli.main(["roles", "save-default", "--profile", str(source), "--json"]) == 0
    target = config.roles_config_path()
    original = target.read_text()
    assert "local-only-value" not in original + capsys.readouterr().out
    assert "env =" not in original
    prof.executor.extra_args = ["--api-key", "never-write-this"]
    with pytest.raises(ValueError, match="credentials"):
        roles.save_profile(prof, target)
    prof.executor.extra_args = []
    monkeypatch.setenv("DEEPSEEK_API_KEY", "injected-value-for-test")
    prof.execution_backend.verify_cmd = "echo injected-value-for-test"
    with pytest.raises(ValueError, match="credentials"):
        roles.save_profile(prof, target)
    prof.execution_backend.verify_cmd = None
    def interrupted(*args):
        raise OSError("interrupted")
    monkeypatch.setattr(store.os, "replace", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        roles.save_profile(prof, target)
    assert target.read_text() == original
    assert list(target.parent.iterdir()) == [target]


def test_default_source_and_reuse(tmp_path, capsys):
    assert cli.main(["roles", "show"]) == 0
    text = capsys.readouterr().out
    assert "built-in default" in text and "ask_focus=true" in text and "default_focus=overall" in text
    assert cli.main(["roles", "save-default", "--profile", str(EXAMPLE), "--focus", "coding",
                     "--override", "analysis.lead=host:host-session:none",
                     "--override", "analysis.lead.authority=lead",
                     "--override", "analysis.challenger.authority=challenger",
                     "--override", "execution.worker=::medium", "--no-ask-focus"]) == 0
    path = config.roles_config_path()
    text = capsys.readouterr().out
    assert str(path) in text and "ask_focus=false" in text and "default_focus=coding" in text
    assert "effort=medium" in text
    assert cli.main(["roles", "show", "--json"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["source"] == str(path)
    assert saved["benchmarks"]["ask_focus"] is False
    assert saved["benchmarks"]["default_focus"] == "coding"
    assert saved["lead_analyst"] == "analysis.lead"
    assert saved["analysts"][0]["provider"] == "host"
    assert saved["analysts"][1]["provider"] == "deepseek"
    assert saved["executor"]["effort"] == "medium"
    st = panel.init_panel(tmp_path, brief="Check defaults", repo=tmp_path)
    assert st["profile"]["benchmarks"] == saved["benchmarks"]
    assert st["profile"]["executor"] == saved["executor"]
    assert cli.main(["roles", "show", "--profile", str(EXAMPLE), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source"] == str(EXAMPLE)


def test_output_precedence_and_validation(tmp_path, capsys):
    path = tmp_path / "other.toml"
    bench = CONFIG / "benchmarks.example.toml"
    args = ["roles", "save-default", "--output", str(path), "--benchmarks", str(bench),
            "--override", "benchmarks.ask_focus=false", "--ask-focus", "--json"]
    assert cli.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["path"] == str(path)
    assert output["profile"] == roles.load_profile(path).to_dict()
    assert output["profile"]["benchmarks"]["ask_focus"] is True
    assert output["profile"]["benchmarks"]["file"] == str(bench)
    assert not config.roles_config_path().exists()
    before = path.read_bytes()
    for invalid in (["--focus", "missing"], ["--no-ask-focus"], ["--override", "execution.worker=deepseek_api"]):
        with pytest.raises(SystemExit):
            cli.main(args + invalid)
        assert path.read_bytes() == before


def test_host_blind_submission_and_saved_focus(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent_relay import providers

    pinned = ["analysis.lead=host:host-session:none", "analysis.lead.authority=lead",
              "analysis.challenger.authority=challenger"]
    options = [part for arg in pinned for part in ("--override", arg)]
    assert cli.main(["roles", "save-default", "--profile", str(EXAMPLE), "--focus", "overall",
                     *options, "--override", "benchmarks.ask_focus=false"]) == 0
    prof = roles.load_profile()
    assert prof.benchmarks.ask_focus is False
    st = panel.init_panel(tmp_path, brief="Plan", repo=tmp_path,
                          focus=prof.benchmarks.default_focus, overrides=pinned)
    pid = st["panel_id"]
    assert roles.WorkflowProfile.from_dict(st["profile"]).lead_analyst.provider == "host"
    answer = dict(approach_id="primary_plan", stance_summary="Test first", recommended_plan=["test"],
                  files_to_change=[], invariants=[], risks=[], evidence=[], proposed_verify_cmd="", confidence=.8)
    panel.submit_r1(tmp_path, pid, role_id="analysis.lead", payload=answer)
    calls = []

    def peer(role, **kwargs):
        calls.append(role.provider)
        assert answer["stance_summary"] not in kwargs["prompt"]
        return SimpleNamespace(final_text=json.dumps(answer), session_id=None, is_error=False, safe_meta={})

    monkeypatch.setattr(providers, "run_role", peer)
    panel.run_r1(tmp_path, pid)
    assert calls == ["deepseek"]
    assert panel.arbitrate(tmp_path, pid)["lead_role_id"] == "analysis.lead"


def test_antigravity_host_and_codex_dispatch():
    profile = roles.load_profile(CONFIG / "antigravity-codex.example.toml")
    assert profile.lead_analyst.provider == "host"
    assert profile.lead_analyst.model.startswith("gemini-")
    assert profile.analysts[1].provider == "codex"
    assert profile.executor.dispatch_mode == "separate_session"
    bound = profile.apply_overrides(["execution.worker.dispatch_mode=in_session_subagent"])
    assert bound.executor.dispatch_mode == "in_session_subagent"
    assert bound.executor.partner_slot != bound.lead_analyst.partner_slot
    assert bound.executor.delegate_effort == "medium"
