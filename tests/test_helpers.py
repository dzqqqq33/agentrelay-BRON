"""Tests for depth-1 subagent helpers (`relay helper add/wait/diff/land/kill`), policies, and cascade cancel."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from agent_relay import checkpoint, config, runtime, store


HELPER_WRITER = """#!/usr/bin/env python3
from pathlib import Path
import json, os, sys
Path("helper_out.py").write_text("VALUE = 42\\n", encoding="utf-8")
Path(os.environ["RELAY_FINAL_FILE"]).write_text("Wrote helper_out.py\\n", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
"""

HELPER_SLEEPER = """#!/usr/bin/env python3
from pathlib import Path
import json, os, subprocess, time
gc = subprocess.Popen(["sleep", "60"], start_new_session=True)
(Path(os.environ["RELAY_FINAL_FILE"]).parent / "pids.json").write_text(json.dumps({"h": os.getpid(), "gc": gc.pid}))
(Path(os.environ["RELAY_FINAL_FILE"]).parent / "ready").touch()
time.sleep(60)
"""


def _alive(pid):
    try:
        os.kill(pid, 0)
        p = Path(f"/proc/{pid}/stat")
        if p.exists():
            return p.read_text().rsplit(")", 1)[1].split()[0] != "Z"
        return True
    except ProcessLookupError:
        return False


class HelpersTest(unittest.TestCase):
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
        (self.repo / "base.py").write_text("X = 1\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "base.py")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "base"], check=True)

    def _new_run(self, helper_policy="worktree", max_concurrent=2, max_total=3):
        return store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="parent task",
            worker="codex",
            reviewer="manual",
            participants={"worker": {"provider": "codex"}, "reviewer": {"provider": "manual"}},
            runtime_config=None,
            helper_policy=helper_policy,
            max_helpers_concurrent=max_concurrent,
            max_helpers_total=max_total,
            repo=self.repo,
            worktree=True,
            min_free_gib=0.0,
        )

    def test_helper_policy_and_depth_1_guard(self):
        run_off = self._new_run(helper_policy="off")
        with self.assertRaisesRegex(ValueError, "disabled"):
            runtime.helper_add(run_off, name="h1", provider_name="generic", cmd_override="/bin/true", brief="x", wt_root=self.trees)

        run_ro = self._new_run(helper_policy="readonly")
        with self.assertRaisesRegex(ValueError, "readonly"):
            runtime.helper_add(run_ro, name="h1", provider_name="generic", workspace_mode="worktree", cmd_override="/bin/true", brief="x", wt_root=self.trees)

        run_wt = self._new_run(helper_policy="worktree")
        old_d = os.environ.get("RELAY_HELPER_DEPTH")
        os.environ["RELAY_HELPER_DEPTH"] = "1"
        try:
            with self.assertRaisesRegex(ValueError, "depth=1"):
                runtime.helper_add(run_wt, name="nested", provider_name="generic", cmd_override="/bin/true", brief="x", wt_root=self.trees)
        finally:
            if old_d is None:
                os.environ.pop("RELAY_HELPER_DEPTH", None)
            else:
                os.environ["RELAY_HELPER_DEPTH"] = old_d

    def test_helper_worktree_snapshot_wait_and_land(self):
        writer = self.base / "helper_writer.py"
        writer.write_text(HELPER_WRITER, encoding="utf-8")
        writer.chmod(0o700)
        run = self._new_run(helper_policy="worktree")
        parent_wt = Path(store.load(run)["workspace"]["worktree_path"])
        # Parent has uncommitted edit before spawning helper -> snapshot captures it cleanly
        (parent_wt / "base.py").write_text("X = 2\n", encoding="utf-8")

        runtime.helper_add(
            run, name="mod-a", provider_name="generic", workspace_mode="worktree",
            cmd_override=str(writer), brief="write helper_out.py", wt_root=self.trees,
        )
        done = runtime.helper_wait(run, ["mod-a"], timeout=15)
        self.assertEqual(done["mod-a"]["status"], "completed")
        self.assertEqual(done["mod-a"]["files"], ["helper_out.py"])
        self.assertFalse((parent_wt / "helper_out.py").exists())

        with store.locked(run):
            st = store.load(run)
            landed = checkpoint.land_helper_patch(st, st["helpers"]["mod-a"])
            store.commit(run, st)
        self.assertEqual(landed["files"], ["helper_out.py"])
        self.assertEqual((parent_wt / "helper_out.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertEqual((parent_wt / "base.py").read_text(encoding="utf-8"), "X = 2\n")

    def test_cascade_cancel_kills_running_helper_tree(self):
        sleeper = self.base / "helper_sleeper.py"
        sleeper.write_text(HELPER_SLEEPER, encoding="utf-8")
        sleeper.chmod(0o700)
        run = self._new_run(helper_policy="worktree")
        runtime.helper_add(
            run, name="slow-h", provider_name="generic", workspace_mode="inherit",
            cmd_override=str(sleeper), brief="sleep", wt_root=self.trees,
        )
        hdir = Path(store.load(run)["helpers"]["slow-h"]["helper_dir"])
        until = time.monotonic() + 10
        while not (hdir / "ready").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        pids = json.loads((hdir / "pids.json").read_text(encoding="utf-8"))
        self.assertTrue(_alive(pids["h"]))

        res = store.cancel_run(run, action="STOP", grace=3.0, hard_kill=True)
        self.assertEqual(res["next"], "closed")
        self.assertEqual(len(res["cancelled_helpers"]), 1)
        time.sleep(0.2)
        self.assertFalse(_alive(pids["h"]))
        if runtime.scope_supported():
            self.assertFalse(_alive(pids["gc"]))
        self.assertEqual(store.load(run)["helpers"]["slow-h"]["status"], "cancelled")
