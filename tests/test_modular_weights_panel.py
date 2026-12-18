"""Comprehensive tests for modular roles, benchmark weights, panel arbitration, pipeline dual modes, and stream fixes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_relay import checkpoint, config, observe, panel, partner, pipeline, providers, roles, store, weights

REPO_ROOT = Path(__file__).resolve().parents[1]

MOCK_PIPELINE_EXECUTOR = """#!/usr/bin/env python3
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

sid = "exec-sess-new"
if len(argv) >= 2 and argv[0] == "exec" and argv[1] == "resume":
    sid = argv[-2]

print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)

# Simulate Codex WS->HTTPS transient reconnect error that recovers before turn.completed!
print(json.dumps({"type": "error", "message": "Reconnecting... 3/5"}), flush=True)

# If in_session_subagent mode requested, emit collab spawn_agent event + child rollout in CODEX_HOME/sessions
if os.environ.get("MOCK_EMIT_SUBAGENT") == "1":
    child_id = "subagent-child-007"
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        rdir = Path(codex_home) / "sessions" / "2026" / "12" / "15"
        rdir.mkdir(parents=True, exist_ok=True)
        rfile = rdir / f"rollout-2026-12-15-{child_id}.jsonl"
        rfile.write_text(
            json.dumps({
                "type": "session_meta",
                "payload": {
                    "source": {
                        "subagent": {
                            "thread_spawn": {
                                "agent_path": "/root/worker_impl",
                                "agent_nickname": "worker_impl",
                            }
                        }
                    }
                },
            }) + "\\n" + json.dumps({
                "type": "turn_context",
                "payload": {
                    "model": os.environ.get("MOCK_SUBAGENT_MODEL", "gpt-5-codex"),
                    "effort": os.environ.get("MOCK_SUBAGENT_EFFORT", "xhigh"),
                },
            }) + "\\n",
            encoding="utf-8",
        )
    print(json.dumps({
        "type": "item.completed",
        "item": {
            "id": "call-sub-1",
            "type": "collab_tool_call",
            "tool": "spawn_agent",
            "status": "completed",
            "receiver_thread_ids": [child_id],
        },
    }), flush=True)

target = Path("feature.py")
if int(gate) == 1 and os.environ.get("MOCK_FIRST_NEEDS_REVISE") == "1":
    target.write_text("VALUE = 1\\n", encoding="utf-8")
    summary = "Initial draft delivered (needs polish)."
else:
    target.write_text("VALUE = 42\\n", encoding="utf-8")
    summary = "Implemented VALUE = 42 per locked spec."

subprocess.run(
    [sys.executable, "-m", "agent_relay.cli", "post", run_dir, "--as", "worker", "--at", gate, "READY_FOR_REVIEW"],
    input=summary + "\\n",
    text=True,
    check=True,
    stdout=subprocess.DEVNULL,
)
final_file.write_text(summary + "\\n", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 20}}), flush=True)
"""

MOCK_PIPELINE_REVIEWER = """#!/usr/bin/env python3
from pathlib import Path
import json, os, sys

final_file = Path(os.environ["RELAY_FINAL_FILE"])
prompt = Path(os.environ["RELAY_PROMPT_FILE"]).read_text(encoding="utf-8")
(final_file.parent / "review_prompt.txt").write_text(prompt, encoding="utf-8")

if "+VALUE = 42" in prompt:
    payload = {
        "verdict": "ACCEPT",
        "summary": "Verified VALUE = 42 and checks pass.",
        "findings": [],
    }
else:
    payload = {
        "verdict": "REVISE",
        "summary": "VALUE must be 42 according to locked spec.",
        "findings": [
            {"severity": "blocking", "file": "feature.py", "detail": "Expected VALUE = 42."}
        ],
    }

text = json.dumps(payload, ensure_ascii=False)
final_file.write_text(text + "\\n", encoding="utf-8")
print(json.dumps({"type": "system", "subtype": "init", "session_id": "rev-sess-1"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "rev-sess-1", "result": text}), flush=True)
"""


def _r1_payload(
    *,
    approach_id: str,
    summary: str,
    plan: list[str],
    files: list[str] | None = None,
    invariants: list[str] | None = None,
    risks: list[str] | None = None,
    evidence: list[dict] | None = None,
    verify_cmd: str = "python3 -c 'import feature; assert feature.VALUE == 42'",
    confidence: float = 0.85,
) -> dict:
    return {
        "approach_id": approach_id,
        "stance_summary": summary,
        "recommended_plan": plan,
        "files_to_change": files or ["feature.py"],
        "invariants": invariants or ["feature.VALUE == 42"],
        "risks": risks or [],
        "evidence": evidence or [],
        "proposed_verify_cmd": verify_cmd,
        "confidence": confidence,
    }


class ModularWeightsPanelPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(config.temp_dir()))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state_root = self.base / "relay_home"
        self.state_root.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        checkpoint.git(self.repo, "init", "-q", "-b", "main")
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        (self.repo / "feature.py").write_text("VALUE = 0\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "feature.py")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

        self.mock_exec = self.base / "mock_exec.py"
        self.mock_exec.write_text(MOCK_PIPELINE_EXECUTOR, encoding="utf-8")
        self.mock_exec.chmod(0o700)

        self.mock_rev = self.base / "mock_rev.py"
        self.mock_rev.write_text(MOCK_PIPELINE_REVIEWER, encoding="utf-8")
        self.mock_rev.chmod(0o700)

        self.src_root = str(REPO_ROOT / "src")

    def _run_cli(self, *args: str, stdin_text: str | None = None, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = self.src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["RELAY_HOME"] = str(self.state_root)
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

    # ---------- 1. providers.py: Codex transient reconnect recovery, effort translation, subagent rollout & observe ----------

    def test_inspect_stream_codex_transient_reconnect_recovery_vs_fatal_errors(self):
        # Case A: Transient Reconnecting... error followed by turn.completed -> NOT an error, captured in warnings
        recovered = self.base / "codex_recovered.jsonl"
        recovered.write_text(
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-ok"}),
                json.dumps({"type": "error", "message": "Reconnecting... 1/5"}),
                json.dumps({"type": "error", "message": "Reconnecting... 3/5"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Recovered cleanly"}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
            ]) + "\n",
            encoding="utf-8",
        )
        info_ok = providers.inspect_stream("codex_jsonl", recovered)
        self.assertFalse(info_ok["is_error"])
        self.assertIsNone(info_ok["error_message"])
        self.assertEqual(info_ok["warnings"], ["Reconnecting... 1/5", "Reconnecting... 3/5"])
        self.assertEqual(info_ok["session_id"], "thr-ok")
        self.assertEqual(info_ok["final_text"], "Recovered cleanly")

        # Case B: Transient error WITHOUT turn.completed -> fatal is_error=True
        dropped = self.base / "codex_dropped.jsonl"
        dropped.write_text(
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-drop"}),
                json.dumps({"type": "error", "message": "Reconnecting... 5/5"}),
            ]) + "\n",
            encoding="utf-8",
        )
        info_drop = providers.inspect_stream("codex_jsonl", dropped)
        self.assertTrue(info_drop["is_error"])
        self.assertEqual(info_drop["error_message"], "Reconnecting... 5/5")
        self.assertEqual(info_drop["warnings"], ["Reconnecting... 5/5"])

        # Case C: Explicit turn.failed is ALWAYS fatal
        failed = self.base / "codex_failed.jsonl"
        failed.write_text(
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-fail"}),
                json.dumps({"type": "turn.failed", "error": {"message": "Context window exceeded"}}),
                json.dumps({"type": "turn.completed"}),
            ]) + "\n",
            encoding="utf-8",
        )
        info_fail = providers.inspect_stream("codex_jsonl", failed)
        self.assertTrue(info_fail["is_error"])
        self.assertIn("Context window exceeded", info_fail["error_message"])

    def test_unified_effort_translation_launch_spec_and_extract_json(self):
        # Codex: max -> xhigh
        c_args, c_meta = providers.translate_effort("codex", "max")
        self.assertEqual(c_args, ["-c", 'model_reasoning_effort="xhigh"'])
        self.assertEqual(c_meta["effective_effort"], "xhigh")
        self.assertFalse(c_meta["effort_ignored"])

        # Claude / DeepSeek / GLM / Kimi: xhigh -> max
        for prov in ("claude", "deepseek", "glm", "kimi"):
            a_args, a_meta = providers.translate_effort(prov, "xhigh")
            self.assertEqual(a_args, ["--effort", "max"])
            self.assertEqual(a_meta["effective_effort"], "max")
            self.assertFalse(a_meta["effort_ignored"])

        # Gemini: ignored & recorded
        g_args, g_meta = providers.translate_effort("gemini", "high")
        self.assertEqual(g_args, [])
        self.assertTrue(g_meta["effort_ignored"])
        self.assertIsNone(g_meta["effective_effort"])

        # Generic: passed via RELAY_EFFORT
        gen_args, gen_meta = providers.translate_effort("generic", "medium")
        self.assertEqual(gen_args, [])
        self.assertEqual(gen_meta["effective_effort"], "medium")
        self.assertFalse(gen_meta["effort_ignored"])

        schema_file = self.base / "schema.json"
        schema_file.write_text('{"type":"object"}\n', encoding="utf-8")
        argv_c, env_c, meta_c = providers.build_launch_spec(
            provider_name="codex",
            prompt="hello",
            prompt_file=self.base / "p.md",
            final_file=self.base / "f.md",
            run_dir=self.base,
            cwd=self.repo,
            effort="max",
            output_schema=schema_file,
        )
        self.assertIn('model_reasoning_effort="xhigh"', argv_c)
        self.assertIn("--output-schema", argv_c)
        self.assertEqual(env_c["RELAY_EFFORT"], "xhigh")
        self.assertEqual(meta_c["effective_effort"], "xhigh")

        _, env_gen, _ = providers.build_launch_spec(
            provider_name="generic",
            prompt="hello",
            prompt_file=self.base / "p.md",
            final_file=self.base / "f.md",
            run_dir=self.base,
            cwd=self.repo,
            cmd_override="/bin/true",
            effort="high",
        )
        self.assertEqual(env_gen["RELAY_EFFORT"], "high")

        # CLI `relay init --worker-effort`
        init_res = self._run_cli(
            "init", "--worker", "codex", "--worker-effort", "xhigh",
            "--worker-cwd", str(self.repo),
            stdin_text="check worker effort\n",
        )
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        run_dir = Path(init_res.stdout.strip())
        st = store.load(run_dir)
        self.assertEqual(st["participants"]["worker"]["effort"], "xhigh")
        self.assertEqual(st["config"]["effort"], "xhigh")

        # extract_json_object: prose-wrapped & fenced
        prose = 'Here is the result:\n```json\n{"verdict": "ACCEPT", "summary": "ok", "findings": []}\n```\nDone.'
        extracted = providers.extract_json_object(prose, required_fields=("verdict", "summary", "findings"))
        self.assertEqual(extracted["verdict"], "ACCEPT")

    def test_subagent_rollout_backfill_and_observe_status_rendering(self):
        codex_home = self.base / "codex_home"
        roll_dir = codex_home / "sessions" / "2026" / "12" / "15"
        roll_dir.mkdir(parents=True)
        child_id = "child-abc-123"
        (roll_dir / f"rollout-2026-12-15-{child_id}.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "type": "session_meta",
                    "payload": {
                        "source": {
                            "subagent": {
                                "thread_spawn": {
                                    "agent_path": "/root/coder_subagent",
                                    "agent_nickname": "coder_subagent",
                                }
                            }
                        }
                    },
                }),
                json.dumps({
                    "type": "turn_context",
                    "payload": {"model": "gpt-5-codex", "effort": "xhigh"},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        ev_file = self.base / "sub_events.jsonl"
        ev_file.write_text(
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "parent-1"}),
                json.dumps({
                    "type": "item.completed",
                    "item": {
                        "id": "itm-1",
                        "type": "collab_tool_call",
                        "tool": "spawn_agent",
                        "status": "completed",
                        "receiver_thread_ids": [child_id],
                    },
                }),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
            ]) + "\n",
            encoding="utf-8",
        )
        old_ch = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(codex_home)
        try:
            calls = providers.inspect_subagent_delegations(ev_file)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["model"], "gpt-5-codex")
            self.assertEqual(calls[0]["reasoning_effort"], "xhigh")
            self.assertEqual(calls[0]["agent_path"], "/root/coder_subagent")

            ver = providers.verify_subagent_delegation(calls, expected_model="gpt-5-codex", expected_effort="xhigh")
            self.assertTrue(ver["verified"])
            self.assertEqual(ver["observed_count"], 1)

            parsed = observe.parse_events(ev_file, use_cache=False)
            self.assertEqual(len(parsed["subagent_calls"]), 1)
            rendered = observe.format_status({
                "id": "r1",
                "run": "/tmp/r1",
                "next": "reviewer",
                "revision": 2,
                "last_actor": "worker",
                "last_kind": "READY_FOR_REVIEW",
                "used": 0,
                "limit": 3,
                "worker": "codex",
                "reviewer": "manual",
                "brief": "test",
                "stream": parsed,
            })
            self.assertIn("Subagents: 1 call(s) (gpt-5-codex/xhigh[completed])", rendered)
        finally:
            if old_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_ch

    # ---------- 2. partner.py: multi-slot backward compatibility ----------

    def test_partner_slots_backward_compat_handoff_all_slots_and_global_list_forks(self):
        root = self.state_root
        owner = "owner-slot-test"

        # Default slot uses legacy filename <safe_owner>.json; named slot uses <safe_owner>__<safe_slot>.json
        p_def = partner.partner_path(root, owner)
        p_named = partner.partner_path(root, owner, slot="analysis.lead")
        self.assertEqual(p_def.name, f"{partner.safe_owner_id(owner)}.json")
        self.assertIn("__", p_named.name)
        self.assertNotEqual(p_def, p_named)

        # Record launches across default & named slots via CLI
        r1 = self._run_cli("partner", "record-launch", owner, "--provider", "codex", "--session-id", "sid-default-main")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._run_cli(
            "partner", "record-launch", owner, "--slot", "analysis.lead",
            "--provider", "codex", "--session-id", "sid-lead-main",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        r3 = self._run_cli(
            "partner", "record-finish", owner, "--slot", "analysis.lead",
            "--kind", "fork", "--session-id", "sid-fork-disposable",
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        r4 = self._run_cli(
            "partner", "record-finish", owner, "--slot", "analysis.lead",
            "--kind", "fork", "--session-id", "sid-promoted-elsewhere",
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        # Promote sid-promoted-elsewhere as another owner's primary in a different slot -> must be excluded from list-forks!
        self._run_cli(
            "partner", "record-launch", "other-owner", "--slot", "review.lead",
            "--provider", "claude", "--session-id", "sid-promoted-elsewhere",
        )

        forks_res = json.loads(self._run_cli("partner", "list-forks").stdout)
        self.assertEqual(forks_res["forks"], ["sid-fork-disposable"])
        self.assertNotIn("sid-promoted-elsewhere", forks_res["forks"])

        # prepare-handoff --all-slots propagates to every slot of owner
        hand = json.loads(
            self._run_cli(
                "partner", "prepare-handoff",
                "--old-owner", owner, "--new-owner", "owner-next",
                "--all-slots", "--summary", "Migrate all slots",
            ).stdout
        )
        self.assertTrue(hand["all_slots"])
        self.assertEqual(sorted(hand["slots"]), ["analysis.lead", "default"])
        d_def = partner.resolve_partner(root, "owner-next", slot="default")
        d_lead = partner.resolve_partner(root, "owner-next", slot="analysis.lead")
        self.assertEqual(d_def["action"], "new_with_handoff")
        self.assertEqual(d_lead["action"], "new_with_handoff")
        self.assertEqual(d_lead["inherit_handoff"]["from_session_id"], "sid-lead-main")

    # ---------- 3. roles.py & weights.py: hot-swap, 6 categories, dynamic Lead reversal, unranked, update ----------

    def test_roles_dot_overrides_and_weights_six_categories_lead_reversal_and_update(self):
        example_roles = REPO_ROOT / "configs" / "roles.example.toml"
        example_bench = REPO_ROOT / "configs" / "benchmarks.example.toml"

        # Dot-attribute hot-swap including .authority and in_session_subagent fields
        prof = roles.load_profile(
            example_roles,
            overrides=[
                "analysis.challenger=gemini:gemini-2.5-pro:high:0.45",
                "analysis.challenger.authority=lead",
                "analysis.lead.authority=co_analyst",
                "execution.worker.dispatch_mode=in_session_subagent",
                "execution.worker.delegate_model=gpt-5-codex",
                "execution.worker.delegate_effort=xhigh",
                "execution.worker.delegate_fork_context=false",
                "execution.worker.partner_slot=analysis.lead",
            ],
        )
        self.assertEqual(prof.lead_analyst.role_id, "analysis.challenger")
        self.assertEqual(prof.executor.dispatch_mode, "in_session_subagent")
        self.assertEqual(prof.executor.delegate_model, "gpt-5-codex")
        self.assertEqual(prof.executor.delegate_effort, "xhigh")
        self.assertFalse(prof.executor.delegate_fork_context)
        self.assertEqual(prof.executor.partner_slot, "analysis.lead")
        self.assertAlmostEqual(sum(prof.normalized_weights().values()), 1.0, places=6)
        self.assertIn("in_session_subagent", roles.format_roles_table(prof))

        # Test all 6 categories + comma combination + bounds [0.15, 0.80] + sum == 1.0
        analysts_two = [
            roles.RoleSpec(role_id="a.codex", stage="analysis", provider="codex", model="gpt-5-codex"),
            roles.RoleSpec(role_id="a.claude", stage="analysis", provider="claude", model="claude-sonnet-4-5"),
        ]
        for cat in (*weights.BENCHMARK_CATEGORIES, "writing,long_context"):
            rec = weights.recommend_weights(analysts_two, focus=cat, benchmarks_path=example_bench)
            ws = [item["weight"] for item in rec["analysts"]]
            self.assertAlmostEqual(sum(ws), 1.0, places=4)
            for w in ws:
                self.assertGreaterEqual(w, 0.15 - 1e-4)
                self.assertLessEqual(w, 0.80 + 1e-4)

        # Dynamic Lead reversal: coding -> gpt-5-codex leads; writing -> claude-sonnet-4-5 leads
        rec_coding = weights.recommend_weights(analysts_two, focus="coding", benchmarks_path=example_bench)
        rec_writing = weights.recommend_weights(analysts_two, focus="writing", benchmarks_path=example_bench)
        self.assertEqual(rec_coding["lead_role_id"], "a.codex")
        self.assertEqual(rec_writing["lead_role_id"], "a.claude")

        # Dynamic Lead reversal with Gemini: coding -> gpt-5-codex; long_context & multimodal -> gemini-2.5-pro
        analysts_gem = [
            roles.RoleSpec(role_id="a.codex", stage="analysis", provider="codex", model="gpt-5-codex"),
            roles.RoleSpec(role_id="a.gemini", stage="analysis", provider="gemini", model="gemini-2.5-pro"),
        ]
        self.assertEqual(
            weights.recommend_weights(analysts_gem, focus="coding", benchmarks_path=example_bench)["lead_role_id"],
            "a.codex",
        )
        self.assertEqual(
            weights.recommend_weights(analysts_gem, focus="long_context", benchmarks_path=example_bench)["lead_role_id"],
            "a.gemini",
        )
        self.assertEqual(
            weights.recommend_weights(analysts_gem, focus="multimodal", benchmarks_path=example_bench)["lead_role_id"],
            "a.gemini",
        )

        # Unranked model honestly flagged and safely bounded
        analysts_unranked = [
            roles.RoleSpec(role_id="a.codex", stage="analysis", provider="codex", model="gpt-5-codex"),
            roles.RoleSpec(role_id="a.custom", stage="analysis", provider="host", model="mystery-local-model"),
        ]
        rec_unr = weights.recommend_weights(analysts_unranked, focus="coding", benchmarks_path=example_bench)
        self.assertEqual(rec_unr["unranked_roles"], ["a.custom"])
        self.assertEqual(rec_unr["lead_role_id"], "a.codex")
        custom_entry = next(x for x in rec_unr["analysts"] if x["role_id"] == "a.custom")
        self.assertEqual(custom_entry["status"], "unranked")
        self.assertGreaterEqual(custom_entry["weight"], 0.15)

        # Returned overrides feed directly into WorkflowProfile.apply_overrides
        base_prof = roles.load_profile(example_roles)
        rec_prof = weights.recommend_weights(base_prof.analysts, focus="writing", benchmarks_path=example_bench)
        updated_prof = base_prof.apply_overrides(rec_prof["overrides"])
        self.assertEqual(updated_prof.lead_analyst.role_id, "analysis.challenger")  # claude-opus-4-5 leads on writing!

        # CLI `relay roles show --focus writing --json` & `relay weights update`
        rs_cli = self._run_cli("roles", "show", "--profile", str(example_roles), "--focus", "writing", "--json")
        self.assertEqual(rs_cli.returncode, 0, rs_cli.stderr)
        rs_json = json.loads(rs_cli.stdout)
        self.assertEqual(rs_json["lead_analyst"], "analysis.challenger")
        self.assertEqual(rs_json["weight_recommendation"]["focus"], "writing")

        upd_json = self.base / "new_scores.json"
        upd_json.write_text(
            json.dumps({
                "meta": {"snapshot_date": "2026-12-15"},
                "models": {
                    "nova-test-model": {
                        "provider": "generic",
                        "overall": 96.0,
                        "coding": 97.0,
                        "reasoning": 96.0,
                        "long_context": 92.0,
                        "writing": 91.0,
                        "multimodal": 90.0,
                    }
                },
            }),
            encoding="utf-8",
        )
        out_toml = self.base / "updated_benchmarks.toml"
        upd_cli = self._run_cli(
            "weights", "update", "--from-json", str(upd_json), "--output", str(out_toml), "--base", str(example_bench)
        )
        self.assertEqual(upd_cli.returncode, 0, upd_cli.stderr)
        upd_res = json.loads(upd_cli.stdout)
        self.assertIn("nova-test-model", upd_res["added_models"])
        loaded_new = weights.load_benchmarks(out_toml)
        self.assertIn("nova-test-model", loaded_new["models"])
        self.assertEqual(loaded_new["models"]["nova-test-model"]["coding"], 97.0)

    # ---------- 4. panel.py: 2-party subjective, 3-party hard-evidence R2 challenge, escalation & spec lock ----------

    def test_panel_tiered_arbitration_2party_and_3party_with_focus_and_r2(self):
        example_roles = REPO_ROOT / "configs" / "roles.example.toml"

        # Part A: 2-party pure subjective disagreement -> weighted Lead wins immediately with dissent preserved
        two_prof = roles.WorkflowProfile(
            name="two_party",
            analysts=[
                roles.RoleSpec(role_id="a.host", stage="analysis", provider="host", model="claude-sonnet-4-5", weight=0.35, authority="co_analyst"),
                roles.RoleSpec(role_id="a.lead", stage="analysis", provider="codex", model="gpt-5-codex", weight=0.65, authority="lead"),
            ],
            executor=roles.RoleSpec(role_id="exec.w", stage="execution", provider="codex", model="gpt-5-codex", sandbox="workspace-write"),
            reviewer=roles.RoleSpec(role_id="rev.r", stage="review", provider="manual"),
        )
        p1 = panel.init_panel(
            self.state_root, brief="Choose design", repo=self.repo, profile=two_prof, focus="coding", panel_id="p-subj"
        )
        self.assertEqual(p1["focus"], "coding")
        self.assertEqual(p1["weight_recommendation"]["lead_role_id"], "a.lead")

        panel.submit_r1(
            self.state_root, "p-subj", role_id="a.lead",
            payload=_r1_payload(approach_id="approach_a", summary="Lead prefers A", plan=["Step A"]),
        )
        panel.submit_r1(
            self.state_root, "p-subj", role_id="a.host",
            payload=_r1_payload(
                approach_id="approach_b",
                summary="Host prefers B",
                plan=["Step B"],
                risks=["Watch out for edge case X"],
                evidence=[{"claim": "Feels cleaner", "type": "inference", "ref": "", "verified": False}],
            ),
        )
        arb1 = panel.arbitrate(self.state_root, "p-subj")
        self.assertEqual(arb1["status"], "ready_to_lock")
        self.assertEqual(arb1["decision"], "weighted_lead_wins")
        self.assertEqual(arb1["adopted_approach"], "approach_a")
        self.assertEqual(len(arb1["minority_dissent"]), 1)
        self.assertIn("edge case X", arb1["risks"][0])

        # Part B: 3-party with verified hard evidence from minority -> triggers R2 challenge -> deadlock -> resolve-escalation -> lock-spec
        p2 = panel.init_panel(
            self.state_root,
            brief="Fix feature.py safely",
            repo=self.repo,
            owner_id="owner-p2",
            profile=example_roles,
            focus="coding",
            panel_id="p-hard",
        )
        self.assertEqual(p2["weight_recommendation"]["lead_role_id"], "analysis.lead")
        panel.submit_r1(
            self.state_root, "p-hard", role_id="analysis.lead",
            payload=_r1_payload(approach_id="plan_a", summary="Lead plan A", plan=["Set VALUE=42"]),
        )
        panel.submit_r1(
            self.state_root, "p-hard", role_id="analysis.host",
            payload=_r1_payload(approach_id="plan_a", summary="Host concurs A", plan=["Set VALUE=42"]),
        )
        panel.submit_r1(
            self.state_root, "p-hard", role_id="analysis.challenger", checked_by="auditor",
            payload=_r1_payload(
                approach_id="plan_b",
                summary="Challenger cites failing invariant",
                plan=["Set VALUE=42 with guard"],
                evidence=[{
                    "claim": "feature.py initializes VALUE=0",
                    "type": "code_line",
                    "ref": "feature.py:1",
                    "verified": True,
                }],
            ),
        )
        arb2 = panel.arbitrate(self.state_root, "p-hard")
        self.assertEqual(arb2["status"], "r2_challenge_required")
        self.assertEqual(len(arb2["challenger_hard_evidence"]), 1)

        # Lead refutes with counter-evidence -> escalates deadlock to user
        arb2_r2 = panel.challenge_r2(
            self.state_root,
            "p-hard", checked_by="auditor",
            response_payload={
                "resolution": "refute_with_evidence",
                "updated_plan": [],
                "updated_invariants": [],
                "counter_evidence": [{
                    "claim": "Direct assignment suffices",
                    "type": "test_output",
                    "ref": "pytest -q -> 1 passed",
                    "verified": True,
                }],
                "rationale": "Counter-evidence conflicts with challenger.",
            },
        )
        self.assertEqual(arb2_r2["status"], "escalate_to_user")
        self.assertEqual(arb2_r2["decision"], "r2_hard_evidence_deadlock")

        # User resolves escalation -> lock-spec embeds SHA-256 digest & detects tampering
        res_esc = panel.resolve_escalation(self.state_root, "p-hard", choice="challenger", note="Adopt challenger guard")
        self.assertEqual(res_esc["status"], "ready_to_lock")
        self.assertEqual(res_esc["adopted_approach"], "plan_b")

        locked = panel.lock_spec(self.state_root, "p-hard")
        self.assertEqual(locked["status"], "spec_locked")
        self.assertEqual(len(locked["spec_digest"]), 64)
        _, spec_data, spec_md = panel.verify_locked_spec(self.state_root, "p-hard")
        self.assertIn(locked["spec_digest"], spec_md)

        # Verify backflow written to bound non-host analyst slots
        lead_rec = partner.show_partner(self.state_root, "owner-p2", slot="analysis.lead")
        self.assertTrue(len(lead_rec["pending_backflow"]) >= 1)

        # Tamper detection on spec.json
        spec_json_p = Path(locked["spec_json"])
        orig_txt = spec_json_p.read_text(encoding="utf-8")
        tampered = json.loads(orig_txt)
        tampered["adopted_approach"] = "tampered"
        spec_json_p.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Spec digest mismatch"):
            panel.verify_locked_spec(self.state_root, "p-hard")
        spec_json_p.write_text(orig_txt, encoding="utf-8")

    # ---------- 5. pipeline.py: separate_session (REVISE -> ACCEPT -> land --clean + steering guard) ----------

    def test_pipeline_separate_session_revise_loop_verify_and_auto_land(self):
        prof = roles.WorkflowProfile(
            name="sep_e2e",
            analysts=[
                roles.RoleSpec(role_id="a.host", stage="analysis", provider="host", model="claude-sonnet-4-5", weight=0.4, authority="co_analyst"),
                roles.RoleSpec(role_id="a.lead", stage="analysis", provider="codex", model="gpt-5-codex", weight=0.6, authority="lead"),
            ],
            executor=roles.RoleSpec(
                role_id="execution.worker",
                stage="execution",
                provider="codex",
                model="gpt-5-codex",
                effort="xhigh",
                dispatch_mode="separate_session",
                sandbox="workspace-write",
                cmd=str(self.mock_exec),
                env={"MOCK_FIRST_NEEDS_REVISE": "1"},
                timeout_sec=120,
            ),
            reviewer=roles.RoleSpec(
                role_id="review.lead",
                stage="review",
                provider="claude",
                model="claude-sonnet-4-5",
                effort="high",
                sandbox="safe",
                cmd=str(self.mock_rev),
                timeout_sec=120,
            ),
            execution_backend=roles.ExecutionBackendConfig(
                verify_policy="ask",
                verify_cmd="python3 -c 'import feature; assert feature.VALUE in (1, 42)'",
                sandbox="workspace-write",
                limit=3,
                min_free_gib=0.0,
            ),
        )
        panel.init_panel(
            self.state_root,
            brief="Set VALUE = 42 in feature.py",
            repo=self.repo,
            owner_id="owner-sep",
            profile=prof,
            panel_id="p-sep",
        )
        r1 = _r1_payload(
            approach_id="set_42",
            summary="Set VALUE = 42",
            plan=["Update feature.py so VALUE = 42"],
            verify_cmd="python3 -c 'import feature; assert feature.VALUE in (1, 42)'",
        )
        panel.submit_r1(self.state_root, "p-sep", role_id="a.host", payload=r1)
        panel.submit_r1(self.state_root, "p-sep", role_id="a.lead", payload=r1)
        panel.arbitrate(self.state_root, "p-sep")
        panel.lock_spec(self.state_root, "p-sep")

        exec_res = pipeline.execute_panel(self.state_root, "p-sep")
        self.assertEqual(exec_res["status"], "in_review")
        self.assertEqual(exec_res["next"], "reviewer")
        self.assertTrue(exec_res["checkpoint_sha"])

        # Round 1: Reviewer sees VALUE=1 -> REVISE -> Executor fixes to VALUE=42 -> Round 2: ACCEPT -> auto-land!
        rev_res = pipeline.review_panel(
            self.state_root,
            "p-sep",
            auto_approve_verify=True,
            auto_land=True,
            max_rounds=3,
        )
        self.assertEqual(rev_res["status"], "completed")
        self.assertEqual(rev_res["verdict"], "ACCEPT")
        self.assertEqual(len(rev_res["rounds"]), 2)
        self.assertEqual(rev_res["rounds"][0]["effective_verdict"], "REVISE")
        self.assertEqual(rev_res["rounds"][1]["effective_verdict"], "ACCEPT")
        self.assertIsNotNone(rev_res["landed"])
        self.assertEqual((self.repo / "feature.py").read_text(encoding="utf-8").strip(), "VALUE = 42")

        # Reset feature.py back to VALUE = 0 so p-steer produces a real +VALUE = 42 diff
        (self.repo / "feature.py").write_text("VALUE = 0\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "feature.py")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "reset for steering test"], check=True)

        # Verify steering guard blocks premature ACCEPT and downgrades to ESCALATE
        panel.init_panel(
            self.state_root,
            brief="Check steering guard",
            repo=self.repo,
            profile=prof.apply_overrides(["execution.worker.sandbox=workspace-write"]),
            panel_id="p-steer",
        )
        # Clear MOCK_FIRST_NEEDS_REVISE on p-steer so worker delivers VALUE=42 immediately
        st_s = panel.load_panel(self.state_root, "p-steer")
        st_s["profile"]["executor"]["env"] = {}
        panel.save_panel(self.state_root, "p-steer", st_s)
        panel.submit_r1(self.state_root, "p-steer", role_id="a.host", payload=r1)
        panel.submit_r1(self.state_root, "p-steer", role_id="a.lead", payload=r1)
        panel.arbitrate(self.state_root, "p-steer")
        panel.lock_spec(self.state_root, "p-steer")
        exec_s = pipeline.execute_panel(self.state_root, "p-steer", verify_policy="off")
        store.steer_add(Path(exec_s["run_path"]), "Must add docstring before accepting")
        rev_s = pipeline.review_panel(self.state_root, "p-steer", max_rounds=1)
        self.assertEqual(rev_s["status"], "escalated")
        self.assertTrue(rev_s["rounds"][0]["guard_blocked_accept"])
        self.assertIn("steering", rev_s["guard_note"].lower())

    # ---------- 6. pipeline.py: in_session_subagent (bound session reuse + rollout audit + attach) ----------

    def test_pipeline_in_session_subagent_reuses_bound_session_and_audits_rollout(self):
        codex_home = self.base / "codex_home_sub"
        codex_home.mkdir()
        owner = "owner-subagent"
        bound_sid = "bound-lead-session-99"
        partner.record_launch(
            self.state_root, owner, kind="main", provider="codex", session_id=bound_sid, slot="analysis.lead"
        )

        prof = roles.WorkflowProfile(
            name="sub_e2e",
            analysts=[
                roles.RoleSpec(role_id="analysis.host", stage="analysis", provider="host", model="claude-sonnet-4-5", weight=0.4, authority="co_analyst"),
                roles.RoleSpec(role_id="analysis.lead", stage="analysis", provider="codex", model="gpt-5-codex", weight=0.6, authority="lead", partner_slot="analysis.lead"),
            ],
            executor=roles.RoleSpec(
                role_id="execution.worker",
                stage="execution",
                provider="codex",
                model="gpt-5-codex",
                effort="high",
                dispatch_mode="separate_session",
                sandbox="workspace-write",
                cmd=str(self.mock_exec),
                env={
                    "MOCK_EMIT_SUBAGENT": "1",
                    "MOCK_SUBAGENT_MODEL": "gpt-5-codex",
                    "MOCK_SUBAGENT_EFFORT": "xhigh",
                    "CODEX_HOME": str(codex_home),
                },
                timeout_sec=120,
            ),
            reviewer=roles.RoleSpec(role_id="review.lead", stage="review", provider="manual"),
            execution_backend=roles.ExecutionBackendConfig(verify_policy="off", min_free_gib=0.0),
        )
        panel.init_panel(
            self.state_root,
            brief="Delegate feature.py to in-session subagent",
            repo=self.repo,
            owner_id=owner,
            profile=prof,
            panel_id="p-sub",
        )
        r1 = _r1_payload(approach_id="sub_plan", summary="Delegate cleanly", plan=["Update feature.py"])
        panel.submit_r1(self.state_root, "p-sub", role_id="analysis.host", payload=r1)
        panel.submit_r1(self.state_root, "p-sub", role_id="analysis.lead", payload=r1)
        panel.arbitrate(self.state_root, "p-sub")
        panel.lock_spec(self.state_root, "p-sub")

        old_ch = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(codex_home)
        try:
            exec_res = pipeline.execute_panel(
                self.state_root,
                "p-sub",
                overrides=[
                    "execution.worker.dispatch_mode=in_session_subagent",
                    "execution.worker.delegate_model=gpt-5-codex",
                    "execution.worker.delegate_effort=xhigh",
                    "execution.worker.delegate_fork_context=false",
                    "execution.worker.partner_slot=analysis.lead",
                ],
            )
            self.assertEqual(exec_res["status"], "in_review")
            self.assertEqual(exec_res["dispatch_mode"], "in_session_subagent")
            self.assertEqual(exec_res["worker_session_id"], bound_sid)
            audit = exec_res["subagent_audit"]
            self.assertTrue(audit["reused_bound_session"])
            self.assertTrue(audit["delegation"]["verified"])
            self.assertEqual(audit["subagent_calls"][0]["agent_path"], "/root/worker_impl")

            # Verify attach & audit-delegation & pipeline status CLI commands
            att_res = pipeline.attach_panel(self.state_root, "p-sub")
            self.assertEqual(att_res["status"], "in_review")
            self.assertTrue(att_res["subagent_audit"]["delegation"]["verified"])

            aud_cli = self._run_cli("pipeline", "audit-delegation", "p-sub", extra_env={"CODEX_HOME": str(codex_home)})
            self.assertEqual(aud_cli.returncode, 0, aud_cli.stderr)
            aud_json = json.loads(aud_cli.stdout)
            self.assertTrue(aud_json["subagent_audit"]["delegation"]["verified"])

            st_cli = self._run_cli("pipeline", "status", "p-sub")
            self.assertEqual(st_cli.returncode, 0, st_cli.stderr)
            st_json = json.loads(st_cli.stdout)
            self.assertEqual(st_json["panel_id"], "p-sub")
            self.assertTrue(st_json["subagent_audit"]["reused_bound_session"])
        finally:
            if old_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_ch

    def test_weights_categories_profile_preview_and_panel_approach_contract(self) -> None:
        cat_cli = self._run_cli("weights", "categories", "--profile", str(REPO_ROOT / "configs" / "roles.example.toml"))
        self.assertEqual(cat_cli.returncode, 0, cat_cli.stderr)
        self.assertIn("MODEL SCORES & WEIGHTS", cat_cli.stdout)
        self.assertIn("gpt-5-codex 90.0", cat_cli.stdout)
        self.assertNotIn("unranked", cat_cli.stdout)

        st_def = panel.init_panel(self.state_root, brief="Single task", repo=self.repo)
        self.assertEqual(st_def["approach_contract"]["default_approach_id"], "primary_plan")
        lead = roles.WorkflowProfile.from_dict(st_def["profile"]).lead_analyst
        prompt_def = panel._build_r1_blind_prompt(
            lead, "Single task", self.repo, Path(st_def["panel_dir"]),
            approach_contract=st_def["approach_contract"],
        )
        self.assertIn("`primary_plan`", prompt_def)

        st_cands = panel.init_panel(
            self.state_root, brief="Compare two routes", repo=self.repo,
            approach_options=["route_a,route_b"],
        )
        self.assertEqual(st_cands["approach_contract"]["candidate_approaches"], ["route_a", "route_b"])


if __name__ == "__main__":
    unittest.main()
