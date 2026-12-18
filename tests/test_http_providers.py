import io
import json
from pathlib import Path
from unittest.mock import Mock
import urllib.error

import pytest

from agent_relay import cli, panel, providers, roles

TOKEN = "offline-placeholder-value"
CONFIG = Path(__file__).resolve().parents[1] / "configs"


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    for _, keys in providers._HTTP_ENDPOINTS.values():
        for key in keys:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(providers.shutil, "which", lambda *a, **k: None)
    opener = Mock()
    monkeypatch.setattr(providers.urllib.request, "build_opener", lambda handler: opener)
    return opener


@pytest.mark.parametrize("name,key,host", [
    ("deepseek", "DEEPSEEK_API_KEY", "api.deepseek.com"),
    ("kimi", "KIMI_API_KEY", "api.moonshot.cn"),
    ("glm", "ZHIPU_API_KEY", "open.bigmodel.cn"),
    ("deepseek_api", "DEEPSEEK_API_KEY", "api.deepseek.com"),
    ("kimi_api", "MOONSHOT_API_KEY", "api.moonshot.cn"),
    ("glm_api", "ZHIPU_API_KEY", "open.bigmodel.cn"),
    ("openai_compat", "OPENAI_API_KEY", "example.org"),
])
def test_chat(name, key, host, tmp_path, offline, monkeypatch):
    monkeypatch.setenv(key, TOKEN)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.org/v1")
    role = roles.RoleSpec("analysis.a", "analysis", name, model="example-model", timeout_sec=17)
    schema = tmp_path / "schema.json"
    schema.write_text('{"required":["answer"]}')
    (tmp_path / "README.md").write_text("private body")
    (tmp_path / ".env").touch()
    message = {"content": "", "reasoning_content": "discard this trace " + json.dumps({"answer": TOKEN})}
    offline.open.return_value = io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())
    out = tmp_path / "out"
    res = providers.run_role(role, prompt="inspect " + TOKEN, work_dir=out, cwd=tmp_path, output_schema=schema)
    assert not res.is_error and res.transport == "openai_compat_http"
    assert res.fallback_from == ("claude" if name in ("deepseek", "kimi", "glm") else None)
    assert "REDACTED" in json.loads(res.final_text)["answer"]
    request = offline.open.call_args.args[0]
    assert request.host == host and request.full_url.endswith("/chat/completions")
    assert request.get_header("Authorization") == "Bearer " + TOKEN
    assert offline.open.call_args.kwargs == {"timeout": 17}
    payload = json.loads(request.data)
    assert payload["model"] == role.model and "README.md" in str(payload)
    for forbidden in (TOKEN, "discard this trace", "private body", ".env"):
        assert forbidden not in str(payload)
        assert all(forbidden not in p.read_text() for p in out.iterdir())


def test_review_and_execution(tmp_path, monkeypatch, offline):
    monkeypatch.setenv("DEEPSEEK_API_KEY", TOKEN)
    role = roles.RoleSpec("review.lead", "review", "deepseek")
    message = {"content": '{"verdict":"REVISE"}', "reasoning_content": '{"verdict":"ACCEPT"}'}
    offline.open.return_value = io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())
    res = providers.run_role(role, prompt="review", work_dir=tmp_path, cwd=tmp_path)
    assert json.loads(res.final_text)["verdict"] == "REVISE"
    monkeypatch.setattr(providers.shutil, "which", lambda *a, **k: "/bin/claude")
    assert providers.check_role(role)["transport"] == "anthropic_messages"
    role = roles.RoleSpec("execution.worker", "execution", "deepseek_api")
    with pytest.raises(ValueError, match="read-only"):
        providers.run_role(role, prompt="", work_dir=tmp_path, cwd=tmp_path)
    assert offline.open.call_count == 1
    with pytest.raises(ValueError, match="environment"):
        roles.RoleSpec("analysis.a", "analysis", "deepseek", env={"DEEPSEEK_API_KEY": TOKEN})


@pytest.mark.parametrize("error", [TimeoutError(TOKEN), urllib.error.URLError(TOKEN),
                                   urllib.error.HTTPError("url", 403, TOKEN, {}, None)])
def test_safe_errors(error, offline, monkeypatch, tmp_path):
    monkeypatch.setenv("KIMI_API_KEY", TOKEN)
    offline.open.side_effect = error
    role = roles.RoleSpec("review.lead", "review", "kimi_api")
    res = providers.run_role(role, prompt="", work_dir=tmp_path, cwd=tmp_path)
    assert res.is_error and res.timed_out == isinstance(error, TimeoutError)
    assert TOKEN not in str(res) and TOKEN not in res.stderr_path.read_text()


def test_check_examples(monkeypatch, capsys, offline):
    monkeypatch.setenv("DEEPSEEK_API_KEY", TOKEN)
    for profile in ("codex-deepseek", "multi-model-kimi"):
        assert cli.main(["providers", "check", "--profile", str(CONFIG / (profile + ".example.toml")), "--json"]) == 0
        result = capsys.readouterr()
        assert TOKEN not in result.out + result.err
        rows = json.loads(result.out)
        assert len(rows) == 4
        if profile == "codex-deepseek":
            assert rows[1]["fallback_from"] == "claude"
            assert rows[1]["keys"] == {"DEEPSEEK_API_KEY": "SET"}
        else:
            assert rows[1]["keys"]["KIMI_API_KEY"] == "missing"
            assert not rows[2]["usable"] and "Claude Code" in rows[2]["advice"]
            assert rows[2]["transport"] == "anthropic_messages"
    offline.open.assert_not_called()


def test_inventory_bound(tmp_path):
    for i in range(100):
        (tmp_path / (str(i) + "a" * 120)).touch()
    assert 0 < len(providers._workspace_summary(tmp_path).encode()) <= 8192


def test_blind_panel_records_fallback(tmp_path, monkeypatch, offline):
    monkeypatch.setenv("DEEPSEEK_API_KEY", TOKEN)
    repo = tmp_path / "repo"
    repo.mkdir()
    profile = roles.load_profile(CONFIG / "codex-deepseek.example.toml")
    pid = panel.init_panel(tmp_path, brief="analyze", repo=repo, profile=profile)["panel_id"]
    payload = dict(approach_id="A", stance_summary="ok", recommended_plan=["change"], files_to_change=[],
                   invariants=[], risks=[], confidence=.9, proposed_verify_cmd="untrusted", evidence=[])
    message = {"content": json.dumps(payload)}
    offline.open.return_value = io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())
    rid = "analysis.challenger"
    result = panel.run_r1(tmp_path, pid, role_ids=[rid])
    assert result["executed"][0]["fallback_from"] == "claude"
    entry = panel.load_panel(tmp_path, pid)["r1_submissions"][rid]
    assert entry["transport"] == providers.HTTP_PROTOCOL and not entry["allow_verify_proposal"]
    assert str(tmp_path) not in offline.open.call_args.args[0].data.decode()


@pytest.mark.parametrize("provider,key", [("deepseek", "DEEPSEEK_API_KEY"),
                                           ("kimi", "MOONSHOT_API_KEY"), ("glm", "ZHIPU_API_KEY")])
def test_missing_cli_prioritizes_http_hint(provider, key, tmp_path, capsys):
    profile = (CONFIG / "codex-deepseek.example.toml").read_text()
    path = tmp_path / "roles.toml"
    path.write_text(profile.replace('provider = "deepseek"', f'provider = "{provider}"')
                    .replace('provider = "codex"', f'provider = "{provider}"'))
    assert cli.main(["providers", "check", "--profile", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    for line in lines:
        if line.startswith("execution.worker"):
            assert "Install the tool CLI" in line and "built-in HTTP" not in line
        else:
            assert f"Set {key}" in line and "built-in HTTP automatically" in line
            assert "no Claude CLI required" in line and "or install Claude Code CLI" in line
