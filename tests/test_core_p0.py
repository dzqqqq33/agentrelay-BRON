"""P0 core correctness tests: SHA-locked ACCEPT/land, crash-safe land+retry-sync, bounded observe, macOS fallback, privacy."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_relay import checkpoint, config, observe, runtime, store


class CoreP0Test(unittest.TestCase):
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
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        (self.repo / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "app.py")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "base"], check=True)

    def _new_run(self, **kwargs):
        return store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="update app.py",
            worker="codex",
            reviewer="manual",
            participants={"worker": {"provider": "codex"}, "reviewer": {"provider": "manual"}},
            runtime_config=None,
            repo=self.repo,
            worktree=True,
            min_free_gib=0.0,
            **kwargs,
        )

    def test_accept_and_land_locked_to_reviewed_sha_despite_later_manual_checkpoint(self):
        """Reviewer check #1: manual checkpoint B created after READY_FOR_REVIEW A must NEVER be landed."""
        run = self._new_run()
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "app.py").write_text("VAL = 2  # reviewed A\n", encoding="utf-8")
        r = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="delivery A")
        sha_a = r["event"]["checkpoint_sha"]

        # Stray edit + manual checkpoint B during review (does not advance board gate)
        (wt / "app.py").write_text("VAL = 999  # unreviewed B\n", encoding="utf-8")
        with store.locked(run):
            st = store.load(run)
            _, meta_b = checkpoint.capture(run, st, None, "manual B", [])
            store.commit(run, st)
        sha_b = meta_b["commit"]
        self.assertNotEqual(sha_a, sha_b)

        # Reviewer accepts delivery #2 (A)
        acc = store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="accept A")
        self.assertEqual(acc["event"]["accepted_sha"], sha_a)
        st = store.load(run)
        self.assertEqual(st["workspace"]["accepted_sha"], sha_a)

        # Land MUST apply A (VAL = 2), NOT B (VAL = 999)
        with store.locked(run):
            st = store.load(run)
            landed = checkpoint.land(run, st, commit_msg="feat: land reviewed A", do_clean=True)
        self.assertEqual(landed["accepted_sha"], sha_a)
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VAL = 2  # reviewed A\n")

    def test_ephemeral_pytest_caches_do_not_block_land_and_clean(self):
        run = self._new_run()
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "app.py").write_text("VAL = 5\n", encoding="utf-8")
        (wt / "__pycache__").mkdir()
        (wt / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"pyc")
        (wt / ".pytest_cache").mkdir()
        (wt / ".pytest_cache" / "README.md").write_text("cache\n", encoding="utf-8")
        store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="tested")
        store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="ok")
        with store.locked(run):
            st = store.load(run)
            landed = checkpoint.land(run, st, commit_msg="feat: val 5", do_clean=True)
        self.assertTrue(landed["committed"])
        self.assertTrue(landed["cleaned"])
        self.assertEqual(landed["files"], ["app.py"])

    def test_land_sync_failure_preserves_merged_and_allows_retry_sync(self):
        """Reviewer check #2: commit succeeds then --sync-cmd fails -> state is merged & --retry-sync succeeds."""
        run = self._new_run()
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "app.py").write_text("VAL = 3\n", encoding="utf-8")
        store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="v1")
        store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="ok")

        with store.locked(run):
            st = store.load(run)
            with self.assertRaisesRegex(ValueError, "retry-sync"):
                checkpoint.land(run, st, commit_msg="feat: val 3", sync_cmd=f"{sys.executable} -c 'import sys; sys.exit(2)'")

        st_after = store.load(run)
        self.assertEqual(st_after["workspace"]["lifecycle"], "merged")
        self.assertEqual(st_after["workspace"]["sync_status"], "failed")
        self.assertTrue(st_after["workspace"]["landed_commit"])
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VAL = 3\n")

        # Retry sync only (no re-apply!)
        marker = self.base / "synced_ok"
        with store.locked(run):
            st = store.load(run)
            res = checkpoint.land(
                run, st,
                sync_cmd=f"{sys.executable} -c \"from pathlib import Path; Path({str(marker)!r}).write_text('done')\"",
                retry_sync=True,
                do_clean=True,
            )
        self.assertTrue(res["synced"])
        self.assertTrue(res["cleaned"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "done")
        self.assertEqual(store.load(run)["workspace"]["sync_status"], "ok")

    def test_land_crash_recovery_after_commit_before_state_update(self):
        """Crash recovery check: if crash occurs after git commit before state.json marks merged, rerun recovers cleanly."""
        run = self._new_run()
        wt = Path(store.load(run)["workspace"]["worktree_path"])
        (wt / "app.py").write_text("VAL = 7\n", encoding="utf-8")
        r = store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="v1")
        sha_a = r["event"]["checkpoint_sha"]
        store.post_event(run, actor="reviewer", at=2, kind="ACCEPT", body="ok")

        # Simulate crash right after writing land_intent + committing to target repo
        prev_head = checkpoint.git(self.repo, "rev-parse", "HEAD").decode().strip()
        patch_bytes = checkpoint.git(wt, "diff", "--binary", store.load(run)["workspace"]["base_commit"], sha_a, "--")
        checkpoint.git(self.repo, "apply", "--index", data=patch_bytes)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "committed before crash"], check=True)
        with store.locked(run):
            st = store.load(run)
            st["workspace"]["land_intent"] = dict(
                target_branch="main", target_prev_head=prev_head, accepted_sha=sha_a, started_at=store.timestamp()
            )
            store.commit(run, st)

        with store.locked(run):
            st = store.load(run)
            res = checkpoint.land(run, st, commit_msg="retry after crash", do_clean=True)
        self.assertTrue(res["recovered"])
        self.assertTrue(res["cleaned"])
        self.assertEqual(store.load(run)["workspace"]["lifecycle"], "cleaned")

    def test_observe_bounded_reads_and_offset_cache(self):
        """Reviewer check #3: _read_bounded reads only max_bytes and second poll reads 0 bytes."""
        big = self.base / "big.patch"
        big.write_bytes(b"a" * (400 * 1024))
        res = observe._read_bounded(big, max_bytes=1024)
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["text"]), 1024)
        self.assertEqual(res["size"], 400 * 1024)

        ev = self.base / "events.jsonl"
        ev.write_text(json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n", encoding="utf-8")
        p1 = observe.parse_events(ev, tail_n=5)
        self.assertGreater(p1["bytes_read"], 0)
        p2 = observe.parse_events(ev, tail_n=5)
        self.assertEqual(p2["bytes_read"], 0)
        with ev.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}) + "\n")
        p3 = observe.parse_events(ev, tail_n=5)
        self.assertEqual(p3["total_events"], 2)
        self.assertEqual(p3["turns"], 1)
        self.assertLess(p3["bytes_read"], ev.stat().st_size)

    def test_macos_missing_proc_graceful_fallback(self):
        orig_exists = Path.exists

        def fake_exists(p):
            if str(p) == "/proc/self/mountinfo":
                return False
            return orig_exists(p)

        with patch.object(Path, "exists", fake_exists):
            verified = checkpoint.local_fs_check(self.repo)
            self.assertIn(verified, (True, False))

    def test_ps_without_proc_distinguishes_zombies_and_reaped_children(self):
        from agent_relay import partner

        with (patch.object(Path, "exists", return_value=False),
              patch("os.kill") as probe, patch("subprocess.run") as ps):
            start = "Mon Dec 21 13:15:17 2026"
            ps.return_value.stdout = f"S+  {start}\n"
            self.assertEqual(runtime.pid_identity(123), start)
            self.assertIn("state=", ps.call_args.args[0])
            ps.return_value.stdout = f"Z   {start}\n"
            self.assertIsNone(runtime.pid_identity(123))
            self.assertFalse(partner._pid_alive(123))
            ps.return_value.stdout = ""
            probe.side_effect = [None, ProcessLookupError()]
            self.assertIsNone(runtime.pid_identity(123))

    def test_three_state_scope_unknown_never_reports_exited(self):
        with patch("subprocess.run", side_effect=OSError("dbus unavailable")), patch("shutil.which", return_value="/usr/bin/systemctl"):
            self.assertEqual(runtime.scope_state("relay-test.scope"), "unknown")
            res = runtime.terminate_process({"attempt_id": "a1", "scope_unit": "relay-test.scope"})
            self.assertFalse(res["terminated"])
            self.assertEqual(res["status"], "unknown")

    def test_secret_sanitization_and_repo_privacy_audit(self):
        fake_key = "sk-" + "secret123456789012"
        env = config.sanitize_env_for_verify({"PATH": "/usr/bin", "DEEPSEEK_API_KEY": fake_key, "SAFE": "1"})
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertEqual(env["SAFE"], "1")
        self.assertNotIn("sk-secret", config.redact_secrets("key=" + fake_key))

        repo_root = Path(__file__).resolve().parents[1]
        audit_script = repo_root / "scripts" / "check_sanitization.py"
        proc = subprocess.run(
            [sys.executable, str(audit_script), "--repo-root", str(repo_root)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)

        # Verify audit script catches synthetic secret & personal path leaks
        bad_file = self.base / "synthetic_leak.txt"
        bad_file.write_text(
            "token=" + "sk-" + "a" * 24 + "\n" + "path=/" + "home" + "/exampleuser/project\n",
            encoding="utf-8",
        )
        bad_proc = subprocess.run(
            [sys.executable, str(audit_script), str(bad_file)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertIn("raw API key", bad_proc.stderr)
        self.assertIn("hardcoded personal home path", bad_proc.stderr)
