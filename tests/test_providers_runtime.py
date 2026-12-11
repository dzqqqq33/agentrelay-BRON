"""Tests for multi-provider adapters (resumable & stateless), secret isolation, and scope hard-cancel."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from agent_relay import checkpoint, config, observe, providers, runtime, store


STATELESS_WORKER = """#!/usr/bin/env python3
from pathlib import Path
import json, os, subprocess, sys

run_dir = os.environ["RELAY_RUN_DIR"]
gate = os.environ["RELAY_GATE_SEQ"]
prompt = Path(os.environ["RELAY_PROMPT_FILE"]).read_text(encoding="utf-8")
(Path(os.environ["RELAY_FINAL_FILE"]).parent / "seen_prompt.txt").write_text(prompt, encoding="utf-8")
Path("hello.txt").write_text(f"gate-{gate}\\n", encoding="utf-8")
subprocess.run(
    [sys.executable, "-m", "agent_relay.cli", "post", run_dir, "--as", "worker", "--at", gate, "READY_FOR_REVIEW"],
    input=f"Stateless delivery for gate {gate}\\n", text=True, check=True, stdout=subprocess.DEVNULL,
)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done", "usage": {"input_tokens": 20, "output_tokens": 5}}))
"""


class ProvidersRuntimeTest(unittest.TestCase):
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
        (self.repo / "hello.txt").write_text("init\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "hello.txt")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

    def test_deepseek_provider_spec_isolates_secret_to_child_env_only(self):
        fake_key = "sk-" + "testfake" * 3
        old = os.environ.get("DEEPSEEK_API_KEY")
        os.environ["DEEPSEEK_API_KEY"] = fake_key
        try:
            argv, child_env, meta = providers.build_launch_spec(
                provider_name="deepseek",
                prompt="hello",
                prompt_file=self.base / "p.md",
                final_file=self.base / "f.md",
                run_dir=self.base,
                cwd=self.repo,
            )
            self.assertIn("--setting-sources", argv)
            self.assertEqual(meta["model"], "deepseek-chat")
            self.assertEqual(child_env["ANTHROPIC_BASE_URL"], "https://api.deepseek.com/anthropic")
            self.assertEqual(child_env["ANTHROPIC_AUTH_TOKEN"], fake_key)
            self.assertNotIn(fake_key, " ".join(argv))
            self.assertNotIn(fake_key, json.dumps(meta))
            self.assertNotIn("--dangerously-skip-permissions", argv)
        finally:
            if old is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old

    def test_stateless_generic_provider_multi_turn_and_steering_injection(self):
        worker = self.base / "stateless_worker.py"
        worker.write_text(STATELESS_WORKER, encoding="utf-8")
        worker.chmod(0o700)
        run = store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="update hello.txt",
            worker="generic",
            reviewer="manual",
            participants={
                "worker": {"provider": "generic", "cmd": str(worker), "capabilities": {"resume": False}},
                "reviewer": {"provider": "manual", "notifier": {"type": "manual"}},
            },
            runtime_config={"cwd": str(self.repo), "provider": "generic", "cmd": str(worker), "sandbox": "workspace-write", "args": []},
            repo=self.repo,
            worktree=True,
            min_free_gib=0.0,
        )
        # Round 1
        runtime.step(run)
        until = time.monotonic() + 10
        while store.load(run)["next"] != "reviewer":
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        # Wait for receipt then reconcile
        a1_dir = Path(store.load(run)["attempts"][0]["attempt_dir"])
        while not (a1_dir / "receipt.json").exists():
            time.sleep(0.05)
        runtime.step(run)

        # Queue soft steering + REVISE -> Round 2 stateless handoff includes steering & board context!
        store.steer_add(run, "Include extra detail in gate 3")
        store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="Please address steering")
        runtime.step(run)
        until = time.monotonic() + 10
        while store.load(run)["events"][-1]["seq"] < 4:
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        a2_dir = Path(store.load(run)["attempts"][1]["attempt_dir"])
        until = time.monotonic() + 10
        while not (a2_dir / "receipt.json").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        runtime.step(run)
        seen2 = (a2_dir / "seen_prompt.txt").read_text(encoding="utf-8")
        self.assertIn("Current Board Context (Stateless Handoff)", seen2)
        self.assertIn("Include extra detail in gate 3", seen2)
        st = store.load(run)
        self.assertEqual(st["steering"][0]["status"], "addressed")
        self.assertEqual(st["steering"][0]["addressed_at_seq"], 4)

    def test_claude_stream_error_detected_even_on_exit_zero(self):
        ev = self.base / "claude_err.jsonl"
        ev.write_text(
            json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 405", "session_id": "sid-1"}) + "\n",
            encoding="utf-8",
        )
        info = providers.inspect_stream("claude_stream_json", ev)
        self.assertTrue(info["is_error"])
        self.assertIn("405", info["error_message"])
        self.assertEqual(info["session_id"], "sid-1")
        parsed = observe.parse_events(ev)
        self.assertEqual(len(parsed["errors"]), 1)
