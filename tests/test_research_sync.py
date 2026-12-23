import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_relay import cli, panel, rankings, roles, weights


def test_paged_sync_aliases_and_offline(tmp_path, monkeypatch, capsys):
    target = tmp_path / "snapshot.toml"
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ARTIFICIAL_ANALYSIS_API_KEY"):
        weights.sync_benchmarks(output=target)
    assert not target.exists()
    monkeypatch.setenv("ARTIFICIAL_ANALYSIS_API_KEY", "test-credential")
    calls = []

    def fetch(req, timeout):
        calls.append(req.full_url)
        assert timeout and req.get_header("X-api-key") == "test-credential"
        index = len(calls)
        return io.BytesIO(json.dumps({"pagination": {"page": index, "total_pages": 2, "has_more": index < 2},
            "data": [{"slug": ["deepseek-r1", "kimi-k2-thinking"][index-1],
                      "evaluations": {"artificial_analysis_intelligence_index": 78, "coding_index": 74,
                                      "math_index": 76, "long_context": 80, "writing": 69, "mmmu": .75}}]}).encode())
    monkeypatch.setattr(rankings.request, "urlopen", fetch)
    assert cli.main(["weights", "sync", "--output", str(target), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["synced"] == 2
    assert "page=2" in calls[-1]
    data = weights.load_benchmarks(target)
    names = rankings.lookup(data["models"])
    assert names["ds"] == names["deepseekreasoner"]
    entry = data["models"][names["ds"]]
    assert entry.get("scores", entry)["multimodal"] == 75
    assert "test-credential" not in target.read_text()
    before = target.read_bytes()
    def offline(req, timeout):
        assert not req.get_header("X-api-key")
        raise OSError("unavailable")
    monkeypatch.setattr(rankings.request, "urlopen", offline)
    with pytest.raises(ValueError, match="unchanged"):
        weights.sync_benchmarks(source="url", url="https://example.org/models", output=target)
    assert target.read_bytes() == before


def test_alias_mapping(tmp_path):
    models = {"deepseek-reasoner": {}, "deepseek-chat": {}, "kimi-k2-thinking": {}}
    names = rankings.lookup(models, {"My Peer": "deepseek-r1"})
    for name in ("provider/DeepSeek R1-2025-06-01", "DS", "my_peer", "deepseek.reasoner-20250601"):
        assert names[rankings.key(name)] == "deepseek-reasoner"
    assert names["deepseekv3"] == "deepseek-chat"
    assert names["kimi"] == "kimi-k2-thinking"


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


def test_custom_alias_survives_sync(tmp_path, monkeypatch):
    path = tmp_path / "benchmarks.toml"
    path.write_text('[aliases]\n"my peer" = "deepseek-reasoner"\n[models."deepseek-reasoner"]\noverall = 55\ncoding = 42\n')
    monkeypatch.setattr(rankings.request, "urlopen", lambda req, timeout: io.BytesIO(
        b'{"data":[{"slug":"deepseek-r1","evaluations":{"artificial_analysis_intelligence_index":87,"coding_index":null}}]}'))
    weights.sync_benchmarks(source="url", url="https://example.org/models", output=path)
    bench = weights.load_benchmarks(path)
    assert bench["aliases"]["my peer"] == "deepseek-reasoner"
    entry = bench["models"]["deepseek-reasoner"]
    assert entry.get("scores", entry)["coding"] == 42
    assert entry.get("scores", entry)["overall"] == 87
    rec = weights.recommend_for_models(["provider/My_PEER-20250101", "ds"], benchmarks_path=path)
    assert [a["raw_score"] for a in rec["analysts"]] == [87, 87]


def test_legacy_and_failed_second_page(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    monkeypatch.setenv("ARTIFICIAL_ANALYSIS_API_KEY", "test-credential")
    path = tmp_path / "snapshot.toml"
    def legacy(req, timeout):
        if req.full_url == rankings.AA:
            raise HTTPError(req.full_url, 404, "missing", {}, None)
        assert req.full_url == rankings.LEGACY
        return io.BytesIO(b'{"data":[{"slug":"test-model","intelligence_index":80}]}')
    monkeypatch.setattr(rankings.request, "urlopen", legacy)
    weights.sync_benchmarks(output=path)
    original = path.read_bytes()
    def incomplete(req, timeout):
        if "page=2" in req.full_url:
            raise TimeoutError
        return io.BytesIO(b'{"pagination":{"has_more":true},"data":[{"slug":"test-model","math_index":64}]}')
    monkeypatch.setattr(rankings.request, "urlopen", incomplete)
    with pytest.raises(ValueError, match="unchanged"):
        weights.sync_benchmarks(output=path)
    assert path.read_bytes() == original
