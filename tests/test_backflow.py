"""Delivery is a recoverable reservation. Only explicit receipts resolve it."""
import io
import json
from pathlib import Path

import pytest

from agent_relay import cli, partner, pipeline, runtime, store


def enqueue(root, text="summary", slot="default"):
    return partner.record_finish(root, "team", kind="fork", session_id="source", relay_run="old",
                                 backflow=text, slot=slot)["pending_backflow"][-1]


def test_migration_capacity_and_corruption(tmp_path):
    path = partner.partner_path(tmp_path, "team")
    path.parent.mkdir()
    legacy = [{"summary": str(i)} for i in range(51)]
    path.write_text(json.dumps({"owner_id": "team", "pending_backflow": legacy}))
    notes = partner.show_partner(tmp_path, "team")["pending_backflow"]
    assert [n["id"] for n in notes] == [f"bf-{i}" for i in range(1, 52)]
    assert json.loads(path.read_text())["pending_backflow"] == notes
    assert enqueue(tmp_path)["id"] == "bf-52"
    launched = partner.record_launch(tmp_path, "team", consume_backflow=True)
    assert launched["pending_backflow"] == []
    assert len(launched["delivered_backflow"]) == 52
    assert enqueue(tmp_path)["id"] == "bf-53"
    assert enqueue(tmp_path, slot="other")["id"] == "bf-1"
    broken = json.loads(path.read_text())
    del broken["delivered_backflow"][0]["delivered_at"]
    for invalid in ("{", "[]", '{"pending_backflow":{}}', json.dumps(broken)):
        path.write_text(invalid)
        with pytest.raises(ValueError):
            enqueue(tmp_path)
        assert path.read_text() == invalid


def test_only_prompt_snapshot_moves_and_busy_modes_preserve_pending(tmp_path):
    partner.record_launch(tmp_path, "team", session_id="main")
    enqueue(tmp_path)
    for mode in ("debate", "panel_r1"):
        assert not partner.resolve_partner(tmp_path, "team", mode=mode)["pending_backflow"]
    decision = partner.resolve_partner(tmp_path, "team")
    assert "bf-1" in pipeline._format_partner_context(decision)
    enqueue(tmp_path, "arrived after resolve")
    ids = [n["id"] for n in decision["pending_backflow"]]
    partner.record_launch(tmp_path, "team", kind="fork", consume_backflow=True)
    launch = partner.record_launch(tmp_path, "team", consume_backflow=True, backflow_ids=ids, task_ref="busy")
    assert [n["id"] for n in launch["pending_backflow"]] == ["bf-2"]
    assert [n["id"] for n in launch["delivered_backflow"]] == ["bf-1"]
    assert not partner.resolve_partner(tmp_path, "team")["pending_backflow"]
    with pytest.raises(store.ConflictError):
        partner.record_launch(tmp_path, "team", consume_backflow=True)


def test_requeue_and_stale_failure(tmp_path):
    enqueue(tmp_path)
    old = partner.record_launch(tmp_path, "team", consume_backflow=True, relay_run="one", attempt="a")
    batch = old["backflow_batch"]
    args = dict(batch_id=batch, actor="user", reason="cancelled", delivered_run="one")
    with pytest.raises(store.ConflictError):
        partner.requeue_backflow(tmp_path, "team", "bf-1", attempt="b", **args)
    for _ in range(2):
        note = partner.requeue_backflow(tmp_path, "team", "bf-1", attempt="a", **args)
        assert len(note["history"]) == 1
    new = partner.record_launch(tmp_path, "team", consume_backflow=True, relay_run="two", attempt="b")
    assert batch != new["backflow_batch"]
    partner.sync_backflow(tmp_path, "team", slot="default", batch_id=batch, run="one",
                          attempt={"attempt_id": "a", "status": "failed_to_start"})
    with pytest.raises(store.ConflictError):
        partner.requeue_backflow(tmp_path, "team", "bf-1", **args)
    with pytest.raises(store.ConflictError):
        partner.resolve_backflow(tmp_path, "team", "bf-1", batch_id=batch, actor="user",
                                 disposition="deferred", reason="expired")
    rec = partner.show_partner(tmp_path, "team")
    assert rec["delivered_backflow"] == new["delivered_backflow"]


@pytest.mark.parametrize("disposition", partner.DISPOSITIONS)
def test_explicit_receipts_and_cli(tmp_path, capsys, disposition):
    enqueue(tmp_path)
    batch = partner.record_launch(tmp_path, "team", consume_backflow=True)["backflow_batch"]
    args = dict(batch_id=batch, actor="user", disposition=disposition)
    with pytest.raises(ValueError):
        partner.resolve_backflow(tmp_path, "team", "bf-1", **args)
    prefix = ["partner", "backflow"]
    assert cli.main(prefix + ["list", "team", "--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)[0]["batch_id"] == batch
    key = "--evidence" if disposition == "adopted" else "--reason"
    receipts = []
    for _ in range(2):
        assert cli.main(prefix + ["resolve", "team", "bf-1", disposition, "--root", str(tmp_path),
                                   "--batch", batch, "--actor", "user", key, "checks",
                                   "--resolved-run", "new", "--resolved-sha", "a" * 40]) == 0
        receipts.append(json.loads(capsys.readouterr().out))
    assert receipts[0] == receipts[1]
    note = receipts[0]
    assert (note["relay_run"], note["session_id"], note["summary"]) == ("old", "source", "summary")
    assert (note["resolved_run"], note["actor"], note["resolved_sha"]) == ("new", "user", "a" * 40)
    assert note["status"] == disposition and note[key[2:]] == "checks"
    with pytest.raises(store.ConflictError):
        partner.requeue_backflow(tmp_path, "team", "bf-1", batch_id=batch, actor="user", reason="late")


@pytest.mark.parametrize("action", ["failed_to_start", "STOP", "uncertain", "launcher"])
def test_real_init_and_attempt_recovery(tmp_path, monkeypatch, capsys, action):
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    monkeypatch.setenv("RELAY_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("RELAY_PARTNER_ROOT", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("check"))
    partner.record_launch(tmp_path, "team", session_id="main")
    enqueue(tmp_path)
    assert cli.main(["init", "--partner", "team"]) == 0
    run = Path(capsys.readouterr().out.strip())
    if action == "launcher":
        def spawn_error(*args, **kwargs):
            raise OSError("launcher unavailable")
        monkeypatch.setattr(runtime.subprocess, "Popen", spawn_error)
        with pytest.raises(OSError):
            runtime.step(run)
        note = partner.show_partner(tmp_path, "team")["pending_backflow"][0]
        assert note["history"][0]["reason"] == "failed_to_start"
        return
    with store.locked(run):
        attempt = runtime.claim_attempt(run, store.load(run))
    aid = attempt["attempt_id"]
    note = partner.show_partner(tmp_path, "team")["delivered_backflow"][0]
    assert (note["attempt"], note["delivered_run"]) == (aid, str(run))
    if action == "STOP":
        store.cancel_run(run, action="STOP", hard_kill=False)
    elif action == "failed_to_start":
        def fail(**kwargs):
            raise OSError("unavailable")
        monkeypatch.setattr(runtime.providers, "build_launch_spec", fail)
        runtime.launch_attempt(run, aid)
        assert "bf-1" in (Path(attempt["attempt_dir"]) / "prompt.md").read_text()
    else:
        with store.locked(run):
            runtime.reconcile(run, store.load(run))
        assert not partner.show_partner(tmp_path, "team")["pending_backflow"]
        assert cli.main(["partner", "backflow", "requeue", "team", "bf-1", "--batch", note["batch_id"],
                         "--actor", "user", "--reason", "inspected"]) == 0
    rec = partner.show_partner(tmp_path, "team")
    assert not rec["delivered_backflow"]
    assert rec["pending_backflow"][0]["id"] == "bf-1"
    assert rec["pending_backflow"][0]["history"][0]["attempt"] == aid


@pytest.mark.parametrize("reject_brief", [True, False])
def test_panel_launch_failure_and_snapshot(tmp_path, monkeypatch, reject_brief):
    profile = pipeline.roles.default_profile()
    slot = profile.executor.partner_slot
    state = dict(owner_id="team", profile=profile.to_dict(), status="spec_locked", repo=str(tmp_path))
    pipeline.panel.save_panel(tmp_path, "example", state)
    monkeypatch.setattr(pipeline.panel, "verify_locked_spec",
                        lambda *_: (state, {"spec_digest": "digest"}, "instructions"))
    partner.record_launch(tmp_path, "team", session_id="main", slot=slot)
    enqueue(tmp_path, slot=slot)

    class Backend:
        def init_run(self, **kwargs):
            assert "bf-1" in kwargs["brief"]
            enqueue(tmp_path, "late", slot=slot)
            if reject_brief:
                raise ValueError("brief too long")
            return tmp_path / "run"

        def run_until_gate(self, *args, **kwargs):
            delivery = partner.show_partner(tmp_path, "team", slot=slot)
            assert [n["id"] for n in delivery["delivered_backflow"]] == ["bf-1"]
            assert [n["id"] for n in delivery["pending_backflow"]] == ["bf-2"]
            return dict(next="user", latest_attempt=dict(attempt_id="launch", status="failed_to_start"))

    if reject_brief:
        with pytest.raises(ValueError, match="brief too long"):
            pipeline.execute_panel(tmp_path, "example", backend=Backend())
    else:
        pipeline.execute_panel(tmp_path, "example", backend=Backend())
    rec = partner.show_partner(tmp_path, "team", slot=slot)
    assert not rec["delivered_backflow"]
    notes = {n["id"]: n for n in rec["pending_backflow"]}
    assert notes.keys() == {"bf-1", "bf-2"}
    assert "history" not in notes["bf-2"]
    if reject_brief:
        assert "history" not in notes["bf-1"]
    else:
        assert notes["bf-1"]["history"][0]["attempt"] == "launch"
