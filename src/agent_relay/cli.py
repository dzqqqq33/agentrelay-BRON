"""Command-line entrypoint for agent-relay (`relay` / `agent-relay`)."""
import argparse
from contextlib import redirect_stderr
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import time

from . import __version__, checkpoint, config, demo, observe, panel, partner, pipeline, providers, roles, runtime, server, store, summaries, weights


def _body_limit(value):
    limit = int(value)
    if limit < 0:
        raise argparse.ArgumentTypeError("Expected a non-negative character count")
    return limit


def add_show_options(parser):
    parser.add_argument("--json", dest="as_json", action="store_true", help="full JSON snapshot for scripts")
    parser.add_argument("--full", action="store_true", help="display complete event bodies")
    parser.add_argument("--max-body-chars", type=_body_limit, default=1200, help="characters per event (default 1200)")


def format_show(run, state, view, args):
    path = run.resolve() / "board.md"
    active = ", ".join(a["attempt_id"] for a in store.active_attempts(state))
    notes = ", ".join(item["id"] for item in store.unresolved_steering(state))
    lines = [f"Run: {run.name}", f"Next: {state['next']}  Revision: {view['revision']}",
             f"Active Attempt: {active or '-'}", f"Unresolved Steering: {notes or '-'}",
             f"Board Path: {path}"]
    for event in view["events"]:
        body = event["body"]
        if not args.full and len(body) > args.max_body_chars:
            body = body[:args.max_body_chars] + f"...(truncated; full in {path})"
        sha = event.get("checkpoint_sha")
        lines.append(f"#{event['seq']} {event['actor']} {event['kind']}" + (f" {sha}" if sha else ""))
        lines.append(body)
    return "\n".join(lines)


def _wait_gate(run: Path, after: int, timeout: int) -> None:
    until = time.monotonic() + timeout
    while True:
        state = store.load(run)
        if state["events"][-1]["seq"] > after or state["next"] == "closed":
            print(json.dumps(store.snapshot(state, after), ensure_ascii=False))
            return
        if time.monotonic() >= until:
            raise TimeoutError("Deadline reached. Gate remains on the board.")
        time.sleep(min(1.0, max(0.05, until - time.monotonic())))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay",
        description="Lightweight file-backed Git-worktree relay for heterogeneous local CLI coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"agent-relay {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="initialize a new relay board (reads brief from stdin)")
    p_init.add_argument("--worker", default="codex", help="worker provider/role name (e.g. codex, claude, deepseek, glm, kimi, generic)")
    p_init.add_argument("--reviewer", default="manual", help="reviewer provider/role name (e.g. manual, antigravity, deepseek, claude, codex)")
    p_init.add_argument("--worker-model", help="override model for worker provider")
    p_init.add_argument("--worker-effort", choices=providers.EFFORTS, help="unified reasoning effort for worker provider")
    p_init.add_argument("--reviewer-model", help="override model for reviewer provider")
    p_init.add_argument("--agy-reviewer", help="optional Antigravity reviewer conversation UUID")
    p_init.add_argument("--notify-cmd", help="optional shell command notified on reviewer gates (receives RELAY_NOTIFY_MESSAGE)")
    p_init.add_argument("--sandbox", choices=providers.SANDBOX_MODES, default="workspace-write",
                        help="worker sandbox mode (default: workspace-write; use danger only in trusted isolated envs)")
    p_init.add_argument("--limit", type=int, default=3, help="max automated reviewer feedback rounds")
    p_init.add_argument("--worker-cwd", type=Path)
    p_init.add_argument("--worker-cmd", help="override executable for worker provider")
    p_init.add_argument("--worker-arg", action="append", default=[])
    p_init.add_argument("--worker-session", help="resume an existing worker session ID on Turn 1")
    p_init.add_argument("--fork-session", help="fork a source worker session ID into a new child session on Turn 1")
    p_init.add_argument("--partner", help="owner ID for automatic 1:1 long-lived partner session binding")
    p_init.add_argument("--partner-slot", default=partner.DEFAULT_SLOT,
                        help="partner slot name when --partner is set (default: default)")
    p_init.add_argument("--partner-mode", choices=("relay", "debate"), default="relay",
                        help="partner resolution mode when --partner is set (default: relay)")
    p_init.add_argument("--repo", type=Path)
    p_init.add_argument("--worktree", action="store_true")
    p_init.add_argument("--from-head", action="store_true")
    p_init.add_argument("--min-free-gib", type=float, default=1.0)
    p_init.add_argument("--scope-file", action="append", default=[])
    p_init.add_argument("--verify-policy", choices=store.VERIFY_POLICIES, default="off")
    p_init.add_argument("--verify-cmd", help="deterministic verification command run outside board lock on delivery SHA")
    p_init.add_argument("--verify-timeout", type=int, default=300)
    p_init.add_argument("--helper-policy", choices=store.HELPER_POLICIES, default="off",
                        help="subagent helper policy: off | readonly | worktree")
    p_init.add_argument("--max-helpers-concurrent", type=int, default=3)
    p_init.add_argument("--max-helpers-total", type=int, default=6)
    p_init.add_argument("--helper-timeout", type=int, default=600)

    # providers
    p_prov = sub.add_parser("providers", help="list built-in and configured providers and their verification status")
    p_prov.add_argument("operation", nargs="?", choices=["check"])
    p_prov.add_argument("--profile", type=Path)
    p_prov.add_argument("--json", dest="as_json", action="store_true")

    # ls / status / tail
    p_ls = sub.add_parser("ls", help="list active/unmerged runs and cross-worktree overlaps")
    p_ls.add_argument("--all", action="store_true")
    p_ls.add_argument("--json", dest="as_json", action="store_true")

    p_st = sub.add_parser("status", help="show live status and stream summary for a run")
    p_st.add_argument("run", type=Path)
    p_st.add_argument("--tail", type=int, default=10)
    p_st.add_argument("--detail", action="store_true")
    p_st.add_argument("--json", dest="as_json", action="store_true")

    p_tail = sub.add_parser("tail", help="stream board and worker events for a run")
    p_tail.add_argument("run", type=Path)
    p_tail.add_argument("--follow", "-f", action="store_true")
    p_tail.add_argument("--interval", type=float, default=1.0)
    p_tail.add_argument("-n", type=int, default=15)

    # show / post / wait / daemon
    p_show = sub.add_parser("show", help="summarize a run and its events")
    add_show_options(p_show)
    p_show.add_argument("run", type=Path)
    p_show.add_argument("--after", type=int, default=0)

    p_post = sub.add_parser("post", help="advance a gate (reads body from stdin)")
    p_post.add_argument("run", type=Path)
    p_post.add_argument("--as", dest="actor", required=True, choices=("worker", "reviewer", "user"))
    p_post.add_argument("--at", type=int, required=True)
    p_post.add_argument("--red", action="store_true")
    p_post.add_argument("--unbaselined", action="append", default=[])
    p_post.add_argument("--kill", action="store_true")
    p_post.add_argument("--grace", type=float, default=5.0)
    p_post.add_argument("--sha", dest="expected_sha", help="optional expected checkpoint SHA")
    p_post.add_argument(
        "--steer-disposition", type=json.loads, action="append", metavar="JSON",
        help="repeat per injected id: READY_FOR_REVIEW adopted with evidence or rejected/deferred "
             "with reason, ACCEPT confirmed/waived with reason (keys: id, disposition, evidence or reason)",
    )
    p_post.add_argument("kind", choices=store.ACTIONS)

    p_wait = sub.add_parser("wait", help="block until board advances past --after")
    p_wait.add_argument("run", type=Path)
    p_wait.add_argument("--after", type=int, required=True)
    p_wait.add_argument("--timeout", type=int, default=600)

    p_daemon = sub.add_parser("daemon", help="run automatic relay orchestrator loop")
    p_daemon.add_argument("run", type=Path)
    p_daemon.add_argument("--timeout", type=int, default=3600)

    # steer / cancel
    p_steer = sub.add_parser("steer", help="queue or clear non-interrupting soft-steering notes")
    p_steer.add_argument("run", type=Path)
    p_steer.add_argument("message", nargs="?")
    p_steer.add_argument("--resume", action="store_true")
    p_steer.add_argument("--clear", metavar="ID|all")

    p_cancel = sub.add_parser("cancel", help="pause/stop a run and hard-cancel scoped worker & helper trees")
    p_cancel.add_argument("run", type=Path)
    p_cancel.add_argument("--action", choices=("PAUSE", "STOP"), default="PAUSE")
    p_cancel.add_argument("--grace", type=float, default=5.0)
    p_cancel.add_argument("--reason", default="Cancelled by user")
    p_cancel.add_argument("--attempt-id", "--expected-attempt-id", help="optional expected active attempt ID")
    p_cancel.add_argument("--logical-only", action="store_true", help="stop dispatch without signalling live processes")

    # checkpoint / rollback / register-file / land / workspace / gc
    p_cp = sub.add_parser("checkpoint", help="capture manual checkpoint")
    p_cp.add_argument("run", type=Path)
    p_cp.add_argument("--unbaselined", action="append", default=[])

    p_reg = sub.add_parser("register-file", help="register file for non-Git fallback workspace")
    p_reg.add_argument("run", type=Path)
    p_reg.add_argument("path", type=Path)

    p_rb = sub.add_parser("rollback", help="recover or reset worktree to a checkpoint")
    p_rb.add_argument("run", type=Path)
    p_rb.add_argument("--to", required=True)
    rb_mode = p_rb.add_mutually_exclusive_group()
    rb_mode.add_argument("--apply", action="store_true")
    rb_mode.add_argument("--dest", type=Path)

    p_land = sub.add_parser("land", help="apply ONLY the accepted checkpoint SHA onto target branch")
    p_land.add_argument("run", type=Path)
    p_land.add_argument("--commit-msg", help="create a commit (verified candidate commits bypass Git hooks)")
    p_land.add_argument("--sync-cmd")
    p_land.add_argument("--clean", action="store_true")
    p_land.add_argument("--dry-run", action="store_true")
    p_land.add_argument("--retry-sync", action="store_true")
    gate = p_land.add_mutually_exclusive_group()
    gate.add_argument("--verify-cmd", help="authorize this verification command on a moved target")
    gate.add_argument("--approve-reverify", action="store_true", help="authorize configured ask command on a moved target")
    gate.add_argument("--skip-reverify", action="store_true", help="record a manual candidate verification waiver")
    p_land.add_argument("--skip-reverify-reason", help="explanation for --skip-reverify")

    p_ws = sub.add_parser("workspace", help="manage workspace lifecycle").add_subparsers(dest="operation", required=True)
    p_wsm = p_ws.add_parser("mark")
    p_wsm.add_argument("run", type=Path)
    p_wsm.add_argument("--status", required=True, choices=("merged", "archived"))
    p_wsc = p_ws.add_parser("clean")
    p_wsc.add_argument("run", type=Path)
    p_wsc.add_argument("--force", action="store_true")

    p_gc = sub.add_parser("gc", help="clean old merged/archived worktrees")
    p_gc.add_argument("--older-than", type=int, required=True)

    # verify
    p_ver = sub.add_parser("verify", help="approve, waive, or run out-of-lock SHA-bound verification gates")
    vsub = p_ver.add_subparsers(dest="vop", required=True)
    p_va = vsub.add_parser("approve")
    p_va.add_argument("run", type=Path)
    p_va.add_argument("verify_id")
    p_va.add_argument("--sha", required=True)
    p_va.add_argument("--no-run", action="store_true", help="mark queued without immediately running synchronously")
    p_vw = vsub.add_parser("waive")
    p_vw.add_argument("run", type=Path)
    p_vw.add_argument("verify_id")
    p_vw.add_argument("--sha", required=True)
    p_vw.add_argument("--reason", required=True)
    p_vr = vsub.add_parser("run")
    p_vr.add_argument("run", type=Path)
    p_vr.add_argument("verify_id")
    p_vr.add_argument("--sha")
    p_steer.add_argument("--expected-revision", type=int)
    p_land.add_argument("--sync-timeout", type=float, default=300)
    for command_parser in (p_post, p_cancel, p_steer, p_va, p_vw, p_vr):
        command_parser.add_argument("--request-id")

    # helper
    p_hlp = sub.add_parser("helper", help="spawn, wait, inspect, land, or kill depth-1 subagent helpers")
    hsub = p_hlp.add_subparsers(dest="hop", required=True)
    p_ha = hsub.add_parser("add")
    p_ha.add_argument("run", type=Path)
    p_ha.add_argument("--name", required=True)
    p_ha.add_argument("--provider", required=True)
    p_ha.add_argument("--model")
    p_ha.add_argument("--cmd", dest="cmd_override")
    p_ha.add_argument("--workspace", choices=("inherit", "worktree"), default="inherit")
    p_ha.add_argument("--sandbox", choices=providers.SANDBOX_MODES)
    p_ha.add_argument("--brief", help="subtask brief (or read from stdin)")

    p_hs = hsub.add_parser("status")
    p_hs.add_argument("run", type=Path)
    p_hs.add_argument("--json", dest="as_json", action="store_true")

    p_hw = hsub.add_parser("wait")
    p_hw.add_argument("run", type=Path)
    p_hw.add_argument("--names", help="comma-separated helper names (default: all)")
    p_hw.add_argument("--timeout", type=int, default=600)

    p_hd = hsub.add_parser("diff")
    p_hd.add_argument("run", type=Path)
    p_hd.add_argument("name")

    p_hl = hsub.add_parser("land")
    p_hl.add_argument("run", type=Path)
    p_hl.add_argument("name")

    p_hk = hsub.add_parser("kill")
    p_hk.add_argument("run", type=Path)
    p_hk.add_argument("name")
    p_hk.add_argument("--remove-worktree", action="store_true")

    # partner (1:1 long-lived partner session store)
    p_partner_root = argparse.ArgumentParser(add_help=False)
    p_partner_root.add_argument("--root", dest="partner_root", type=Path,
                                help="override partner store root directory (default: RELAY_PARTNER_ROOT / RELAY_HOME)")
    p_part = sub.add_parser("partner", help="manage 1:1 long-lived partner session bindings, forks, and handoffs")
    psub = p_part.add_subparsers(dest="pop", required=True)

    p_pres = psub.add_parser("resolve", parents=[p_partner_root], help="resolve resume/fork/new/handoff action for an owner")
    p_pres.add_argument("owner_id")
    p_pres.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_pres.add_argument("--mode", choices=partner.RESOLVE_MODES, default="relay")
    p_pres.add_argument("--provider")
    p_pres.add_argument("--json", dest="as_json", action="store_true")

    p_pshow = psub.add_parser("show", parents=[p_partner_root], help="show partner record and live busy state")
    p_pshow.add_argument("owner_id")
    p_pshow.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_pshow.add_argument("--all-slots", action="store_true", help="list all persisted slots for this owner")
    p_pshow.add_argument("--json", dest="as_json", action="store_true")

    p_plaunch = psub.add_parser("record-launch", parents=[p_partner_root], help="record a main or fork session launch")
    p_plaunch.add_argument("owner_id")
    p_plaunch.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_plaunch.add_argument("--kind", choices=partner.LAUNCH_KINDS, default="main")
    p_plaunch.add_argument("--provider")
    p_plaunch.add_argument("--session-id")
    p_plaunch.add_argument("--relay-run")
    p_plaunch.add_argument("--task-ref")
    p_plaunch.add_argument("--pid", type=int)
    p_plaunch.add_argument("--status-file")
    p_plaunch.add_argument("--consume-handoff", action="store_true")
    p_plaunch.add_argument("--consume-backflow", action="store_true")
    p_plaunch.add_argument("--backflow-id", action="append", help="claim only these IDs (repeatable)")
    p_plaunch.add_argument("--attempt", help="external attempt ID for this delivery")

    backflow = psub.add_parser("backflow", help="track and recover individual partner summaries")
    actions = backflow.add_subparsers(dest="bf_action", required=True)
    for action in ("list", "resolve", "requeue"):
        cmd = actions.add_parser(action, parents=[p_partner_root])
        cmd.add_argument("owner_id")
        cmd.add_argument("--slot", default=partner.DEFAULT_SLOT)
        if action == "list":
            continue
        cmd.add_argument("note_id")
        cmd.add_argument("--batch", required=True, help="current batch_id from backflow list")
        cmd.add_argument("--actor", required=True)
        cmd.add_argument("--reason", required=action == "requeue")
        if action == "resolve":
            cmd.add_argument("disposition", choices=partner.DISPOSITIONS)
            cmd.add_argument("--evidence", help="required for adoption")
            cmd.add_argument("--resolved-run")
            cmd.add_argument("--resolved-sha")
        else:
            cmd.add_argument("--delivered-run")
            cmd.add_argument("--attempt")

    p_pfin = psub.add_parser("record-finish", parents=[p_partner_root], help="record completion of a main or fork session")
    p_pfin.add_argument("owner_id")
    p_pfin.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_pfin.add_argument("--kind", choices=partner.LAUNCH_KINDS, default="main")
    p_pfin.add_argument("--session-id")
    p_pfin.add_argument("--relay-run")
    p_pfin.add_argument("--task-ref")
    p_pfin.add_argument("--backflow")
    p_pfin.add_argument("--clear-active", action="store_true")

    p_phand = psub.add_parser("prepare-handoff", parents=[p_partner_root], help="prepare lazy handoff from old owner to new owner")
    p_phand.add_argument("--old-owner", required=True)
    p_phand.add_argument("--new-owner", required=True)
    p_phand.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_phand.add_argument("--all-slots", action="store_true", help="prepare lazy handoff across all persisted slots of old-owner")
    p_phand.add_argument("--summary")
    p_phand.add_argument("--handoff-file")
    p_phand.add_argument("--provider")

    p_prst = psub.add_parser("reset", parents=[p_partner_root], help="reset primary partner binding while preserving fork history")
    p_prst.add_argument("owner_id")
    p_prst.add_argument("--slot", default=partner.DEFAULT_SLOT, help="partner slot name (default: default)")
    p_prst.add_argument("--clear-handoff", action="store_true")

    p_pforks = psub.add_parser("list-forks", parents=[p_partner_root], help="list disposable fork sessions (all_forks - all_primaries)")
    p_pforks.add_argument("--owner", dest="owner_id")
    p_pforks.add_argument("--slot", default=None, help="optional slot filter (default: scan all slots)")
    p_pforks.add_argument("--json", dest="as_json", action="store_true")

    # ---- roles (declarative multi-agent profiles & hot-swap overrides) ----
    p_roles = sub.add_parser("roles", help="inspect declarative role/model/effort/weight profiles & overrides")
    rsub = p_roles.add_subparsers(dest="rop", required=True)
    role_options = argparse.ArgumentParser(add_help=False)
    role_options.add_argument("--profile", type=Path, help="path to .toml or .json roles profile")
    role_options.add_argument("--override", action="append", default=[],
                         help="hot-swap role fields: <role>=<provider>:<model>:<effort>:<weight> or <role>.<attr>=<val>")
    role_options.add_argument("--focus", help="optional benchmark focus (overall|coding|reasoning|long_context|writing|multimodal, comma-combinable)")
    role_options.add_argument("--benchmarks", type=Path, help="optional path to benchmarks.toml/.json")
    role_options.add_argument("--json", dest="as_json", action="store_true")

    rsub.add_parser("show", parents=[role_options], help="display resolved workflow profile")
    save = rsub.add_parser("save-default", parents=[role_options], help="save a reusable TOML profile")
    preference = save.add_mutually_exclusive_group()
    preference.add_argument("--ask-focus", action="store_true", default=None,
                            help="let the Skill ask once about weighting")
    preference.add_argument("--no-ask-focus", dest="ask_focus", action="store_false",
                            help="reuse default_focus without asking")
    save.add_argument("--output", type=Path, help="destination TOML file (default: user roles.toml)")

    # ---- weights (benchmark-driven capability weighting & dynamic Lead) ----
    p_weights = sub.add_parser("weights", help="compute benchmark-driven capability weights and dynamic Lead assignment")
    wsub = p_weights.add_subparsers(dest="wop", required=True)

    check = wsub.add_parser("check", help="check local benchmark freshness without network access")
    source = check.add_mutually_exclusive_group()
    source.add_argument("--profile", type=Path)
    source.add_argument("--benchmarks", type=Path)
    check.add_argument("--force", action="store_true")
    check.add_argument("--json", dest="as_json", action="store_true")

    sync = wsub.add_parser("sync", help="download and atomically merge benchmark scores")
    sync.add_argument("--source", choices=("aa", "url"), default="aa")
    sync.add_argument("--url")
    sync.add_argument("--output", type=Path)
    sync.add_argument("--json", dest="as_json", action="store_true")

    p_wcat = wsub.add_parser("categories", help="list the 6 standard capability focus categories")
    p_wcat.add_argument("--profile", type=Path, help="optional roles.toml/.json profile to preview per-category scores & weights")
    p_wcat.add_argument("--override", action="append", default=[], help="optional role overrides applied before preview")
    p_wcat.add_argument("--benchmarks", type=Path)
    p_wcat.add_argument("--json", dest="as_json", action="store_true")

    p_wshow = wsub.add_parser("show", help="inspect model benchmark scores")
    p_wshow.add_argument("--benchmarks", type=Path)
    p_wshow.add_argument("--model", help="filter to a single model name")
    p_wshow.add_argument("--focus", help="filter/sort by capability focus category (comma-combinable)")
    p_wshow.add_argument("--json", dest="as_json", action="store_true")

    p_wrec = wsub.add_parser("recommend", help="recommend Softmax weights, dynamic Lead, and CLI overrides")
    p_wrec.add_argument("--profile", type=Path, help="optional roles.toml/.json profile")
    p_wrec.add_argument("--override", action="append", default=[], help="optional role overrides applied before weighting")
    p_wrec.add_argument("--models", help="comma-separated model names instead of a profile")
    p_wrec.add_argument("--focus", default="overall", help="capability focus (default: overall; supports comma combinations)")
    p_wrec.add_argument("--benchmarks", type=Path)
    p_wrec.add_argument("--temperature", type=float, default=None)
    p_wrec.add_argument("--min-weight", type=float, default=None)
    p_wrec.add_argument("--max-weight", type=float, default=None)
    p_wrec.add_argument("--json", dest="as_json", action="store_true")

    p_wupd = wsub.add_parser("update", help="validate and merge benchmark scores from JSON into TOML")
    p_wupd.add_argument("--from-json", type=Path, required=True, help="JSON file with updated model scores")
    p_wupd.add_argument("--output", type=Path, required=True, help="destination TOML file path")
    p_wupd.add_argument("--base", type=Path, default=None, help="optional base benchmarks.toml to merge into")
    p_wupd.add_argument("--json", dest="as_json", action="store_true")

    # ---- panel (N>=2 blind analysis, tiered evidence-weighted arbitration, spec lock) ----
    p_state_root = argparse.ArgumentParser(add_help=False)
    p_state_root.add_argument("--state-root", type=Path, default=None,
                              help="override state root directory (default: RELAY_HOME / ~/.agent-relay)")

    p_panel = sub.add_parser("panel", help="multi-agent blind analysis, tiered arbitration, and spec locking")
    nsub = p_panel.add_subparsers(dest="nop", required=True)

    p_ninit = nsub.add_parser("init", parents=[p_state_root], help="initialize a new blind analysis panel")
    p_ninit.add_argument("--mode", choices=("standard", "research"), default="standard")
    p_ninit.add_argument("--min-debate-rounds", type=int, choices=range(1, 6))
    submit = nsub.add_parser("submit-round", parents=[p_state_root], help="record one analyst's debate response")
    run_round = nsub.add_parser("run-round", parents=[p_state_root], help="run pending external analysts")
    for command in (submit, run_round):
        command.add_argument("panel_id")
        command.add_argument("--round", dest="round_number", type=int, choices=range(2, 6), required=command is submit)
        command.add_argument("--json", dest="as_json", action="store_true")
    submit.add_argument("--file", type=Path, required=True)
    submit.add_argument("--role", required=True)
    submit.add_argument("--checked-by")
    run_round.add_argument("--roles", action="append")
    p_ninit.add_argument("--brief", required=True, help="brief text or path to brief file")
    p_ninit.add_argument("--repo", type=Path, required=True, help="target repository path")
    p_ninit.add_argument("--owner", dest="owner_id", help="optional partner owner ID")
    p_ninit.add_argument("--profile", type=Path, help="path to roles.toml/.json profile")
    p_ninit.add_argument("--override", action="append", default=[])
    p_ninit.add_argument("--focus", help="optional benchmark focus to auto-weight analysts and elect dynamic Lead")
    p_ninit.add_argument("--benchmarks", type=Path, help="optional benchmarks.toml/.json path")
    p_ninit.add_argument("--verify-cmd", help="optional deterministic verification command")
    p_ninit.add_argument("--panel-id", help="optional explicit panel ID")
    p_ninit.add_argument(
        "--approaches",
        action="append",
        default=[],
        help="optional comma-separated canonical approach_id choices shared by all blind analysts (default: primary_plan)",
    )
    p_ninit.add_argument(
        "--default-approach-id",
        default=None,
        help="override default canonical approach_id when --approaches is not set (default: primary_plan)",
    )

    p_nsub = nsub.add_parser("submit-r1", parents=[p_state_root], help="submit validated R1 JSON for a role (e.g. host)")
    p_nsub.add_argument("panel_id")
    p_nsub.add_argument("--checked-by", help="independent checker of the submitted evidence")
    p_nsub.add_argument("--role", required=True)
    p_nsub.add_argument("--file", dest="json_file", type=Path, required=True)
    p_nsub.add_argument("--session-id")

    p_nrun = nsub.add_parser("run-r1", parents=[p_state_root], help="run non-host R1 analysts in parallel (blind)")
    p_nrun.add_argument("panel_id")
    p_nrun.add_argument("--roles", action="append", default=[], help="comma-separated or repeated analyst role IDs")

    p_narb = nsub.add_parser("arbitrate", parents=[p_state_root], help="run tiered evidence-weighted arbitration")
    p_narb.add_argument("panel_id")
    p_narb.add_argument("--auto-r2", action="store_true", help="automatically run R2 challenge when triggered")

    p_nr2 = nsub.add_parser("challenge-r2", parents=[p_state_root], help="run or ingest Lead's Round-2 verification")
    p_nr2.add_argument("panel_id")
    p_nr2.add_argument("--checked-by", help="independent checker of the submitted evidence")
    p_nr2.add_argument("--file", dest="response_file", type=Path, help="optional pre-built R2 JSON response")

    p_nres = nsub.add_parser("resolve-escalation", parents=[p_state_root], help="resolve an escalated panel")
    p_nres.add_argument("panel_id")
    p_nres.add_argument("--choice", choices=("lead", "challenger"), required=True)
    p_nres.add_argument("--approach-id", help="optional explicit approach_id when >2 camps exist")
    p_nres.add_argument("--note", default="")

    p_nlock = nsub.add_parser("lock-spec", parents=[p_state_root], help="lock immutable spec.json/spec.md with SHA-256 digest")
    p_nlock.add_argument("panel_id")

    p_nst = nsub.add_parser("status", aliases=["show"], parents=[p_state_root], help="show panel state")
    p_nst.add_argument("panel_id")
    p_nst.add_argument("--json", dest="as_json", action="store_true")

    # ---- pipeline (decoupled execution & read-only CLI review) ----
    p_pipe = sub.add_parser("pipeline", help="execute locked spec in worktree and run read-only final review")
    xsub = p_pipe.add_subparsers(dest="xop", required=True)

    p_xexec = xsub.add_parser("execute", parents=[p_state_root], help="run Executor on locked spec via agent-relay")
    p_xexec.add_argument("panel_id")
    p_xexec.add_argument("--repo", type=Path)
    p_xexec.add_argument("--sandbox", choices=roles.SANDBOX_MODES)
    p_xexec.add_argument("--verify-policy", choices=roles.VERIFY_POLICIES)
    p_xexec.add_argument("--verify-cmd")
    p_xexec.add_argument("--override", action="append", default=[])
    p_xexec.add_argument("--relay-bin")
    p_xexec.add_argument("--timeout", type=int, default=None,
                         help="daemon timeout in seconds (default: executor.timeout_sec or 1200)")

    p_xatt = xsub.add_parser("attach", parents=[p_state_root], help="attach to an existing execution run without re-initializing")
    p_xatt.add_argument("panel_id")
    p_xatt.add_argument("--relay-bin")
    p_xatt.add_argument("--timeout", type=int, default=None,
                        help="daemon timeout in seconds (default: executor.timeout_sec or 1200)")

    p_xaud = xsub.add_parser("audit-delegation", parents=[p_state_root], help="audit native subagent delegation in latest attempt stream")
    p_xaud.add_argument("panel_id")
    p_xaud.add_argument("--relay-bin")

    p_xrev = xsub.add_parser("review", parents=[p_state_root], help="run automated read-only CLI Reviewer (with REVISE loop)")
    p_xrev.add_argument("panel_id")
    p_xrev.add_argument("--auto-approve-verify", action="store_true")
    p_xrev.add_argument("--auto-land", action="store_true")
    p_xrev.add_argument("--max-rounds", type=int, default=3)
    p_xrev.add_argument("--commit-msg")
    p_xrev.add_argument("--override", action="append", default=[])
    p_xrev.add_argument("--relay-bin")
    p_xrev.add_argument("--timeout", type=int, default=None,
                        help="daemon timeout in seconds for REVISE turns (default: executor.timeout_sec or 1200)")

    p_xst = xsub.add_parser("status", parents=[p_state_root], help="inspect combined panel & relay execution status")
    p_xst.add_argument("panel_id")
    p_xst.add_argument("--relay-bin")
    p_xst.add_argument("--json", dest="as_json", action="store_true")

    p_mcp = sub.add_parser("mcp", help="serve MCP over stdio (read/write by default)")
    p_mcp.add_argument("--readonly", action="store_true", help="disable writes regardless of role")
    p_mcp.add_argument("--role", choices=("operator", "worker", "reviewer", "readonly"), default="operator")
    p_mcp.add_argument("--run", help="restrict access to a single run UUID")
    p_mcp.add_argument("--state-root", type=Path, help="override the relay home directory")

    # serve / demo
    p_srv = sub.add_parser("serve", help="launch zero-dependency loopback web dashboard")
    scope = p_srv.add_mutually_exclusive_group()
    scope.add_argument("--run", dest="run_id", help="bind dashboard to one run UUID")
    scope.add_argument("run", nargs="?", type=Path, help="optional run path (default writable; overview read-only)")
    p_srv.add_argument(
        "--port",
        type=int,
        default=None,
        help="loopback port (default: 8765, auto-switches to a free port if 8765 is in use; 0 picks any free port)",
    )
    p_srv.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="open the one-time dashboard URL in the local default browser once bound",
    )
    p_srv.add_argument("--panel-control", action="store_true", help="enable authenticated human interventions on overview panels only")
    p_srv.add_argument("--readonly", action="store_true", help="disable write actions even when scoped to a single run")

    p_demo = sub.add_parser("demo", help="run zero-API-key offline end-to-end demo")
    p_demo.add_argument("--keep", action="store_true", help="keep temporary demo repo/run directory after finish")
    for command in (p_ninit, p_nrun, p_nsub, p_narb, p_nr2, p_nres, p_nlock, p_xexec, p_xrev):
        command.add_argument("--json", dest="as_json", action="store_true", help="print the full JSON result")
    return parser


def _mark_output(data, *, notify=False):
    if not data or not data.get("freshness"):
        return
    freshness = data["freshness"]
    if notify and freshness["should_remind"]:
        print(freshness["message"], file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    weights.check_benchmarks_freshness(data, today=freshness["today"])


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "mcp":
        from .mcp_server import serve
        # argparse normally repeats rejected values, which may contain credentials.
        try:
            with redirect_stderr(io.StringIO()):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            if exc.code:
                print(config.redact_secrets("Invalid MCP arguments. See relay mcp --help."), file=sys.stderr)
            raise
        return serve(state_root=args.state_root, role=args.role, run_id=args.run, readonly=args.readonly)
    args = parser.parse_args(argv)

    runs_root = config.runs_root()
    wt_root = config.worktree_root()

    try:
        if args.command == "providers":
            if args.operation == "check":
                prof = roles.load_profile(args.profile)
                rows = [providers.check_role(role) for role in (*prof.analysts, prof.executor, prof.reviewer)]
                if args.as_json:
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                else:
                    for row in rows:
                        keys = " ".join(f"{k}={v}" for k, v in row["keys"].items())
                        print(f"{row['role_id']} {row['provider']} transport={row['transport']} "
                              f"fallback_from={row['fallback_from'] or '-'} "
                              f"cli={row['cli'] or '-'}:{row['cli_status']} {keys} {row['advice']}".rstrip())
                return 0
            provs = providers.load_providers()
            if args.as_json:
                print(json.dumps(provs, ensure_ascii=False, indent=2))
            else:
                print(f"{'PROVIDER':<12} {'CLI':<10} {'RESUME':<7} {'FORK':<6} {'STATUS':<20} {'MODEL':<18} NOTES")
                print("-" * 105)
                for name, sp in sorted(provs.items()):
                    caps = sp.get("capabilities") or {}
                    res_s = "yes" if caps.get("resume") else "no"
                    frk_s = "yes" if caps.get("fork") else "no"
                    print(
                        f"{name:<12} {sp['cli'] or '-':<10} {res_s:<7} {frk_s:<6} "
                        f"{sp['verification_status']:<20} {sp.get('default_model') or '-':<18} {sp['notes']}"
                    )
            return 0

        if args.command == "init":
            extra_args = providers.validate_extra_args(args.worker_arg)
            w_prov = args.worker if args.worker in providers.load_providers() else "generic"
            w_spec = providers.get_provider(w_prov)
            if w_spec["protocol"] == providers.HTTP_PROTOCOL:
                raise ValueError("HTTP is read-only. Select a tool CLI worker such as codex or deepseek via Claude Code.")
            w_caps = w_spec.get("capabilities") or {}
            if args.worker_effort:
                providers.translate_effort(w_prov, args.worker_effort)
            worker_session = providers.validate_session_id(args.worker_session, label="--worker-session")
            fork_from_session = providers.validate_session_id(args.fork_session, label="--fork-session")
            if worker_session is not None and fork_from_session is not None:
                raise ValueError("--worker-session and --fork-session are mutually exclusive")
            if worker_session is not None and not w_caps.get("resume", False):
                raise ValueError(f"Provider {w_prov!r} does not support native session resume (--worker-session)")
            if fork_from_session is not None and not w_caps.get("fork", False):
                raise ValueError(f"Provider {w_prov!r} does not support native session fork (--fork-session)")

            brief = store.read_body()
            p_root = config.partner_root()
            session_origin = None
            partner_meta = None
            partner_kind = "main"
            consume_handoff = False
            consume_backflow = False
            if args.partner:
                p_slot = args.partner_slot or partner.DEFAULT_SLOT
                if worker_session is None and fork_from_session is None:
                    decision = partner.resolve_partner(
                        p_root,
                        args.partner,
                        mode=args.partner_mode,
                        provider=w_prov,
                        slot=p_slot,
                    )
                    action = decision["action"]
                    reason = decision["reason"]
                    inherit_handoff = None
                    backflow_notes = []
                    if action == "resume":
                        worker_session = decision["session_id"]
                        session_origin = "partner_resume"
                        partner_kind = "main"
                        backflow_notes = decision["pending_backflow"]
                        consume_backflow = bool(backflow_notes)
                    elif action == "fork":
                        fork_from_session = decision["fork_from_session"]
                        session_origin = "partner_fork"
                        partner_kind = "fork"
                    elif action == "new_with_handoff":
                        session_origin = "relay_new"
                        partner_kind = "main"
                        inherit_handoff = decision["inherit_handoff"]
                        consume_handoff = True
                    else:
                        session_origin = "relay_new"
                        if reason == "provider_no_fork_fallback" or decision.get("busy") or args.partner_mode == "debate":
                            partner_kind = "fork"
                        else:
                            partner_kind = "main"
                    partner_meta = {
                        "owner_id": args.partner,
                        "slot": p_slot,
                        "mode": args.partner_mode,
                        "kind": partner_kind,
                        "action": action,
                        "reason": reason,
                        "partner_root": str(p_root),
                        "inherit_handoff": inherit_handoff,
                        "backflow_notes": backflow_notes,
                        "steer_hint": decision.get("steer_hint"),
                    }
                else:
                    if worker_session is not None:
                        session_origin = "partner_resume"
                        partner_kind = "main"
                    else:
                        session_origin = "partner_fork"
                        partner_kind = "fork"
                    partner_meta = {
                        "owner_id": args.partner,
                        "slot": p_slot,
                        "mode": args.partner_mode,
                        "kind": partner_kind,
                        "action": "resume" if worker_session else "fork",
                        "reason": "explicit_flag",
                        "partner_root": str(p_root),
                        "inherit_handoff": None,
                        "backflow_notes": [],
                        "steer_hint": None,
                    }
            else:
                if worker_session is not None:
                    session_origin = "partner_resume"
                elif fork_from_session is not None:
                    session_origin = "partner_fork"

            notifier = {"type": "manual"}
            if args.agy_reviewer:
                notifier = {"type": "antigravity", "target": str(args.agy_reviewer)}
            elif args.notify_cmd:
                notifier = {"type": "command", "cmd": args.notify_cmd}
            participants = {
                "worker": {
                    "provider": w_prov,
                    "model": args.worker_model or w_spec.get("default_model"),
                    "effort": args.worker_effort,
                    "cmd": args.worker_cmd,
                    "capabilities": w_caps,
                    "session_id": worker_session,
                    "fork_from_session": fork_from_session,
                    "forked_from_session": None,
                    "session_origin": session_origin,
                },
                "reviewer": {
                    "provider": args.reviewer,
                    "model": args.reviewer_model,
                    "notifier": notifier,
                    "session_id": None,
                },
            }
            auto_cfg = None
            has_session_binding = bool(args.worker_session or args.fork_session or args.partner)
            if args.worker_cwd or args.worker_cmd or args.worker_arg or args.worker_effort or ((args.worktree or has_session_binding) and w_prov != "manual"):
                cwd = (args.repo or args.worker_cwd or Path.cwd()).resolve(strict=True)
                auto_cfg = dict(
                    cwd=str(cwd),
                    provider=w_prov,
                    model=args.worker_model or w_spec.get("default_model"),
                    effort=args.worker_effort,
                    cmd=args.worker_cmd,
                    sandbox=args.sandbox,
                    args=extra_args,
                )
            run = store.init_run(
                root=runs_root,
                wt_root=wt_root,
                brief=brief,
                worker=args.worker,
                reviewer=args.reviewer,
                participants=participants,
                runtime_config=auto_cfg,
                limit=args.limit,
                agy_reviewer=args.agy_reviewer,
                verify_policy=args.verify_policy,
                verify_cmd=args.verify_cmd,
                verify_timeout=args.verify_timeout,
                helper_policy=args.helper_policy,
                max_helpers_concurrent=args.max_helpers_concurrent,
                max_helpers_total=args.max_helpers_total,
                helper_timeout=args.helper_timeout,
                repo=args.repo,
                worker_cwd=args.worker_cwd,
                worktree=args.worktree,
                from_head=args.from_head,
                min_free_gib=args.min_free_gib,
                scope_files=args.scope_file,
                partner=partner_meta,
            )
            if args.partner:
                partner.record_launch(
                    p_root,
                    args.partner,
                    kind=partner_kind,
                    provider=w_prov,
                    session_id=worker_session if partner_kind == "main" else None,
                    relay_run=str(run.resolve()) if partner_kind == "main" else None,
                    consume_handoff=consume_handoff,
                    consume_backflow=consume_backflow,
                    backflow_ids=[n["id"] for n in partner_meta["backflow_notes"]],
                    slot=args.partner_slot or partner.DEFAULT_SLOT,
                )
            print(run)
            return 0

        if args.command == "ls":
            data = observe.list_runs(runs_root, include_all=args.all)
            print(json.dumps(data, ensure_ascii=False, indent=2) if args.as_json else observe.format_list(data))
            return 0

        if args.command == "status":
            info = observe.run_detail(args.run, tail_n=args.tail) if args.detail else observe.run_status(args.run, tail_n=args.tail)
            print(json.dumps(info, ensure_ascii=False, indent=2) if (args.as_json or args.detail) else observe.format_status(info))
            return 0

        if args.command == "tail":
            try:
                observe.tail_run(args.run, follow=args.follow, interval=args.interval, last_n=args.n)
            except KeyboardInterrupt:
                pass
            return 0

        if args.command == "show":
            with store.locked(args.run):
                st = store.load(args.run)
                b = store.board(st)
                if not (args.run / "board.md").exists() or (args.run / "board.md").read_text(encoding="utf-8") != b:
                    store.atomic_write(args.run / "board.md", b)
            view = store.snapshot(st, args.after)
            print(json.dumps(view, ensure_ascii=False) if args.as_json else format_show(args.run, st, view, args))
            return 0

        if args.command == "post":
            body = store.read_body()
            res = store.post_event(
                args.run,
                actor=args.actor,
                at=args.at,
                kind=args.kind,
                body=body,
                red=args.red,
                unbaselined=args.unbaselined,
                kill=args.kill,
                grace=args.grace,
                expected_sha=args.expected_sha, request_id=args.request_id,
                steer_dispositions=args.steer_disposition,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.command == "wait":
            _wait_gate(args.run, args.after, args.timeout)
            return 0

        if args.command == "daemon":
            runtime.daemon(args.run.resolve(), timeout=args.timeout)
            return 0

        if args.command == "steer":
            if args.clear:
                res = store.steer_clear(args.run, args.clear, request_id=args.request_id)
            else:
                body = args.message if args.message is not None else store.read_body()
                res = store.steer_add(args.run, body, resume=args.resume, expected_revision=args.expected_revision,
                                      request_id=args.request_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "cancel":
            res = store.cancel_run(
                args.run,
                action=args.action,
                grace=args.grace,
                body=args.reason,
                expected_attempt_id=args.attempt_id,
                hard_kill=not args.logical_only, request_id=args.request_id,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "land":
            res = checkpoint.land(
                args.run, commit_msg=args.commit_msg, sync_cmd=args.sync_cmd, sync_timeout=args.sync_timeout,
                do_clean=args.clean, dry_run=args.dry_run, retry_sync=args.retry_sync,
                verify_cmd=args.verify_cmd, approve_reverify=args.approve_reverify,
                skip_reverify=args.skip_reverify, skip_reverify_reason=args.skip_reverify_reason,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command in ("workspace", "checkpoint", "rollback", "register-file"):
            with store.locked(args.run):
                st = store.load(args.run)
                ws = st.get("workspace")
                if args.command == "register-file":
                    if st["next"] == "closed":
                        raise ValueError("Closed workspace")
                    if not ws:
                        scope = st.get("scope_root") or (st.get("config") or {}).get("cwd") or str(Path.cwd())
                        ws = dict(mode="files", root=scope, lifecycle="active", updated=store.timestamp(), files={})
                        st.update(workspace=ws, checkpoints=[])
                    checkpoint.register(ws, args.path)
                elif not ws:
                    raise ValueError("Workspace required")
                elif args.command == "checkpoint":
                    dest, _ = checkpoint.capture(args.run, st, None, "", args.unbaselined)
                    print(dest)
                elif args.command == "rollback":
                    out = checkpoint.rollback(args.run, st, to=args.to, apply=args.apply, dest=args.dest)
                    if out:
                        print(out)
                elif args.operation == "mark":
                    if ws["lifecycle"] not in ("accepted", "stopped", "archived", "merged"):
                        raise ValueError("Close workspace before marking")
                    ws.update(lifecycle=args.status, updated=store.timestamp())
                else:
                    checkpoint.clean(args.run, st, force=args.force)
                store.commit(args.run, st)
            return 0

        if args.command == "gc":
            if args.older_than < 0:
                raise ValueError("--older-than must be nonnegative")
            for f in runs_root.glob("*/state.json"):
                with store.locked(f.parent):
                    st = store.load(f.parent)
                    ws = st.get("workspace", {})
                    if ws.get("mode") != "git" or ws.get("lifecycle") not in ("merged", "archived", "cleaned"):
                        continue
                    age = datetime.now(timezone.utc) - datetime.fromisoformat(ws["updated"])
                    if age.days >= args.older_than:
                        try:
                            checkpoint.clean(f.parent, st, force=False)
                        except ValueError as exc:
                            print(f"Skipped {f.parent}: {exc}", file=sys.stderr)
                            continue
                        store.commit(f.parent, st)
            return 0

        if args.command == "verify":
            if args.vop == "approve":
                res = store.verify_approve(args.run, args.verify_id, expected_sha=args.sha, request_id=args.request_id)
                if not args.no_run and res.get("changed"):
                    res["run_result"] = runtime.run_verification(
                        args.run, args.verify_id, expected_sha=args.sha,
                        request_id=f"run:{args.request_id}" if args.request_id else None)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.vop == "waive":
                res = store.verify_waive(args.run, args.verify_id, expected_sha=args.sha, reason=args.reason, request_id=args.request_id)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.vop == "run":
                res = runtime.run_verification(args.run, args.verify_id, expected_sha=args.sha, request_id=args.request_id)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "helper":
            if args.hop == "add":
                brief = args.brief if args.brief is not None else store.read_body()
                res = runtime.helper_add(
                    args.run,
                    name=args.name,
                    provider_name=args.provider,
                    brief=brief,
                    workspace_mode=args.workspace,
                    model=args.model,
                    cmd_override=args.cmd_override,
                    sandbox=args.sandbox,
                    wt_root=wt_root,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.hop == "status":
                with store.locked(args.run):
                    st = store.load(args.run)
                    runtime.reconcile_helpers(args.run, st)
                    store.commit(args.run, st)
                helpers = observe._summarize_helpers(st)
                if args.as_json:
                    print(json.dumps(helpers, ensure_ascii=False, indent=2))
                else:
                    for h in helpers:
                        print(f"{h['name']:<16} {h['provider']:<10} {h['workspace_mode']:<9} {h['status']:<10} landed={h['landed']} files={len(h['files'])}")
            elif args.hop == "wait":
                names = [x.strip() for x in args.names.split(",") if x.strip()] if args.names else None
                res = runtime.helper_wait(args.run, names=names, timeout=args.timeout)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.hop == "diff":
                st = store.load(args.run)
                h = (st.get("helpers") or {}).get(args.name)
                if not h:
                    raise ValueError(f"Unknown helper: {args.name}")
                pp = h.get("patch_path")
                print(Path(pp).read_text(encoding="utf-8", errors="replace") if pp and Path(pp).exists() else "(no patch)")
            elif args.hop == "land":
                with store.locked(args.run):
                    st = store.load(args.run)
                    h = (st.get("helpers") or {}).get(args.name)
                    if not h:
                        raise ValueError(f"Unknown helper: {args.name}")
                    res = checkpoint.land_helper_patch(st, h)
                    store.audit(st, "helper_landed", name=args.name, files=res["files"])
                    store.commit(args.run, st)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.hop == "kill":
                res = runtime.helper_kill(args.run, args.name, remove_worktree=args.remove_worktree)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "partner":
            p_root = args.partner_root.expanduser().resolve() if args.partner_root else config.partner_root()
            if args.pop == "resolve":
                res = partner.resolve_partner(
                    p_root, args.owner_id, mode=args.mode, provider=args.provider, slot=args.slot
                )
            elif args.pop == "show":
                res = (
                    partner.list_owner_slots(p_root, args.owner_id)
                    if args.all_slots
                    else partner.show_partner(p_root, args.owner_id, slot=args.slot)
                )
            elif args.pop == "backflow":
                if args.bf_action == "list":
                    rec = partner.show_partner(p_root, args.owner_id, slot=args.slot)
                    res = rec["pending_backflow"] + rec["delivered_backflow"]
                elif args.bf_action == "resolve":
                    res = partner.resolve_backflow(
                        p_root, args.owner_id, args.note_id, slot=args.slot, batch_id=args.batch,
                        actor=args.actor, reason=args.reason, disposition=args.disposition,
                        evidence=args.evidence, resolved_run=args.resolved_run, resolved_sha=args.resolved_sha,
                    )
                else:
                    res = partner.requeue_backflow(
                        p_root, args.owner_id, args.note_id, slot=args.slot, batch_id=args.batch,
                        actor=args.actor, reason=args.reason, delivered_run=args.delivered_run, attempt=args.attempt,
                    )
            elif args.pop == "record-launch":
                res = partner.record_launch(
                    p_root,
                    args.owner_id,
                    kind=args.kind,
                    provider=args.provider,
                    session_id=args.session_id,
                    relay_run=args.relay_run,
                    task_ref=args.task_ref,
                    pid=args.pid,
                    status_file=args.status_file,
                    consume_handoff=args.consume_handoff,
                    consume_backflow=args.consume_backflow or bool(args.backflow_id),
                    backflow_ids=args.backflow_id, attempt=args.attempt,
                    slot=args.slot,
                )
            elif args.pop == "record-finish":
                res = partner.record_finish(
                    p_root,
                    args.owner_id,
                    kind=args.kind,
                    session_id=args.session_id,
                    relay_run=args.relay_run,
                    task_ref=args.task_ref,
                    backflow=args.backflow,
                    clear_active=args.clear_active,
                    slot=args.slot,
                )
            elif args.pop == "prepare-handoff":
                res = partner.prepare_handoff(
                    p_root,
                    old_owner=args.old_owner,
                    new_owner=args.new_owner,
                    summary=args.summary,
                    handoff_file=args.handoff_file,
                    provider=args.provider,
                    slot=args.slot,
                    all_slots=args.all_slots,
                )
            elif args.pop == "reset":
                res = partner.reset_partner(
                    p_root, args.owner_id, clear_handoff=args.clear_handoff, slot=args.slot
                )
            elif args.pop == "list-forks":
                res = partner.list_forks(p_root, owner_id=args.owner_id, slot=args.slot)
            else:
                raise ValueError(f"Unknown partner subcommand: {args.pop}")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "roles":
            source = roles.profile_path(args.profile)
            pre_ov, post_ov = roles.split_overrides_for_focus(args.override)
            prof = roles.load_profile(source, overrides=pre_ov if args.focus else args.override)
            rec = None
            if args.focus:
                prof, rec = weights.apply_focus_weights(prof, focus=args.focus, benchmarks_path=args.benchmarks)
                prof = prof.apply_overrides(post_ov)
            if args.rop == "save-default":
                if rec:
                    prof.benchmarks.default_focus = rec["focus"]
                if args.benchmarks:
                    if not rec:
                        weights.load_benchmarks(args.benchmarks)
                    prof.benchmarks.file = str(args.benchmarks.expanduser().resolve())
                if args.ask_focus is not None:
                    prof.benchmarks.ask_focus = args.ask_focus
                for role in (*prof.analysts, prof.executor, prof.reviewer):
                    spec = providers.get_provider(role.provider)
                    if role.stage == "execution" and spec["protocol"] == providers.HTTP_PROTOCOL:
                        raise ValueError("HTTP profiles require a tool CLI for execution")
                    role.env.clear()
                path = roles.save_profile(prof, args.output or config.roles_config_path())
                if args.as_json:
                    print(json.dumps({"path": str(path), "profile": prof.to_dict()}, ensure_ascii=False, indent=2))
                else:
                    print(f"Saved {path}")
                    print(f"default_focus={prof.benchmarks.default_focus}  ask_focus={str(prof.benchmarks.ask_focus).lower()}")
                    for role in prof.all_roles().values():
                        print(f"{role.role_id}  {role.provider}:{role.model or '-'}  effort={role.effort or '-'}")
            elif args.as_json:
                out = prof.summary_dict()
                out["source"] = str(source or "built-in default")
                if rec is not None:
                    out["weight_recommendation"] = rec
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(f"Source: {source or 'built-in default'}")
                print(roles.format_roles_table(prof))
                if rec is not None:
                    print(f"Benchmark focus applied: {rec['focus']} (snapshot={rec.get('snapshot_date') or '-'}, lead={prof.lead_analyst.role_id})")
            _mark_output(rec, notify=not args.as_json or args.rop == "save-default")
            return 0

        if args.command == "weights":
            if args.wop == "sync":
                result = weights.sync_benchmarks(source=args.source, url=args.url, output=args.output)
                print(json.dumps(result, ensure_ascii=False) if args.as_json else
                      f"Synced {result['synced']} models from {result['source']} to {result['output']}")
                return 0

            if args.wop == "check":
                path = roles.load_profile(args.profile).benchmarks.file if args.profile else args.benchmarks
                doc = weights.load_benchmarks(path)
                result = weights.check_benchmarks_freshness(doc, mark_checked=False, force=args.force)
                if args.as_json:
                    print(json.dumps(dict(result, source=doc["source"]), ensure_ascii=False))
                else:
                    print(result["message"] or f"as_of={result['as_of']} stale={result['stale']}")
                _mark_output(dict(doc, freshness=result))
                return 0
            if args.wop == "categories":
                prof_for_cat = roles.load_profile(args.profile, overrides=args.override) if args.profile is not None else None
                bpath = args.benchmarks or (prof_for_cat.benchmarks.file if prof_for_cat is not None else None)
                doc = weights.load_benchmarks(bpath)
                doc["freshness"] = weights.check_benchmarks_freshness(doc, mark_checked=False)
                previews = None
                if prof_for_cat is not None:
                    previews = {
                        cat: weights.recommend_weights(
                            prof_for_cat.analysts,
                            focus=cat,
                            benchmarks_path=bpath,
                            temperature=prof_for_cat.benchmarks.temperature,
                            min_weight=prof_for_cat.benchmarks.min_weight,
                            max_weight=prof_for_cat.benchmarks.max_weight,
                        )
                        for cat in weights.BENCHMARK_CATEGORIES
                    }
                if args.as_json:
                    payload = {
                        "snapshot_date": doc["meta"].get("snapshot_date"),
                        "source": doc["source"],
                        "categories": doc["categories"],
                    }
                    if previews is not None:
                        payload["previews"] = previews
                    payload["freshness"] = doc["freshness"]
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(weights.format_categories_table(doc, previews=previews))
                _mark_output(doc)
                return 0
            if args.wop == "show":
                doc = weights.load_benchmarks(args.benchmarks)
                doc["freshness"] = weights.check_benchmarks_freshness(doc, mark_checked=False)
                if args.as_json:
                    if args.model:
                        mk, entry = weights._lookup_model_entry(doc["models"], args.model)
                        if not mk or entry is None:
                            raise ValueError(f"Model {args.model!r} not found in benchmarks")
                        payload = {"source": doc["source"], "meta": doc["meta"], "model": mk, "scores": entry}
                    else:
                        payload = doc
                    payload["freshness"] = doc["freshness"]
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(weights.format_benchmarks_table(doc, focus=args.focus, model=args.model))
                _mark_output(doc)
                return 0
            if args.wop == "recommend":
                if args.models:
                    model_list = [m.strip() for m in args.models.split(",") if m.strip()]
                    rec = weights.recommend_for_models(
                        model_list,
                        focus=args.focus,
                        benchmarks_path=args.benchmarks,
                        temperature=args.temperature,
                        min_weight=args.min_weight,
                        max_weight=args.max_weight,
                    )
                else:
                    prof = roles.load_profile(args.profile, overrides=args.override)
                    rec = weights.recommend_weights(
                        prof.analysts,
                        focus=args.focus,
                        benchmarks_path=args.benchmarks or prof.benchmarks.file,
                        temperature=args.temperature if args.temperature is not None else prof.benchmarks.temperature,
                        min_weight=args.min_weight if args.min_weight is not None else prof.benchmarks.min_weight,
                        max_weight=args.max_weight if args.max_weight is not None else prof.benchmarks.max_weight,
                    )
                if args.as_json:
                    print(json.dumps(rec, ensure_ascii=False, indent=2))
                else:
                    print(weights.format_recommendation_table(rec))
                _mark_output(rec)
                return 0
            if args.wop == "update":
                res = weights.update_benchmarks(
                    from_json=args.from_json,
                    output=args.output,
                    base_path=args.base,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

        if args.command == "panel":
            sroot = args.state_root.expanduser().resolve() if args.state_root else config.relay_home()
            if args.nop == "init":
                res = panel.init_panel(
                    sroot,
                    mode=args.mode, min_debate_rounds=args.min_debate_rounds,
                    brief=args.brief,
                    repo=args.repo,
                    owner_id=args.owner_id,
                    profile=args.profile,
                    overrides=args.override,
                    focus=args.focus,
                    benchmarks_path=args.benchmarks,
                    verify_cmd=args.verify_cmd,
                    panel_id=args.panel_id,
                    approach_options=args.approaches or None,
                    default_approach_id=args.default_approach_id,
                )
            elif args.nop == "submit-r1":
                res = panel.submit_r1(
                    sroot,
                    args.panel_id,
                    role_id=args.role,
                    json_file=args.json_file, checked_by=args.checked_by,
                    session_id=args.session_id,
                )
            elif args.nop == "run-r1":
                role_list = [x.strip() for item in (args.roles or []) for x in item.split(",") if x.strip()]
                res = panel.run_r1(sroot, args.panel_id, role_ids=role_list or None)
            elif args.nop == "submit-round":
                res = panel.submit_round(sroot, args.panel_id, round_number=args.round_number,
                                         role_id=args.role, checked_by=args.checked_by,
                                         payload=json.loads(args.file.read_text(encoding="utf-8")))
            elif args.nop == "run-round":
                selected = [r.strip() for arg in args.roles or [] for r in arg.split(",") if r.strip()]
                res = panel.run_round(sroot, args.panel_id, round_number=args.round_number, role_ids=selected)
            elif args.nop == "arbitrate":
                res = panel.arbitrate(sroot, args.panel_id, auto_r2=args.auto_r2)
            elif args.nop == "challenge-r2":
                res = panel.challenge_r2(sroot, args.panel_id, response_file=args.response_file, checked_by=args.checked_by)
            elif args.nop == "resolve-escalation":
                res = panel.resolve_escalation(
                    sroot,
                    args.panel_id,
                    choice=args.choice,
                    note=args.note,
                    approach_id=args.approach_id,
                )
            elif args.nop == "lock-spec":
                res = panel.lock_spec(sroot, args.panel_id)
            elif args.nop in ("status", "show"):
                res = panel.panel_status(sroot, args.panel_id)
            else:
                raise ValueError(f"Unknown panel subcommand: {args.nop}")
            if args.as_json or args.nop in ("status", "show"):
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(summaries.panel_summary(sroot, args.nop, res, args.state_root))
            if args.nop == "init":
                _mark_output(res.get("weight_recommendation"), notify=True)
            return 0

        if args.command == "pipeline":
            sroot = args.state_root.expanduser().resolve() if args.state_root else config.relay_home()
            if args.xop == "execute":
                res = pipeline.execute_panel(
                    sroot,
                    args.panel_id,
                    repo=args.repo,
                    sandbox=args.sandbox,
                    verify_policy=args.verify_policy,
                    verify_cmd=args.verify_cmd,
                    timeout=args.timeout,
                    overrides=args.override,
                    relay_bin=args.relay_bin,
                )
            elif args.xop == "attach":
                res = pipeline.attach_panel(
                    sroot,
                    args.panel_id,
                    timeout=args.timeout,
                    relay_bin=args.relay_bin,
                )
            elif args.xop == "audit-delegation":
                res = pipeline.audit_delegation(
                    sroot,
                    args.panel_id,
                    relay_bin=args.relay_bin,
                )
            elif args.xop == "review":
                res = pipeline.review_panel(
                    sroot,
                    args.panel_id,
                    auto_approve_verify=args.auto_approve_verify,
                    auto_land=args.auto_land,
                    max_rounds=args.max_rounds,
                    commit_msg=args.commit_msg,
                    overrides=args.override,
                    timeout=args.timeout,
                    relay_bin=args.relay_bin,
                )
            elif args.xop == "status":
                res = pipeline.pipeline_status(sroot, args.panel_id, relay_bin=args.relay_bin)
            else:
                raise ValueError(f"Unknown pipeline subcommand: {args.xop}")
            if args.xop in ("execute", "review") and not args.as_json:
                print(summaries.pipeline_summary(res, args.state_root))
            else:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "serve":
            bound = args.run.resolve() if args.run else None
            if args.run_id is not None:
                if not server.RUN_ID_RE.fullmatch(args.run_id):
                    raise ValueError("Expected a run UUID")
                bound = (runs_root / args.run_id).resolve()
                if bound.parent != runs_root or bound.name != args.run_id or not (bound / "state.json").is_file():
                    raise ValueError("Unknown run UUID")
            if args.panel_control and (args.readonly or bound is not None):
                raise ValueError("--panel-control requires overview mode without --readonly")
            writable = (bound is not None or args.panel_control) and not args.readonly
            server.serve_forever(
                root=runs_root,
                bound_run=bound,
                writable=writable,
                port=args.port,
                open_browser=args.open_browser,
                panel_control=args.panel_control,
            )
            return 0

        if args.command == "demo":
            demo.run_demo(keep=args.keep)
            return 0
    except (ValueError, OSError, TimeoutError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
