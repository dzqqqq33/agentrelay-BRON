"""Zero-API-key offline demo exercising heterogeneous relay, helper subagents, verify ask-gate, steering, and land."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from . import checkpoint, config, runtime, store


MOCK_HELPER_SCRIPT = """#!/usr/bin/env python3
from pathlib import Path
import json, os, sys

mode = os.environ.get("MOCK_HELPER_MODE", "readonly")
report = Path(os.environ["RELAY_FINAL_FILE"])
if mode == "worktree":
    Path("test_calc.py").write_text(
        "from calc import add\\n\\ndef test_add():\\n    assert add(2, 3) == 5\\n    assert add(-1, 1) == 0\\n",
        encoding="utf-8",
    )
    print(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "test_calc.py"}]}}))
    report.write_text("Added unit tests in test_calc.py covering positive and negative inputs.\\n", encoding="utf-8")
else:
    text = Path("calc.py").read_text(encoding="utf-8")
    report.write_text(f"Audited calc.py ({len(text)} bytes): found missing input type validation.\\n", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 45}}))
"""


def run_demo(keep: bool = False) -> dict:
    base_cm = None
    if keep:
        base = Path(tempfile.mkdtemp(prefix="agent_relay_demo_", dir=str(config.temp_dir())))
    else:
        base_cm = tempfile.TemporaryDirectory(prefix="agent_relay_demo_", dir=str(config.temp_dir()))
        base = Path(base_cm.name)

    try:
        repo = base / "sample_repo"
        runs = base / "runs"
        trees = base / "trees"
        repo.mkdir()
        runs.mkdir()
        checkpoint.git(repo, "init", "-q", "-b", "main")
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Demo User"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "demo@example.com"], check=True)
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b  # intentional bug\n", encoding="utf-8")
        checkpoint.git(repo, "add", "calc.py")
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial buggy calc"], check=True)

        helper_bin = base / "mock_helper.py"
        helper_bin.write_text(MOCK_HELPER_SCRIPT, encoding="utf-8")
        helper_bin.chmod(0o700)

        print("[1/7] Initializing Git-worktree relay run with --verify-policy ask & --helper-policy worktree...", flush=True)
        run = store.init_run(
            root=runs,
            wt_root=trees,
            brief="Fix add(a, b) bug in calc.py, delegate parallel audit + unit tests to helpers, and pass verification.",
            worker="codex",
            reviewer="deepseek",
            participants={
                "worker": {"provider": "generic", "model": "mock-worker", "capabilities": {"resume": False}},
                "reviewer": {"provider": "manual", "model": "mock-reviewer", "notifier": {"type": "manual"}},
            },
            runtime_config=None,
            limit=3,
            verify_policy="ask",
            verify_cmd=f"{sys.executable} -c \"import calc; assert calc.add(2, 3) == 5; print('VERIFY_OK')\"",
            verify_timeout=30,
            helper_policy="worktree",
            repo=repo,
            worktree=True,
            min_free_gib=0.0,
        )
        wt = Path(store.load(run)["workspace"]["worktree_path"])

        print("[2/7] Lead worker spawns 2 parallel helpers (1 readonly audit + 1 isolated worktree test author)...", flush=True)
        runtime.helper_add(
            run, name="audit-ds", provider_name="generic", workspace_mode="inherit",
            cmd_override=str(helper_bin), brief="Audit calc.py for edge cases", wt_root=trees,
        )
        # Switch helper script mode via env for worktree helper
        wt_helper_bin = base / "mock_wt_helper.py"
        wt_helper_bin.write_text(MOCK_HELPER_SCRIPT.replace('os.environ.get("MOCK_HELPER_MODE", "readonly")', '"worktree"'), encoding="utf-8")
        wt_helper_bin.chmod(0o700)
        runtime.helper_add(
            run, name="tests-glm", provider_name="generic", workspace_mode="worktree",
            cmd_override=str(wt_helper_bin), brief="Add unit tests in test_calc.py", wt_root=trees,
        )
        helpers = runtime.helper_wait(run, ["audit-ds", "tests-glm"], timeout=30)
        assert all(h["status"] == "completed" for h in helpers.values()), helpers
        with store.locked(run):
            st = store.load(run)
            landed_h = checkpoint.land_helper_patch(st, st["helpers"]["tests-glm"])
            store.commit(run, st)
        print(f"      Helpers completed and tests-glm landed into parent worktree: {landed_h['files']}", flush=True)

        print("[3/7] User queues a non-interrupting soft-steering note mid-run...", flush=True)
        steer_res = store.steer_add(run, "Also add a clear docstring to add(a, b).")
        print(f"      Queued steering {steer_res['steering']['id']} (status={steer_res['steering']['status']})", flush=True)

        print("[4/7] Worker fixes calc.py and submits v1 READY_FOR_REVIEW (creates SHA-locked checkpoint & ask-gate)...", flush=True)
        (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        r1 = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="Fixed add() and integrated helper tests.")
        sha1 = r1["event"]["checkpoint_sha"]
        print(f"      Delivery #2 locked to checkpoint SHA {sha1[:8]}", flush=True)

        print("[5/7] Reviewer sees queued steering note & sends REVISE -> Worker adds docstring -> v2 READY_FOR_REVIEW...", flush=True)
        store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="Incorporate queued steering note: add docstring.")
        (wt / "calc.py").write_text('def add(a, b):\n    """Return the sum of a and b."""\n    return a + b\n', encoding="utf-8")
        with store.locked(run):
            st = store.load(run)
            store.inject_steering(st, store.pending_steering(st), "demo-worker", 3)
            store.commit(run, st)
        r2 = store.post_event(
            run, actor="worker", at=3, kind="READY_FOR_REVIEW", body="Added docstring per steering note.",
            steer_dispositions=[dict(id=steer_res["steering"]["id"], disposition="adopted",
                                     evidence="calc.py add() documents the sum of a and b.")],
        )
        sha2 = r2["event"]["checkpoint_sha"]
        v2 = store.load(run)["verifications"][-1]
        print(f"      Delivery #4 locked to SHA {sha2[:8]}; verification {v2['verify_id']} awaiting approval ({v2['status']})", flush=True)

        print("[6/7] Operator approves verification on locked SHA -> runs out-of-lock in detached temp worktree...", flush=True)
        store.verify_approve(run, v2["verify_id"], expected_sha=sha2)
        vres = runtime.run_verification(run, v2["verify_id"])
        assert vres["outcome"] == "pass", vres
        print(f"      Verification {vres['verify_id']} PASSED (exit={vres['exit_code']}) -> Reviewer posts ACCEPT", flush=True)
        store.post_event(run, actor="reviewer", at=4, kind="ACCEPT", body="Verified and docstring present.")

        print("[7/7] Landing ONLY the accepted SHA cleanly onto main repo & cleaning worktree...", flush=True)
        with store.locked(run):
            st = store.load(run)
            landed = checkpoint.land(run, st, commit_msg="fix(calc): fix add() and add tests", do_clean=True)
            store.commit(run, st)
        assert landed["committed"] and landed["cleaned"]
        print(f"      Landed commit {landed['commit_sha'][:8]} on main with files: {landed['files']}", flush=True)
        print("DEMO PASSED: zero API keys, full heterogeneous relay + helpers + steering + verify-gate + land!", flush=True)
        return dict(ok=True, run=str(run), repo=str(repo), landed=landed, kept=keep)
    finally:
        if base_cm is not None:
            base_cm.cleanup()
