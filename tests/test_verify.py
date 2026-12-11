"""Tests for permission-gated out-of-lock verification (`--verify-policy off|ask|auto`)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_relay import checkpoint, config, runtime, store


class VerifyGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(config.temp_dir()))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runs = self.base / "runs"
        self.trees = self.base / "trees"
        self.repo = self.base / "repo"
        self.runs.mkdir()
        self.repo.mkdir()
        checkpoint.git(self.repo, "init", "-q", "-b", "main")
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@e.com"], check=True)
        (self.repo / "m.py").write_text("OK = False\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "m.py")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

    def _new_run(self, policy, cmd):
        return store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="make OK=True",
            worker="codex",
            reviewer="manual",
            participants={"worker": {"provider": "codex"}, "reviewer": {"provider": "manual"}},
            runtime_config=None,
            verify_policy=policy,
            verify_cmd=cmd,
            verify_timeout=15,
            repo=self.repo,
            worktree=True,
            min_free_gib=0.0,
        )

    def test_ask_gate_blocks_accept_until_approved_and_strips_api_keys(self):
        # Verify command asserts OK=True AND asserts DEEPSEEK_API_KEY is NOT leaked into verify env!
        cmd = f"{sys.executable} -c \"import os, m; assert 'DEEPSEEK_API_KEY' not in os.environ; assert m.OK is True\""
        run = self._new_run("ask", cmd)
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "m.py").write_text("OK = True\n", encoding="utf-8")
        r = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="set OK=True")
        sha = r["event"]["checkpoint_sha"]

        v = store.load(run)["verifications"][0]
        self.assertEqual(v["status"], "pending_approval")
        self.assertEqual(v["checkpoint_sha"], sha)

        # ACCEPT blocked before verification passes
        with self.assertRaises(store.ConflictError):
            store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="try accept")

        # Dual-tab idempotent approve: first returns changed=True, second returns changed=False!
        a1 = store.verify_approve(run, v["verify_id"], expected_sha=sha, request_id="tab-1")
        a2 = store.verify_approve(run, v["verify_id"], expected_sha=sha, request_id="tab-2")
        self.assertTrue(a1["changed"])
        self.assertFalse(a2["changed"])

        old = os.environ.get("DEEPSEEK_API_KEY")
        os.environ["DEEPSEEK_API_KEY"] = "sk-" + "noleak" * 4
        try:
            res = runtime.run_verification(run, v["verify_id"])
        finally:
            if old is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old

        self.assertEqual(res["outcome"], "pass")
        # Now ACCEPT succeeds
        acc = store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="verified")
        self.assertEqual(acc["next"], "closed")

    def test_stale_sha_pass_cannot_unlock_newer_delivery(self):
        cmd = f"{sys.executable} -c \"import m; assert m.OK is True\""
        run = self._new_run("ask", cmd)
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "m.py").write_text("OK = True\n", encoding="utf-8")
        r1 = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="v1")
        sha1 = r1["event"]["checkpoint_sha"]
        v1 = store.load(run)["verifications"][0]
        store.verify_approve(run, v1["verify_id"], expected_sha=sha1)
        runtime.run_verification(run, v1["verify_id"])  # passes for sha1

        # Reviewer requests revise -> worker breaks m.py in v2 (sha2)
        store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="tweak")
        (wt / "m.py").write_text("OK = False\n", encoding="utf-8")
        r2 = store.post_event(run, actor="worker", at=3, kind="READY_FOR_REVIEW", body="v2")
        sha2 = r2["event"]["checkpoint_sha"]
        self.assertNotEqual(sha1, sha2)

        # Even though sha1 passed, sha2 is pending_approval -> ACCEPT MUST FAIL!
        with self.assertRaises(store.ConflictError):
            store.post_event(run, actor="reviewer", at=4, kind="ACCEPT", body="accept v2")

    def test_auto_mode_test_failure_triggers_bounded_revise_and_env_error_escalates(self):
        # Test failure triggers automatic REVISE
        run = self._new_run("auto", f"{sys.executable} -c \"import m; assert m.OK is True\"")
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "m.py").write_text("OK = False\n", encoding="utf-8")
        store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="v1")
        v = store.load(run)["verifications"][0]
        self.assertEqual(v["status"], "queued")
        res = runtime.run_verification(run, v["verify_id"])
        self.assertEqual(res["outcome"], "test_failed")
        st = store.load(run)
        self.assertEqual(st["next"], "worker")
        self.assertEqual(st["events"][-1]["kind"], "REVISE")
        self.assertEqual(st["used"], 1)

        # Missing binary -> env_error escalates to user (does not loop worker)
        run2 = self._new_run("auto", "nonexistent_verify_binary_xyz_123")
        store.post_event(run2, actor="worker", at=1, kind="READY_FOR_REVIEW", body="v1")
        v2 = store.load(run2)["verifications"][0]
        res2 = runtime.run_verification(run2, v2["verify_id"])
        self.assertEqual(res2["outcome"], "env_error")
        self.assertEqual(store.load(run2)["next"], "user")
