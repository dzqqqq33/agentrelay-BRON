"""Tests for 1:1 partner bindings (`relay partner`), native session resume/fork across providers, and sanitization."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

from agent_relay import checkpoint, cli, config, observe, partner, providers, runtime, store

# Mock Codex CLI script: inspects argv (exec / exec resume / exec fork), records argv & prompt,
# emits thread.started JSONL, and posts READY_FOR_REVIEW unless MOCK_FAIL or MOCK_SAME_SID is set.
MOCK_CODEX = """#!/usr/bin/env python3
from pathlib import Path
import json, os, subprocess, sys

argv = sys.argv[1:]
run_dir = os.environ["RELAY_RUN_DIR"]
gate = os.environ["RELAY_GATE_SEQ"]
final_file = Path(os.environ["RELAY_FINAL_FILE"])
attempt_dir = final_file.parent
prompt = Path(os.environ["RELAY_PROMPT_FILE"]).read_text(encoding="utf-8")

(attempt_dir / "seen_argv.json").write_text(json.dumps(argv), encoding="utf-8")
(attempt_dir / "seen_prompt.txt").write_text(prompt, encoding="utf-8")

mode = "new"
target_sid = None
if len(argv) >= 2 and argv[0] == "exec" and argv[1] in ("resume", "fork"):
    mode = argv[1]
    # Usage: exec <resume|fork> [OPTIONS] <SESSION_ID> <PROMPT>
    target_sid = argv[-2]

if os.environ.get("MOCK_EXIT_CODE"):
    code = int(os.environ["MOCK_EXIT_CODE"])
    print(json.dumps({"type": "turn.failed", "message": "mock failure"}))
    sys.exit(code)

if mode == "fork":
    if os.environ.get("MOCK_SAME_SID") == "1":
        out_sid = target_sid
    else:
        out_sid = os.environ.get("MOCK_FORK_SID") or f"{target_sid}-child-{gate}"
elif mode == "resume":
    out_sid = os.environ.get("MOCK_RESUME_SID") or target_sid
else:
    out_sid = os.environ.get("MOCK_NEW_SID") or f"codex-new-{gate}"

print(json.dumps({"type": "thread.started", "thread_id": out_sid}), flush=True)
if os.environ.get("MOCK_NO_POST") != "1":
    Path("work.txt").write_text(f"codex-{mode}-gate-{gate}\\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-m", "agent_relay.cli", "post", run_dir, "--as", "worker", "--at", gate, "READY_FOR_REVIEW"],
        input=f"Codex {mode} delivery for gate {gate}\\n",
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
final_file.write_text(f"done {mode} {out_sid}\\n", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}), flush=True)
"""

# Mock Claude/DeepSeek CLI script: inspects --resume and --fork-session flags, records argv & prompt,
# emits Claude stream-json events, and posts READY_FOR_REVIEW.
MOCK_CLAUDE = """#!/usr/bin/env python3
from pathlib import Path
import json, os, subprocess, sys

argv = sys.argv[1:]
run_dir = os.environ["RELAY_RUN_DIR"]
gate = os.environ["RELAY_GATE_SEQ"]
final_file = Path(os.environ["RELAY_FINAL_FILE"])
attempt_dir = final_file.parent
prompt = Path(os.environ["RELAY_PROMPT_FILE"]).read_text(encoding="utf-8")

(attempt_dir / "seen_argv.json").write_text(json.dumps(argv), encoding="utf-8")
(attempt_dir / "seen_prompt.txt").write_text(prompt, encoding="utf-8")

resumed = None
if "--resume" in argv:
    idx = argv.index("--resume")
    if idx + 1 < len(argv):
        resumed = argv[idx + 1]
is_fork = "--fork-session" in argv

if is_fork:
    out_sid = f"{resumed}-claude-fork-{gate}"
elif resumed:
    out_sid = resumed
else:
    out_sid = f"claude-new-{gate}"

print(json.dumps({"type": "system", "subtype": "init", "session_id": out_sid, "model": "mock-model"}), flush=True)
Path("work.txt").write_text(f"claude-fork={is_fork}-gate-{gate}\\n", encoding="utf-8")
subprocess.run(
    [sys.executable, "-m", "agent_relay.cli", "post", run_dir, "--as", "worker", "--at", gate, "READY_FOR_REVIEW"],
    input=f"Claude delivery for gate {gate}\\n",
    text=True,
    check=True,
    stdout=subprocess.DEVNULL,
)
print(
    json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": out_sid,
            "result": f"done {out_sid}",
            "usage": {"input_tokens": 12, "output_tokens": 6},
        }
    ),
    flush=True,
)
"""


def _wait_attempt_done(run: Path, attempt_index: int, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = store.load(run)
        if len(st.get("attempts", [])) > attempt_index:
            att = st["attempts"][attempt_index]
            if (Path(att["attempt_dir"]) / "receipt.json").exists() or att["status"] == "failed_to_start":
                break
        time.sleep(0.05)
    else:
        raise AssertionError(f"Timed out waiting for attempt #{attempt_index}")
    runtime.step(run)
    return store.load(run)


class PartnerAndSessionTest(unittest.TestCase):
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
        (self.repo / "work.txt").write_text("init\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "work.txt")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

        self.mock_codex = self.base / "mock_codex.py"
        self.mock_codex.write_text(MOCK_CODEX, encoding="utf-8")
        self.mock_codex.chmod(0o700)

        self.mock_claude = self.base / "mock_claude.py"
        self.mock_claude.write_text(MOCK_CLAUDE, encoding="utf-8")
        self.mock_claude.chmod(0o700)

        self.src_root = str(Path(__file__).resolve().parents[1] / "src")

    def _run_cli(self, *args: str, stdin_text: str | None = None, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = self.src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["RELAY_HOME"] = str(self.base)
        env.pop("RELAY_ROOT", None)
        env.pop("RELAY_PARTNER_ROOT", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "agent_relay.cli", *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
        )

    # ---------- 1. Capabilities, Validation, Provider CLI ----------

    def test_provider_fork_capabilities_and_validation_errors(self):
        provs = providers.load_providers()
        for name in ("codex", "claude", "deepseek", "glm", "kimi"):
            self.assertTrue(provs[name]["capabilities"]["fork"], f"{name} should support fork")
        for name in ("gemini", "generic", "manual"):
            self.assertFalse(provs[name]["capabilities"]["fork"], f"{name} should not support fork")

        # Custom TOML provider gets default fork=False
        toml_file = self.base / "providers.toml"
        toml_file.write_text('[providers.custom_cli]\ncli = "mytool"\nprotocol = "generic_cli"\n', encoding="utf-8")
        old_pf = os.environ.get("RELAY_PROVIDERS_FILE")
        os.environ["RELAY_PROVIDERS_FILE"] = str(toml_file)
        try:
            custom = providers.get_provider("custom_cli")
            self.assertIn("fork", custom["capabilities"])
            self.assertFalse(custom["capabilities"]["fork"])
        finally:
            if old_pf is None:
                os.environ.pop("RELAY_PROVIDERS_FILE", None)
            else:
                os.environ["RELAY_PROVIDERS_FILE"] = old_pf

        # `relay providers` shows fork in both text and JSON
        res_txt = self._run_cli("providers")
        self.assertEqual(res_txt.returncode, 0, res_txt.stderr)
        self.assertIn("FORK", res_txt.stdout)
        res_json = self._run_cli("providers", "--json")
        self.assertEqual(res_json.returncode, 0, res_json.stderr)
        parsed = json.loads(res_json.stdout)
        self.assertTrue(parsed["codex"]["capabilities"]["fork"])
        self.assertFalse(parsed["gemini"]["capabilities"]["fork"])

        # build_launch_spec validation: mutual exclusion, bad session strings, unsupported providers
        common = dict(
            prompt="hi",
            prompt_file=self.base / "p.md",
            final_file=self.base / "f.md",
            run_dir=self.base,
            cwd=self.repo,
        )
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            providers.build_launch_spec(provider_name="codex", resume_session_id="s1", fork_from_session="s2", **common)
        for bad in ("", "has space", "line\nbreak", "-leading-dash"):
            with self.assertRaises(ValueError):
                providers.build_launch_spec(provider_name="codex", resume_session_id=bad, **common)
            with self.assertRaises(ValueError):
                providers.build_launch_spec(provider_name="codex", fork_from_session=bad, **common)
        with self.assertRaisesRegex(ValueError, "does not support native session fork"):
            providers.build_launch_spec(provider_name="gemini", fork_from_session="gem-1", **common)
        with self.assertRaisesRegex(ValueError, "does not support native session resume"):
            providers.build_launch_spec(provider_name="generic", cmd_override="/bin/true", resume_session_id="g-1", **common)
        with self.assertRaisesRegex(ValueError, "does not support native session fork"):
            providers.build_launch_spec(provider_name="generic", cmd_override="/bin/true", fork_from_session="g-1", **common)

        # CLI `relay init` fast-fails on mutual exclusion, bad prefix, gemini fork, generic resume
        r1 = self._run_cli("init", "--worker", "codex", "--worker-session", "s1", "--fork-session", "s2", stdin_text="brief\n")
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("mutually exclusive", r1.stderr)

        r2 = self._run_cli("init", "--worker", "codex", "--worker-session=-bad", stdin_text="brief\n")
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("must not start with '-'", r2.stderr)

        r3 = self._run_cli("init", "--worker", "gemini", "--fork-session", "gem-sid", stdin_text="brief\n")
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("does not support native session fork", r3.stderr)

        r4 = self._run_cli("init", "--worker", "generic", "--worker-cmd", "/bin/true", "--worker-session", "g-1", stdin_text="brief\n")
        self.assertNotEqual(r4.returncode, 0)
        self.assertIn("does not support native session resume", r4.stderr)

    # ---------- 2. Codex partner_resume & expected == sid guard ----------

    def test_codex_partner_resume_direct_exec_resume_and_sid_mismatch_guard(self):
        # Success case: explicit --worker-session runs `exec resume ... <sid>` and matches expected == sid
        init = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--worker-session", "codex-main-123",
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="continue on main session\n",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        run = Path(init.stdout.strip())
        st0 = store.load(run)
        self.assertEqual(st0["participants"]["worker"]["session_id"], "codex-main-123")
        self.assertEqual(st0["participants"]["worker"]["session_origin"], "partner_resume")
        self.assertIsNotNone(st0.get("config"))

        runtime.step(run)
        st1 = _wait_attempt_done(run, 0)
        self.assertEqual(st1["next"], "reviewer")
        self.assertEqual(st1["participants"]["worker"]["session_id"], "codex-main-123")
        self.assertEqual(st1["attempts"][0]["session_mode"], "resume")
        argv1 = json.loads((Path(st1["attempts"][0]["attempt_dir"]) / "seen_argv.json").read_text(encoding="utf-8"))
        self.assertEqual(argv1[:2], ["exec", "resume"])
        self.assertEqual(argv1[-2], "codex-main-123")
        self.assertIn('sandbox_mode="workspace-write"', argv1)

        # Mismatch case: worker emits a different session ID -> strict expected == sid check rejects & escalates!
        store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="do round 2")
        old_ov = os.environ.get("MOCK_RESUME_SID")
        os.environ["MOCK_RESUME_SID"] = "unexpected-hijacked-sid"
        try:
            runtime.step(run)
            st2 = _wait_attempt_done(run, 1)
        finally:
            if old_ov is None:
                os.environ.pop("MOCK_RESUME_SID", None)
            else:
                os.environ["MOCK_RESUME_SID"] = old_ov
        self.assertEqual(st2["next"], "user")
        self.assertIn("Missing or conflicting session ID", st2.get("issue", ""))
        self.assertIsNone(st2["participants"]["worker"].get("session_id"))

    # ---------- 3. Codex partner_fork (same-sid reject, success -> Turn 2 resume, observe exposure) ----------

    def test_codex_partner_fork_success_switches_to_resume_and_exposes_observe(self):
        init = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--fork-session", "codex-parent-001",
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="forked exploration\n",
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        run = Path(init.stdout.strip())
        st0 = store.load(run)
        self.assertIsNone(st0["participants"]["worker"]["session_id"])
        self.assertEqual(st0["participants"]["worker"]["fork_from_session"], "codex-parent-001")
        self.assertEqual(st0["participants"]["worker"]["session_origin"], "partner_fork")

        # Turn 1: exec fork ... codex-parent-001 <prompt>
        runtime.step(run)
        st1 = _wait_attempt_done(run, 0)
        self.assertEqual(st1["next"], "reviewer")
        self.assertEqual(st1["attempts"][0]["session_mode"], "fork")
        argv1 = json.loads((Path(st1["attempts"][0]["attempt_dir"]) / "seen_argv.json").read_text(encoding="utf-8"))
        self.assertEqual(argv1[:2], ["exec", "fork"])
        self.assertEqual(argv1[-2], "codex-parent-001")
        self.assertIn("--json", argv1)
        self.assertIn("-o", argv1)

        w1 = st1["participants"]["worker"]
        self.assertEqual(w1["session_id"], "codex-parent-001-child-1")
        self.assertIsNone(w1["fork_from_session"])
        self.assertEqual(w1["forked_from_session"], "codex-parent-001")
        self.assertEqual(w1["session_origin"], "partner_fork")

        # Turn 2 after REVISE: switches to `exec resume ... <child_sid>`, keeps session_origin & forked_from_session
        store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="refine forked work")
        runtime.step(run)
        st2 = _wait_attempt_done(run, 1)
        self.assertEqual(st2["next"], "reviewer")
        self.assertEqual(st2["attempts"][1]["session_mode"], "resume")
        argv2 = json.loads((Path(st2["attempts"][1]["attempt_dir"]) / "seen_argv.json").read_text(encoding="utf-8"))
        self.assertEqual(argv2[:2], ["exec", "resume"])
        self.assertEqual(argv2[-2], "codex-parent-001-child-1")

        w2 = st2["participants"]["worker"]
        self.assertEqual(w2["session_id"], "codex-parent-001-child-1")
        self.assertEqual(w2["forked_from_session"], "codex-parent-001")
        self.assertEqual(w2["session_origin"], "partner_fork")

        # Observe exposure (status JSON, text, and ls JSON)
        obs_st = observe.run_status(run)
        self.assertEqual(obs_st["session_origin"], "partner_fork")
        self.assertEqual(obs_st["forked_from_session"], "codex-parent-001")
        self.assertIsNone(obs_st["fork_from_session"])
        obs_txt = observe.format_status(obs_st)
        self.assertIn("origin=partner_fork", obs_txt)
        self.assertIn("forked_from=codex-parent-001", obs_txt)
        obs_ls = observe.list_runs(self.runs, include_all=True)
        match = [x for x in obs_ls["runs"] if x["id"] == run.name][0]
        self.assertEqual(match["session_origin"], "partner_fork")
        self.assertEqual(match["forked_from_session"], "codex-parent-001")

    # ---------- 4. Codex partner_fork failure (same sid & non-zero exit) clears fork_from_session ----------

    def test_codex_partner_fork_rejects_same_sid_and_clears_fork_on_failure(self):
        # Case A: worker returns new_sid == src_sid (in-place parent pollution guard!)
        init_a = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--fork-session", "parent-sid-a",
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="fork same sid test\n",
        )
        run_a = Path(init_a.stdout.strip())
        old_same = os.environ.get("MOCK_SAME_SID")
        os.environ["MOCK_SAME_SID"] = "1"
        try:
            runtime.step(run_a)
            st_a = _wait_attempt_done(run_a, 0)
        finally:
            if old_same is None:
                os.environ.pop("MOCK_SAME_SID", None)
            else:
                os.environ["MOCK_SAME_SID"] = old_same
        self.assertEqual(st_a["next"], "user")
        self.assertIn("Fork failed", st_a.get("issue", ""))
        wa = st_a["participants"]["worker"]
        self.assertIsNone(wa.get("session_id"))
        self.assertIsNone(wa.get("fork_from_session"))
        self.assertEqual(wa.get("last_failed_fork_from"), "parent-sid-a")

        # Case B: Turn 1 exits non-zero -> clears both session_id and fork_from_session
        init_b = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--fork-session", "parent-sid-b",
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="fork fail exit test\n",
        )
        run_b = Path(init_b.stdout.strip())
        old_ec = os.environ.get("MOCK_EXIT_CODE")
        os.environ["MOCK_EXIT_CODE"] = "2"
        try:
            runtime.step(run_b)
            st_b = _wait_attempt_done(run_b, 0)
        finally:
            if old_ec is None:
                os.environ.pop("MOCK_EXIT_CODE", None)
            else:
                os.environ["MOCK_EXIT_CODE"] = old_ec
        self.assertEqual(st_b["next"], "user")
        wb = st_b["participants"]["worker"]
        self.assertIsNone(wb.get("session_id"))
        self.assertIsNone(wb.get("fork_from_session"))
        self.assertEqual(wb.get("last_failed_fork_from"), "parent-sid-b")

    # ---------- 5. Claude / DeepSeek partner_fork ----------

    def test_claude_and_deepseek_partner_fork_flags_turn1_and_turn2(self):
        fake_ds_key = "sk-" + "mockdskey" * 3
        old_key = os.environ.get("DEEPSEEK_API_KEY")
        os.environ["DEEPSEEK_API_KEY"] = fake_ds_key
        try:
            # Verify build_launch_spec for both claude and deepseek
            for prov in ("claude", "deepseek"):
                argv, _, meta = providers.build_launch_spec(
                    provider_name=prov,
                    prompt="fork hello",
                    prompt_file=self.base / "p.md",
                    final_file=self.base / "f.md",
                    run_dir=self.base,
                    cwd=self.repo,
                    fork_from_session="anth-src-77",
                )
                r_idx = argv.index("--resume")
                self.assertEqual(argv[r_idx + 1], "anth-src-77")
                self.assertEqual(argv[r_idx + 2], "--fork-session")
                self.assertTrue(meta["forked"])

            # End-to-end 2-turn runtime test with deepseek worker
            init = self._run_cli(
                "init",
                "--worker", "deepseek",
                "--worker-cmd", str(self.mock_claude),
                "--fork-session", "ds-src-99",
                "--repo", str(self.repo),
                "--worktree",
                "--min-free-gib", "0",
                stdin_text="deepseek fork test\n",
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            run = Path(init.stdout.strip())

            # Turn 1: passes --resume ds-src-99 --fork-session
            runtime.step(run)
            st1 = _wait_attempt_done(run, 0)
            self.assertEqual(st1["next"], "reviewer")
            argv1 = json.loads((Path(st1["attempts"][0]["attempt_dir"]) / "seen_argv.json").read_text(encoding="utf-8"))
            self.assertIn("--fork-session", argv1)
            self.assertEqual(argv1[argv1.index("--resume") + 1], "ds-src-99")
            child_sid = st1["participants"]["worker"]["session_id"]
            self.assertEqual(child_sid, "ds-src-99-claude-fork-1")
            self.assertEqual(st1["participants"]["worker"]["forked_from_session"], "ds-src-99")
            self.assertIsNone(st1["participants"]["worker"]["fork_from_session"])

            # Turn 2: passes ONLY --resume <new_sid> (NO --fork-session!)
            store.post_event(run, actor="reviewer", at=2, kind="REVISE", body="follow up")
            runtime.step(run)
            st2 = _wait_attempt_done(run, 1)
            self.assertEqual(st2["next"], "reviewer")
            argv2 = json.loads((Path(st2["attempts"][1]["attempt_dir"]) / "seen_argv.json").read_text(encoding="utf-8"))
            self.assertNotIn("--fork-session", argv2)
            self.assertEqual(argv2[argv2.index("--resume") + 1], child_sid)
        finally:
            if old_key is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old_key

    # ---------- 6. `relay partner` full state machine ----------

    def test_partner_full_state_machine_and_cli(self):
        root = self.base
        owner = "owner-alpha"

        # Path traversal & collision safety
        p_a = partner.partner_path(root, "a/b")
        p_b = partner.partner_path(root, "a_b")
        p_trav = partner.partner_path(root, "../../etc/passwd")
        self.assertNotEqual(p_a, p_b)
        self.assertTrue(p_trav.is_relative_to(partner.partners_dir(root)))

        # Step 1: Brand-new owner -> new
        d0 = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertEqual(d0["action"], "new")
        self.assertEqual(d0["reason"], "no_partner_session")
        self.assertEqual(d0["pending_backflow"], [])

        # Step 2: Register main session -> idle -> resume
        self._run_cli("partner", "record-launch", owner, "--provider", "codex", "--session-id", "sid-main-1")
        d1 = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertEqual(d1["action"], "resume")
        self.assertEqual(d1["session_id"], "sid-main-1")
        self.assertFalse(d1["busy"])

        # Step 3: Open relay at `reviewer` gate AND `user` gate -> MUST still be busy=True with steer_hint!
        run_open = store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="open gate task",
            worker="codex",
            reviewer="manual",
            participants={"worker": {"provider": "codex", "session_id": "sid-main-1"}, "reviewer": {"provider": "manual"}},
            runtime_config=None,
            repo=self.repo,
            worktree=False,
        )
        # Move to reviewer gate
        store.post_event(run_open, actor="worker", at=1, kind="READY_FOR_REVIEW", body="ready")
        self._run_cli("partner", "record-launch", owner, "--kind", "main", "--relay-run", str(run_open))

        d_rev = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertTrue(d_rev["busy"])
        self.assertEqual(d_rev["busy_reason"], "relay_open_gate")
        self.assertEqual(d_rev["action"], "fork")
        self.assertEqual(d_rev["fork_from_session"], "sid-main-1")
        self.assertIn("relay post", d_rev["steer_hint"])
        self.assertIn("relay steer", d_rev["steer_hint"])

        # Move to user gate (PAUSE) -> still busy=True!
        store.post_event(run_open, actor="user", at=2, kind="PAUSE", body="hold")
        d_usr = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertTrue(d_usr["busy"])
        self.assertEqual(d_usr["busy_reason"], "relay_open_gate")
        self.assertEqual(d_usr["action"], "fork")

        # Gemini fallback when busy -> action="new", reason="provider_no_fork_fallback", still includes steer_hint
        d_gem_busy = json.loads(self._run_cli("partner", "resolve", owner, "--provider", "gemini").stdout)
        self.assertEqual(d_gem_busy["action"], "new")
        self.assertEqual(d_gem_busy["reason"], "provider_no_fork_fallback")
        self.assertTrue(d_gem_busy["busy"])
        self.assertTrue(d_gem_busy["steer_hint"])

        # Step 4: Fork finish + backflow (and reject sid == partner_session_id from fork_sessions)
        self._run_cli(
            "partner", "record-finish", owner,
            "--kind", "fork",
            "--session-id", "sid-main-1",  # equals primary -> must NOT be added to fork_sessions!
        )
        self._run_cli(
            "partner", "record-finish", owner,
            "--kind", "fork",
            "--session-id", "sid-fork-1",
            "--backflow", "Parallel fork validated cache schema.",
        )
        # While still busy -> action="fork" and pending_backflow MUST be []!
        d_still_busy = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertEqual(d_still_busy["action"], "fork")
        self.assertEqual(d_still_busy["pending_backflow"], [])

        # Debate mode ALWAYS forks (and pending_backflow is []); gemini degrades gracefully to new
        d_deb_codex = json.loads(self._run_cli("partner", "resolve", owner, "--mode", "debate").stdout)
        self.assertEqual(d_deb_codex["action"], "fork")
        self.assertEqual(d_deb_codex["reason"], "debate_isolated_r1")
        self.assertEqual(d_deb_codex["pending_backflow"], [])

        d_deb_gem = json.loads(self._run_cli("partner", "resolve", owner, "--mode", "debate", "--provider", "gemini").stdout)
        self.assertEqual(d_deb_gem["action"], "new")
        self.assertEqual(d_deb_gem["reason"], "provider_no_fork_fallback")

        # Non-resumable provider (`generic`) -> provider_no_resume
        d_gen = json.loads(self._run_cli("partner", "resolve", owner, "--provider", "generic").stdout)
        self.assertEqual(d_gen["action"], "new")
        self.assertEqual(d_gen["reason"], "provider_no_resume")

        # Step 5: record-finish mismatch does NOT unlock; closing relay DOES unlock!
        self._run_cli("partner", "record-finish", owner, "--kind", "main", "--relay-run", "wrong-run-id")
        sh_still = json.loads(self._run_cli("partner", "show", owner).stdout)
        self.assertEqual(sh_still["active_relay_run"], str(run_open))

        store.post_event(run_open, actor="user", at=3, kind="STOP", body="done")
        # Now idle -> resume surfaces pending_backflow!
        d_idle = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertEqual(d_idle["action"], "resume")
        self.assertFalse(d_idle["busy"])
        self.assertEqual(len(d_idle["pending_backflow"]), 1)
        self.assertIn("cache schema", d_idle["pending_backflow"][0]["summary"])

        # Debate even when idle STILL forks and suppresses pending_backflow
        d_deb_idle = json.loads(self._run_cli("partner", "resolve", owner, "--mode", "debate").stdout)
        self.assertEqual(d_deb_idle["action"], "fork")
        self.assertEqual(d_deb_idle["pending_backflow"], [])

        # --consume-backflow clears pending_backflow
        self._run_cli("partner", "record-launch", owner, "--kind", "main", "--consume-backflow")
        d_after_consume = json.loads(self._run_cli("partner", "resolve", owner).stdout)
        self.assertEqual(d_after_consume["pending_backflow"], [])

        # Step 6: active_task liveness (JSON status_file, line status_file, live pid, stale grace)
        st_json = self.base / "task1.json"
        self._run_cli(
            "partner", "record-launch", owner,
            "--kind", "main",
            "--task-ref", "job-1",
            "--pid", str(os.getpid()),
            "--status-file", str(st_json),
        )
        self.assertTrue(partner.resolve_partner(root, owner)["busy"])
        st_json.write_text(json.dumps({"status": "finished", "session_id": "sid-main-1"}), encoding="utf-8")
        self.assertFalse(partner.resolve_partner(root, owner)["busy"])

        # Text status_file with backfill on fresh owner
        owner_txt = "owner-task-line"
        st_txt = self.base / "task2.status"
        partner.record_launch(root, owner_txt, kind="main", task_ref="job-2", status_file=str(st_txt))
        self.assertTrue(partner.resolve_partner(root, owner_txt)["busy"])  # within 30s grace
        st_txt.write_text("2026-01-01T00:00:00Z finished exit=0 session=sid-from-line\n", encoding="utf-8")
        res_txt = partner.resolve_partner(root, owner_txt)
        self.assertFalse(res_txt["busy"])
        self.assertEqual(res_txt["session_id"], "sid-from-line")

        # Expired startup grace (no pid, started >30s ago) clears stale lock
        owner_stale = "owner-stale"
        partner.record_launch(root, owner_stale, kind="main", session_id="sid-stale", task_ref="stale-job")
        ppath = partner.partner_path(root, owner_stale)
        raw = json.loads(ppath.read_text(encoding="utf-8"))
        raw["active_task"]["started_at"] = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="seconds")
        ppath.write_text(json.dumps(raw), encoding="utf-8")
        res_stale = partner.resolve_partner(root, owner_stale)
        self.assertFalse(res_stale["busy"])
        self.assertEqual(res_stale["action"], "resume")

        # Step 7: prepare-handoff -> lazy start on new owner
        owner_next = "owner-beta"
        h_rec = json.loads(
            self._run_cli(
                "partner", "prepare-handoff",
                "--old-owner", owner,
                "--new-owner", owner_next,
                "--summary", "Carry over design invariants",
                "--handoff-file", "docs/handoff.md",
            ).stdout
        )
        self.assertIsNone(h_rec["partner_session_id"])
        self.assertEqual(h_rec["previous_partner_session_id"], "sid-main-1")
        self.assertEqual(h_rec["previous_owner_id"], owner)
        self.assertEqual(h_rec["provider"], "codex")

        d_next = json.loads(self._run_cli("partner", "resolve", owner_next).stdout)
        self.assertEqual(d_next["action"], "new_with_handoff")
        self.assertEqual(d_next["inherit_handoff"]["summary"], "Carry over design invariants")

        # Step 8: reset preserves fork_sessions & pending_backflow
        self._run_cli("partner", "record-finish", owner, "--kind", "fork", "--session-id", "sid-fork-2", "--backflow", "keep me")
        rst = json.loads(self._run_cli("partner", "reset", owner).stdout)
        self.assertIsNone(rst["partner_session_id"])
        self.assertEqual(rst["previous_partner_session_id"], "sid-main-1")
        self.assertEqual(rst["fork_sessions"], ["sid-fork-1", "sid-fork-2"])
        self.assertEqual(len(rst["pending_backflow"]), 1)

        # Step 9: list-forks computes global (forks - all_primaries) even with --owner filter!
        # Make sid-fork-2 the primary session of owner_next -> must disappear from owner's list-forks too!
        self._run_cli("partner", "record-launch", owner_next, "--kind", "main", "--session-id", "sid-fork-2", "--consume-handoff")
        lf_all = json.loads(self._run_cli("partner", "list-forks").stdout)
        self.assertEqual(lf_all["forks"], ["sid-fork-1"])
        lf_owner = json.loads(self._run_cli("partner", "list-forks", "--owner", owner).stdout)
        self.assertEqual(lf_owner["forks"], ["sid-fork-1"])
        self.assertNotIn("sid-fork-2", lf_owner["forks"])

    # ---------- 7. `relay init --partner` end-to-end auto-resolve, Turn 1 backfill, close unlock, Partner Context ----------

    def test_init_partner_end_to_end_lifecycle_and_context_injection(self):
        owner_old = "e2e-owner-1"
        owner_new = "e2e-owner-2"

        # Seed old owner and prepare handoff to owner_new
        partner.record_launch(self.base, owner_old, kind="main", provider="codex", session_id="old-primary-sid")
        partner.prepare_handoff(
            self.base,
            old_owner=owner_old,
            new_owner=owner_new,
            summary="Inherit benchmark setup from old owner",
            handoff_file="notes/handoff.md",
        )

        # Run 1 on owner_new: auto-resolves new_with_handoff, injects Partner Context on Turn 1, backfills primary sid
        init1 = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--partner", owner_new,
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="first task after handoff\n",
        )
        self.assertEqual(init1.returncode, 0, init1.stderr)
        run1 = Path(init1.stdout.strip())
        st1_0 = store.load(run1)
        self.assertEqual(st1_0["partner"]["action"], "new_with_handoff")
        self.assertEqual(st1_0["partner"]["kind"], "main")
        # Handoff already consumed in partner store
        self.assertIsNone(partner.show_partner(self.base, owner_new)["inherit_handoff"])

        old_new_sid = os.environ.get("MOCK_NEW_SID")
        os.environ["MOCK_NEW_SID"] = "e2e-primary-1"
        try:
            runtime.step(run1)
            st1_1 = _wait_attempt_done(run1, 0)
        finally:
            if old_new_sid is None:
                os.environ.pop("MOCK_NEW_SID", None)
            else:
                os.environ["MOCK_NEW_SID"] = old_new_sid

        self.assertEqual(st1_1["next"], "reviewer")
        self.assertEqual(st1_1["participants"]["worker"]["session_id"], "e2e-primary-1")
        self.assertEqual(st1_1["participants"]["worker"]["session_origin"], "relay_new")
        prompt1 = (Path(st1_1["attempts"][0]["attempt_dir"]) / "seen_prompt.txt").read_text(encoding="utf-8")
        self.assertIn("## Partner Context", prompt1)
        self.assertIn("Inherit benchmark setup from old owner", prompt1)

        # Partner store automatically backfilled partner_session_id and remains locked while run1 is open at reviewer gate!
        p_mid = partner.show_partner(self.base, owner_new)
        self.assertEqual(p_mid["partner_session_id"], "e2e-primary-1")
        self.assertTrue(p_mid["busy"])
        self.assertEqual(p_mid["busy_reason"], "relay_open_gate")

        # Run 2 while Run 1 is STILL open: auto-resolves `fork`!
        init2 = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--partner", owner_new,
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="parallel forked task\n",
        )
        self.assertEqual(init2.returncode, 0, init2.stderr)
        run2 = Path(init2.stdout.strip())
        st2_0 = store.load(run2)
        self.assertEqual(st2_0["partner"]["action"], "fork")
        self.assertEqual(st2_0["partner"]["kind"], "fork")
        self.assertEqual(st2_0["participants"]["worker"]["fork_from_session"], "e2e-primary-1")

        runtime.step(run2)
        st2_1 = _wait_attempt_done(run2, 0)
        fork_sid = st2_1["participants"]["worker"]["session_id"]
        self.assertEqual(fork_sid, "e2e-primary-1-child-1")
        self.assertIn(fork_sid, partner.show_partner(self.base, owner_new)["fork_sessions"])

        # Close Run 2 (ACCEPT) and add backflow note
        store.post_event(run2, actor="reviewer", at=2, kind="ACCEPT", body="fork accepted")
        partner.record_finish(self.base, owner_new, kind="fork", session_id=fork_sid, backflow="Fork proved option B is faster")
        # Run 1 is STILL open -> active_relay_run must STILL point to run1!
        self.assertEqual(partner.show_partner(self.base, owner_new)["active_relay_run"], str(run1.resolve()))

        # Close Run 1 (ACCEPT) -> auto-unlocks active_relay_run!
        store.post_event(run1, actor="reviewer", at=2, kind="ACCEPT", body="main accepted")
        p_free = partner.show_partner(self.base, owner_new)
        self.assertIsNone(p_free["active_relay_run"])
        self.assertFalse(p_free["busy"])

        # Run 3 on idle owner_new: auto-resolves `resume` with backflow injected into Turn 1 prompt!
        init3 = self._run_cli(
            "init",
            "--worker", "codex",
            "--worker-cmd", str(self.mock_codex),
            "--partner", owner_new,
            "--repo", str(self.repo),
            "--worktree",
            "--min-free-gib", "0",
            stdin_text="next main task\n",
        )
        self.assertEqual(init3.returncode, 0, init3.stderr)
        run3 = Path(init3.stdout.strip())
        st3_0 = store.load(run3)
        self.assertEqual(st3_0["partner"]["action"], "resume")
        self.assertEqual(st3_0["participants"]["worker"]["session_id"], "e2e-primary-1")
        # Pending backflow was consumed on launch
        self.assertEqual(partner.show_partner(self.base, owner_new)["pending_backflow"], [])

        runtime.step(run3)
        st3_1 = _wait_attempt_done(run3, 0)
        self.assertEqual(st3_1["next"], "reviewer")
        prompt3 = (Path(st3_1["attempts"][0]["attempt_dir"]) / "seen_prompt.txt").read_text(encoding="utf-8")
        self.assertIn("## Partner Context", prompt3)
        self.assertIn("Fork proved option B is faster", prompt3)

        # Cancel Run 3 with STOP -> auto-unlocks partner store
        store.cancel_run(run3, action="STOP", hard_kill=False)
        self.assertIsNone(partner.show_partner(self.base, owner_new)["active_relay_run"])

    # ---------- 8. Sanitization audit passes ----------

    def test_sanitization_script_passes_cleanly(self):
        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / "check_sanitization.py"), "--repo-root", str(repo_root)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Sanitization audit passed", proc.stdout)
