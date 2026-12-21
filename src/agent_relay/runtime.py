"""Process runtime: 3-state liveness, scope/pgid cancel, daemon, helper subagents, out-of-lock verify."""
import errno
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import time
from uuid import uuid4

from . import checkpoint, config, providers, verification
from .store import (
    ConflictError, _check_idempotency, _record_idempotency, reconcile_verifications, current_verification,
    atomic_write,
    audit,
    board,
    bounded_text,
    commit,
    event,
    latest_delivery_event,
    load,
    locked,
    inject_steering,
    pending_steering,
    unresolved_steering,
    timestamp,
)

POLL_INTERVAL = 0.25
_SCOPE_SUPPORT_CACHE: bool | None = None


def scope_supported() -> bool:
    global _SCOPE_SUPPORT_CACHE
    if os.environ.get("RELAY_NO_SYSTEMD_SCOPE") == "1":
        return False
    if platform.system() != "Linux":
        return False
    if _SCOPE_SUPPORT_CACHE is not None:
        return _SCOPE_SUPPORT_CACHE
    if not (shutil.which("systemd-run") and shutil.which("systemctl")):
        _SCOPE_SUPPORT_CACHE = False
        return False
    try:
        proc = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--", "true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        _SCOPE_SUPPORT_CACHE = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _SCOPE_SUPPORT_CACHE = False
    return _SCOPE_SUPPORT_CACHE


def scope_active(unit: str | None) -> str:
    """Three-state systemd scope probe: 'active' | 'inactive' | 'unknown' (never masks query errors)."""
    if not unit or not shutil.which("systemctl"):
        return "unknown"
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True, text=True, timeout=5,
        )
        out = proc.stdout.strip()
        if out in ("active", "activating", "deactivating"):
            return "active"
        if out in ("inactive", "failed", "dead") and proc.returncode in (3, 4):
            return "inactive"
        return "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def scope_state(unit):
    return scope_active(unit)


def pid_identity(pid: int | None) -> str | None:
    """Cross-platform process start-time token (Linux /proc, macOS ps fallback)."""
    if not pid:
        return None
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            fields = stat_path.read_text().rsplit(")", 1)[1].split()
            return fields[19] if fields[0] != "Z" else None
        except (FileNotFoundError, IndexError, OSError):
            return None
    # Non-/proc fallback (macOS / BSD)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return f"perm-{pid}"
    try:
        # kill(pid, 0) also succeeds for unreaped children. Keep the same
        # start-time token for live processes and match Linux zombie handling.
        proc = subprocess.run(["ps", "-o", "state=", "-o", "lstart=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=3)
        fields = proc.stdout.split(maxsplit=1)
        if fields and fields[0].startswith("Z"):
            return None
        if len(fields) == 2:
            return fields[1].strip()
        # The process may have exited between kill and ps.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        return f"alive-{pid}"
    except (OSError, subprocess.SubprocessError):
        return f"alive-{pid}"


def process_liveness(record: dict) -> dict:
    """Three-state liveness report: status in ('alive', 'exited', 'unknown')."""
    pid = record.get("pid")
    unit = record.get("scope_unit")
    u_state = scope_state(unit) if unit else None
    p_id = pid_identity(pid)
    expected_pid_start = record.get("pid_start")
    pid_alive = bool(p_id is not None and (not expected_pid_start or p_id == expected_pid_start))
    if u_state == "active" or pid_alive:
        status = "alive"
    elif u_state == "unknown" and unit:
        status = "unknown"
    else:
        status = "exited"
    return dict(status=status, alive=status == "alive", pid_alive=pid_alive, scope_unit=unit, scope_state=u_state)


def _terminate_scope(unit, rid, grace):
    st = scope_state(unit)
    if st == "unknown":
        return dict(id=rid, mode="systemd_scope", unit=unit, terminated=False, status="unknown",
                    reason="systemctl query failed; process state unknown")
    if st == "inactive":
        return dict(id=rid, mode="systemd_scope", unit=unit, terminated=True, status="exited",
                    signal="already_exited")
    subprocess.run(
        ["systemctl", "--user", "kill", "--signal=SIGTERM", "--kill-who=all", unit],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    )
    deadline = time.monotonic() + max(0.0, float(grace))
    while time.monotonic() < deadline:
        cur = scope_state(unit)
        if cur == "inactive":
            return dict(id=rid, mode="systemd_scope", unit=unit, terminated=True, status="exited", signal="SIGTERM")
        if cur == "unknown":
            return dict(id=rid, mode="systemd_scope", unit=unit, terminated=False, status="unknown",
                        reason="scope state became unknown during SIGTERM")
        time.sleep(0.1)
    subprocess.run(
        ["systemctl", "--user", "kill", "--signal=SIGKILL", "--kill-who=all", unit],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    )
    kill_deadline = time.monotonic() + 2.0
    while time.monotonic() < kill_deadline:
        if scope_state(unit) == "inactive":
            return dict(id=rid, mode="systemd_scope", unit=unit, terminated=True, status="exited", signal="SIGKILL")
        time.sleep(0.1)
    final_st = scope_state(unit)
    return dict(id=rid, mode="systemd_scope", unit=unit, terminated=final_st == "inactive",
                status="exited" if final_st == "inactive" else final_st, signal="SIGKILL")


def terminate_process(record: dict, grace: float = 5.0) -> dict:
    """Hard-cancel a scoped process tree (Linux systemd) or best-effort pgid (macOS/non-systemd)."""
    rid = record.get("attempt_id") or record.get("helper_id") or record.get("verify_id")
    unit = record.get("scope_unit")
    if unit:
        try:
            return _terminate_scope(unit, rid, grace)
        except (OSError, subprocess.SubprocessError):
            return dict(id=rid, mode="systemd_scope", terminated=False, status="unknown",
                        reason="Scope signal failed, inspect manually")

    pgid = record.get("pgid")
    pid = record.get("pid")
    if record.get("pid_start") and pid_identity(pid) != record["pid_start"]:
        return dict(id=rid, mode="pgid_best_effort", terminated=False, status="unknown",
                    reason="Process identity changed")
    if pgid and pid and pid_identity(pid) is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return dict(id=rid, mode="pgid_best_effort", terminated=True, status="exited", signal="already_exited")
        deadline = time.monotonic() + max(0.0, float(grace))
        while time.monotonic() < deadline:
            if pid_identity(pid) is None:
                return dict(
                    id=rid, mode="pgid_best_effort", terminated=True, status="exited", signal="SIGTERM",
                    note="Best-effort process group termination; detached grandchildren may require manual cleanup.",
                )
            time.sleep(0.1)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(0.2)
        gone = pid_identity(pid) is None
        return dict(
            id=rid, mode="pgid_best_effort", terminated=gone, status="exited" if gone else "alive", signal="SIGKILL",
            note="Best-effort process group termination; detached grandchildren may require manual cleanup.",
        )

    return dict(id=rid, mode="none", unit=None, terminated=False, status="unknown",
                reason="no systemd scope or process group bound; manual cleanup required")


def _spawn_contained(argv: list[str], *, cwd: Path, env: dict, stdout, stderr, unit_prefix: str) -> tuple[subprocess.Popen, str | None, int | None]:
    resolved = shutil.which(argv[0], path=env.get("PATH"))
    if not resolved and not Path(argv[0]).is_file():
        raise FileNotFoundError(errno.ENOENT, "Install the tool CLI (Claude Code or Codex CLI), "
                                "fix PATH or set --worker-cmd. HTTP cannot execute tasks", argv[0])
    use_scope = scope_supported()
    unit = f"{unit_prefix}.scope" if use_scope else None
    spawn_argv = ["systemd-run", "--user", "--scope", f"--unit={unit}", "--quiet", "--", *argv] if use_scope else argv
    child = subprocess.Popen(
        spawn_argv, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
        cwd=str(cwd), env=env, start_new_session=not use_scope,
    )
    pgid = None if use_scope else child.pid
    return child, unit, pgid


def gate(state: dict) -> int:
    return state["events"][-1]["seq"]


def _build_worker_prompt(
    run: Path,
    state: dict,
    gate_seq: int,
    pending_steer: list[dict],
    stateless: bool,
    *,
    first_turn: bool = False,
) -> str:
    relay_cmd = f"{sys.executable} -m agent_relay.cli"
    lines = [
        f"You are acting as the '{state['worker']}' worker for agent-relay run {run.name}.",
        f"Board state: {run}/state.json | Human-readable board: {run}/board.md",
        f"Act ONLY for gate #{gate_seq}. When finished or blocked, post ONCE then exit immediately:",
        f"  printf '%s\\n' '<summary>' | {relay_cmd} post {run} --as worker --at {gate_seq} READY_FOR_REVIEW",
        f"(Or NEED_DECISION / BLOCKED; add --red if human decision is required for scope/policy.)",
    ]
    hp = state.get("helper_policy") or {}
    if hp.get("mode") in ("readonly", "worktree"):
        lines.append(
            f"Subagent helpers enabled (policy={hp['mode']}, max_concurrent={hp['max_concurrent']}): "
            f"you may delegate parallel subtasks via `{relay_cmd} helper add {run} --name <n> --provider <p> "
            f"--workspace inherit|worktree --brief '...'`, wait with `helper wait`, and integrate with `helper land`."
        )
    if first_turn:
        pmeta = state.get("partner") or {}
        handoff = pmeta.get("inherit_handoff") if isinstance(pmeta, dict) else None
        backflows = pmeta.get("backflow_notes") if isinstance(pmeta, dict) else None
        if handoff or backflows:
            lines.append("")
            lines.append("## Partner Context")
            if isinstance(handoff, dict):
                bits = [f"Inherited handoff from {handoff.get('from_owner_id') or 'previous owner'}"]
                if handoff.get("from_session_id"):
                    bits.append(f"previous_session={handoff['from_session_id']}")
                if handoff.get("handoff_file"):
                    bits.append(f"handoff_file={handoff['handoff_file']}")
                lines.append("- " + " | ".join(bits))
                if handoff.get("summary"):
                    lines.append(f"- Handoff summary: {handoff['summary']}")
            if backflows:
                lines.append("Recent parallel fork summaries (backflow):")
                for bf in backflows:
                    if isinstance(bf, dict):
                        ts = bf.get("time") or ""
                        bsid = bf.get("session_id") or ""
                        summ = bf.get("summary") or ""
                        tag = f"{bf.get('id', '')} [{ts} {bsid}]".strip()
                        lines.append(f"- {tag} {summ}".strip())
                    else:
                        lines.append(f"- {bf}")
    if stateless:
        lines.extend(["", "## Current Board Context (Stateless Handoff)", board(state)[:8000]])
    if pending_steer:
        lines.append("")
        lines.append("## User Steering Notes (unresolved)")
        lines.append(
            'On READY_FOR_REVIEW repeat --steer-disposition for each note, e.g. '
            """--steer-disposition '{"id":"st-1","disposition":"adopted","evidence":"file or test"}'. """
            'Use "rejected" or "deferred" with "reason" for reviewer/user confirmation.'
        )
        for item in pending_steer:
            lines.append(f"- [{item['id']} {item.get('time', '')}] {item['body']}")
    return "\n".join(lines) + "\n"


def claim_attempt(run: Path, state: dict, role: str = "worker") -> dict:
    aid = str(uuid4())
    directory = run / "attempts" / aid
    directory.mkdir(parents=True, exist_ok=False)
    part = (state.get("participants") or {}).get(role) or {}
    prov_name = part.get("provider") or (state.get("config") or {}).get("provider") or state.get("worker") or "codex"
    try:
        prov_spec = providers.get_provider(prov_name)
    except ValueError:
        prov_spec = providers.get_provider("generic")
    can_resume = bool((prov_spec.get("capabilities") or {}).get("resume"))
    raw_expected = part.get("session_id") or (state.get("session_id") if role == "worker" else None)
    raw_fork_from = part.get("fork_from_session")
    expected = raw_expected if can_resume else None
    fork_from = raw_fork_from if not expected else None
    if expected:
        session_mode = "resume"
    elif fork_from:
        session_mode = "fork"
    else:
        session_mode = "new"
    attempt = dict(
        attempt_id=aid,
        gate_seq=gate(state),
        attempt_dir=str(directory),
        role=role,
        provider=prov_name,
        status="claimed",
        delivery="uncertain",
        expected=expected,
        fork_from=fork_from,
        session_mode=session_mode,
    )
    state.setdefault("attempts", []).append(attempt)
    audit(state, "dispatch", attempt_id=aid, role=role, provider=attempt["provider"], session_mode=session_mode)
    commit(run, state)
    return attempt


def _extra_writable_roots(state: dict, cwd: Path) -> list[Path]:
    """Collect extra writable directories required by workspace-write sandboxes (e.g., Git common dir)."""
    roots: list[Path] = []
    ws = state.get("workspace") or {}
    if ws.get("mode") == "git":
        common: Path | None = None
        repo_raw = ws.get("repo")
        if repo_raw:
            repo_path = Path(repo_raw)
            if repo_path.exists():
                try:
                    raw = os.fsdecode(checkpoint.git(repo_path, "rev-parse", "--git-common-dir")).strip()
                    if raw:
                        cand = Path(raw)
                        if not cand.is_absolute():
                            cand = repo_path / cand
                        cand = cand.resolve()
                        if cand.is_dir():
                            common = cand
                except (OSError, ValueError, subprocess.SubprocessError):
                    fallback = (repo_path / ".git").resolve()
                    if fallback.is_dir():
                        common = fallback
        if common is None:
            common = providers.detect_git_common_dir(cwd)
        if common is not None and common.exists():
            roots.append(common)
    return roots


def launch_attempt(run: Path, aid: str) -> None:
    with locked(run):
        state = load(run)
        a = next(x for x in state["attempts"] if x["attempt_id"] == aid)
        if a["status"] != "claimed":
            return
        if state["next"] != a["role"] or gate(state) != a["gate_seq"]:
            a["status"] = "aborted_before_start"
            audit(state, a["status"], attempt_id=aid)
            commit(run, state)
            return
        d = Path(a["attempt_dir"])
        cfg = state["config"]
        role = a["role"]
        part = state.setdefault("participants", {}).setdefault(role, {})
        prov_name = part.get("provider") or cfg.get("provider") or "codex"
        prov_spec = providers.get_provider(prov_name)
        can_resume = bool(prov_spec["capabilities"].get("resume"))
        resume_sid = a["expected"] if (can_resume and a.get("expected")) else None
        fork_sid = a.get("fork_from") if not resume_sid else None
        pending = pending_steering(state) if role == "worker" else []
        first_turn = a["gate_seq"] == 1 and not state.get("checkpoints")
        prompt = _build_worker_prompt(
            run,
            state,
            a["gate_seq"],
            unresolved_steering(state) if role == "worker" else [],
            stateless=not (resume_sid or fork_sid),
            first_turn=first_turn,
        )
        prompt_file = d / "prompt.md"
        final_file = d / "final.md"
        atomic_write(prompt_file, prompt)

        cwd = Path(cfg["cwd"])
        extra_roots = _extra_writable_roots(state, cwd)
        try:
            argv, child_env, safe_meta = providers.build_launch_spec(
                provider_name=prov_name,
                prompt=prompt,
                prompt_file=prompt_file,
                final_file=final_file,
                run_dir=run,
                cwd=cwd,
                sandbox=cfg.get("sandbox", "workspace-write"),
                model=part.get("model") or cfg.get("model"),
                effort=part.get("effort") or cfg.get("effort"),
                cmd_override=part.get("cmd") or cfg.get("cmd"),
                extra_args=cfg.get("args") or [],
                resume_session_id=resume_sid,
                fork_from_session=fork_sid,
                extra_env={
                    "RELAY_HELPER_DEPTH": "0",
                    "RELAY_ATTEMPT_ID": aid,
                    "RELAY_GATE_SEQ": str(a["gate_seq"]),
                },
                extra_writable_roots=extra_roots,
            )
            unit_prefix = f"relay-{run.name[:8]}-{aid[:8]}"
            with (d / "events.jsonl").open("w") as out, (d / "stderr.log").open("w") as err:
                child, unit, pgid = _spawn_contained(argv, cwd=cwd, env=child_env, stdout=out, stderr=err, unit_prefix=unit_prefix)
        except (OSError, ValueError) as exc:
            reason = f"Failed to start worker: {exc}"
            with (d / "stderr.log").open("a") as err:
                print(config.redact_secrets(reason), file=err, flush=True)
            if a.get("fork_from"):
                part["last_failed_fork_from"] = a["fork_from"]
                part["fork_from_session"] = None
                part["session_id"] = None
                state.pop("session_id", None)
            a.update(status="failed_to_start", delivery="failed", resumable=False, scope_unit=None)
            audit(state, "failed_to_start", attempt_id=aid, reason=config.redact_secrets(reason))
            escalate(state, config.redact_secrets(reason), d / "stderr.log")
            commit(run, state)
            return

        # Persist ONLY redacted/safe metadata — never secrets
        a.update(
            status="running",
            delivery="sent",
            pid=child.pid,
            pid_start=pid_identity(child.pid),
            pgid=pgid,
            scope_unit=unit,
            stream_format=safe_meta["stream_format"],
            model=safe_meta["model"],
            sandbox=safe_meta["sandbox"],
            forked=safe_meta.get("forked", False),
            launcher=os.getpid(),
            launcher_start=pid_identity(os.getpid()),
            started_at=timestamp(),
        )
        if pending:
            a["delivered_steering"] = inject_steering(state, pending, aid, a["gate_seq"])
        audit(state, "started", attempt_id=aid, provider=prov_name)
        commit(run, state)

    code = child.wait()
    stream_info = providers.inspect_stream(a.get("stream_format", "auto"), d / "events.jsonl")
    if stream_info["final_text"] and not (d / "final.md").exists():
        atomic_write(d / "final.md", stream_info["final_text"] + "\n")
    receipt = dict(
        attempt_id=aid,
        gate_seq=a["gate_seq"],
        exit_code=code,
        session_id=stream_info["session_id"],
        stream_error=stream_info["error_message"] if stream_info["is_error"] else None,
        finished_at=timestamp(),
        final_path=str(d / "final.md"),
        stderr_path=str(d / "stderr.log"),
    )
    atomic_write(d / "receipt.json", json.dumps(receipt, ensure_ascii=False, indent=2))


def escalate(state: dict, reason: str, evidence) -> None:
    state.update(next="user", issue=f"{reason} · {evidence}")
    audit(state, "escalated", reason=reason, evidence=str(evidence))


# ---------- Helper subagents (depth=1, inherit or worktree) ----------

def helper_add(
    run: Path,
    *,
    name: str,
    provider_name: str,
    brief: str,
    workspace_mode: str = "inherit",
    model: str | None = None,
    cmd_override: str | None = None,
    sandbox: str | None = None,
    wt_root: Path | None = None,
) -> dict:
    if int(os.environ.get("RELAY_HELPER_DEPTH", "0")) >= 1:
        raise ValueError("Recursive helper spawning is disabled (max depth=1)")
    if not name or not all(c.isalnum() or c in "-_" for c in name) or len(name) > 40:
        raise ValueError("Helper name must be 1–40 chars of [a-zA-Z0-9_-]")
    if workspace_mode not in ("inherit", "worktree"):
        raise ValueError("workspace_mode must be 'inherit' or 'worktree'")
    brief = bounded_text(brief)
    prov_spec = providers.get_provider(provider_name)

    with locked(run):
        state = load(run)
        if state["next"] in ("closed", "user"):
            raise ConflictError(f"Cannot spawn helper while run is {state['next']}")
        hp = state.get("helper_policy") or {"mode": "off", "max_concurrent": 3, "max_total": 6, "timeout_sec": 600}
        if hp["mode"] == "off":
            raise ValueError("Helpers are disabled for this run (--helper-policy off)")
        if hp["mode"] == "readonly" and workspace_mode != "inherit":
            raise ValueError("Helper policy is 'readonly'; only --workspace inherit is permitted")
        helpers = state.setdefault("helpers", {})
        if name in helpers:
            raise ConflictError(f"Helper {name!r} already exists in this run")
        running_n = sum(1 for h in helpers.values() if h.get("status") in ("claimed", "running"))
        if running_n >= hp["max_concurrent"]:
            raise ConflictError(f"Max concurrent helpers reached ({hp['max_concurrent']})")
        if len(helpers) >= hp["max_total"]:
            raise ConflictError(f"Max total helpers reached ({hp['max_total']})")

        hid = str(uuid4())
        hdir = run / "helpers" / name
        hdir.mkdir(parents=True, exist_ok=False)

        parent_ws = state.get("workspace") or {}
        if workspace_mode == "worktree":
            hwt, base_sha = checkpoint.create_helper_worktree(run, state, hid, wt_root or config.worktree_root())
            cwd = hwt
        else:
            cwd = Path(parent_ws.get("worktree_path") or (state.get("config") or {}).get("cwd") or state["scope_root"])
            hwt, base_sha = None, parent_ws.get("current") or parent_ws.get("base_commit")

        eff_sandbox = sandbox or ("safe" if workspace_mode == "inherit" else (state.get("config") or {}).get("sandbox", "workspace-write"))
        report_path = hdir / "report.md"
        helper_prompt = (
            f"You are helper subagent '{name}' (depth=1) assisting the lead worker of relay run {run.name}.\n"
            f"Workspace mode: {workspace_mode} (cwd: {cwd}).\n"
            f"Do NOT post to the main relay board and do NOT spawn further helpers.\n"
            f"Write your concise findings/summary to: {report_path}\n\n"
            f"## Assigned Subtask\n{brief}\n"
        )
        prompt_file = hdir / "prompt.md"
        atomic_write(prompt_file, helper_prompt)

        rec = dict(
            helper_id=hid,
            name=name,
            parent_gate_seq=gate(state),
            parent_attempt_id=os.environ.get("RELAY_ATTEMPT_ID"),
            provider=provider_name,
            model=model or prov_spec.get("default_model"),
            cmd_override=cmd_override,
            sandbox=eff_sandbox,
            stream_format=prov_spec["stream_format"],
            workspace_mode=workspace_mode,
            cwd=str(cwd),
            worktree_path=str(hwt) if hwt else None,
            base_commit=base_sha,
            head_commit=None,
            helper_dir=str(hdir),
            report_path=str(report_path),
            patch_path=None,
            files=[],
            landed=False,
            landed_at=None,
            status="claimed",
            pid=None,
            pgid=None,
            scope_unit=None,
            started_at=None,
            finished_at=None,
            exit_code=None,
            timeout_sec=hp["timeout_sec"],
            brief_preview=brief[:160],
            error=None,
        )
        helpers[name] = rec
        audit(state, "helper_add", name=name, helper_id=hid, provider=provider_name, workspace=workspace_mode)
        commit(run, state)

    # Spawn detached launcher for helper
    launcher_env = providers.ensure_pythonpath(dict(os.environ))
    with (hdir / "launcher.log").open("a") as log:
        p = subprocess.Popen(
            [sys.executable, "-m", "agent_relay.runtime", "helper", str(run), name],
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            env=launcher_env,
        )
    Thread(target=p.wait, daemon=True).start()
    until = time.monotonic() + 5.0
    while p.returncode is None and time.monotonic() < until:
        with locked(run):
            cur = load(run)["helpers"][name]
            if cur["status"] != "claimed":
                return cur
        time.sleep(0.05)
    return load(run)["helpers"][name]


def _launch_helper(run: Path, name: str) -> None:
    with locked(run):
        state = load(run)
        h = state["helpers"][name]
        if h["status"] != "claimed":
            return
        if state["next"] in ("closed", "user"):
            h["status"] = "cancelled"
            h["finished_at"] = timestamp()
            commit(run, state)
            return
        hdir = Path(h["helper_dir"])
        prompt_file = hdir / "prompt.md"
        report_file = Path(h["report_path"])
        prompt = prompt_file.read_text(encoding="utf-8")
        helper_cwd = Path(h["cwd"])
        extra_roots = _extra_writable_roots(state, helper_cwd)
        try:
            argv, child_env, safe_meta = providers.build_launch_spec(
                provider_name=h["provider"],
                prompt=prompt,
                prompt_file=prompt_file,
                final_file=report_file,
                run_dir=run,
                cwd=helper_cwd,
                sandbox=h["sandbox"],
                model=h.get("model"),
                cmd_override=h.get("cmd_override"),
                extra_env={"RELAY_HELPER_DEPTH": "1", "RELAY_HELPER_NAME": name},
                extra_writable_roots=extra_roots,
            )
            unit_prefix = f"relay-{run.name[:8]}-h-{h['helper_id'][:8]}"
            with (hdir / "events.jsonl").open("w") as out, (hdir / "stderr.log").open("w") as err:
                child, unit, pgid = _spawn_contained(
                    argv, cwd=Path(h["cwd"]), env=child_env, stdout=out, stderr=err, unit_prefix=unit_prefix
                )
        except (OSError, ValueError) as exc:
            h.update(status="failed", error=config.redact_secrets(str(exc)), finished_at=timestamp())
            commit(run, state)
            return

        h.update(
            status="running",
            pid=child.pid,
            pid_start=pid_identity(child.pid),
            pgid=pgid,
            scope_unit=unit,
            launcher=os.getpid(),
            launcher_start=pid_identity(os.getpid()),
            started_at=timestamp(),
            stream_format=safe_meta["stream_format"],
        )
        commit(run, state)

    timed_out = False
    try:
        code = child.wait(timeout=h.get("timeout_sec", 600))
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_process(h, grace=3.0)
        code = child.wait()

    stream_info = providers.inspect_stream(h.get("stream_format", "auto"), hdir / "events.jsonl")
    if stream_info["final_text"] and not report_file.exists():
        atomic_write(report_file, stream_info["final_text"] + "\n")
    receipt = dict(
        helper_id=h["helper_id"],
        name=name,
        exit_code=code,
        timed_out=timed_out,
        stream_error=stream_info["error_message"] if stream_info["is_error"] else None,
        finished_at=timestamp(),
    )
    atomic_write(hdir / "receipt.json", json.dumps(receipt, ensure_ascii=False, indent=2))
    with locked(run):
        state = load(run)
        reconcile_helpers(run, state)
        commit(run, state)


def reconcile_helpers(run: Path, state: dict) -> None:
    for name, h in state.get("helpers", {}).items():
        if h.get("status") not in ("claimed", "running"):
            continue
        hdir = Path(h["helper_dir"])
        rpath = hdir / "receipt.json"
        if rpath.exists():
            try:
                r = json.loads(rpath.read_text(encoding="utf-8"))
                h["exit_code"] = r.get("exit_code")
                h["finished_at"] = r.get("finished_at") or timestamp()
                if h.get("workspace_mode") == "worktree":
                    try:
                        diff_res = checkpoint.capture_helper_diff(run, state, h, hdir)
                        h["head_commit"] = diff_res["head_commit"]
                        h["files"] = diff_res["files"]
                        h["patch_path"] = diff_res["patch_path"]
                    except Exception as exc:
                        h["error"] = f"diff capture failed: {exc}"
                if r.get("timed_out"):
                    h["status"] = "failed"
                    h["error"] = f"Timed out after {h.get('timeout_sec')}s"
                elif r.get("stream_error"):
                    h["status"] = "failed"
                    h["error"] = r["stream_error"]
                elif r.get("exit_code") == 0:
                    h["status"] = "completed"
                else:
                    h["status"] = "failed"
                    h["error"] = h.get("error") or f"Exited with code {r.get('exit_code')}"
            except (ValueError, OSError) as exc:
                h["status"] = "failed"
                h["error"] = f"Invalid helper receipt: {exc}"
        elif h.get("status") == "running" and h.get("launcher_start") and pid_identity(h.get("launcher")) == h["launcher_start"]:
            continue
        elif h.get("status") == "running":
            live = process_liveness(h)
            if live["status"] == "exited":
                h["status"] = "failed"
                h["error"] = "Helper launcher exited without receipt"
                h["finished_at"] = timestamp()


def helper_wait(run: Path, names: list[str] | None = None, timeout: int = 600) -> dict:
    deadline = time.monotonic() + max(0, timeout)
    while True:
        with locked(run):
            state = load(run)
            reconcile_helpers(run, state)
            commit(run, state)
            helpers = state.get("helpers", {})
            targets = names if names else list(helpers.keys())
            missing = [n for n in targets if n not in helpers]
            if missing:
                raise ValueError(f"Unknown helper(s): {', '.join(missing)}")
            pending = [n for n in targets if helpers[n]["status"] in ("claimed", "running")]
            if not pending:
                return {n: helpers[n] for n in targets}
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for helper(s): {', '.join(pending)}")
        time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))


def helper_kill(run: Path, name: str, *, remove_worktree: bool = False, grace: float = 3.0) -> dict:
    with locked(run):
        state = load(run)
        if name not in state.get("helpers", {}):
            raise ValueError(f"Unknown helper: {name}")
        h = dict(state["helpers"][name])
    term = terminate_process(h, grace=grace) if h.get("status") == "running" else None
    with locked(run):
        state = load(run)
        rec = state["helpers"][name]
        if rec["status"] in ("claimed", "running"):
            rec["status"] = "cancelled"
            rec["finished_at"] = timestamp()
        if remove_worktree and rec.get("workspace_mode") == "worktree":
            checkpoint.remove_helper_worktree(state["workspace"]["repo"], state["id"], rec)
            rec["worktree_path"] = None
        audit(state, "helper_kill", name=name, terminated=bool(term and term["terminated"]))
        commit(run, state)
        return dict(helper=rec, termination=term)


# ---------- Out-of-lock Verification Runner (off / ask / auto) ----------

def run_verification(run: Path, verify_id: str, *, expected_sha: str | None = None,
                     report_execution: bool = False, request_id: str | None = None) -> dict:
    """Execute an approved/queued verification command OUTSIDE the board lock on its locked SHA."""
    with locked(run):
        state = load(run)
        reconcile_verifications(run, state)
        cached = _check_idempotency(state, request_id, "verify_run", verify_id=verify_id,
                                    expected_sha=expected_sha, report_execution=report_execution)
        if cached is not None:
            return cached
        v = next((x for x in state.get("verifications", []) if x["verify_id"] == verify_id), None)
        if not v:
            raise ValueError(f"Unknown verification ID: {verify_id}")
        if expected_sha is not None and v["checkpoint_sha"] != expected_sha:
            raise ConflictError("Verification SHA mismatch")
        if not current_verification(state, v) or state["next"] == "closed":
            raise ConflictError("Stale verification delivery")
        if v["status"] != "queued":
            result = dict(v, executed=False) if report_execution else dict(v)
            if request_id:
                _record_idempotency(state, request_id, result)
                commit(run, state)
            return result
        cfg = state.get("verify_config") or {}
        if any(v[k] != cfg.get(k) for k in ("cmd", "policy", "timeout_sec", "config_digest")):
            raise ConflictError("Verification configuration changed")
        ws = state.get("workspace")
        if not ws or ws.get("mode") != "git":
            raise ValueError("Verification requires a Git workspace")
        aid = str(uuid4())
        vdir = run / "verifications" / f"{verify_id}_{aid[:8]}"
        vdir.mkdir(parents=True, exist_ok=True)
        v["status"] = "running"
        v["attempts"].append(dict(attempt_id=aid, started_at=timestamp(), status="running",
                                  owner_pid=os.getpid(), owner_start=pid_identity(os.getpid()), request_id=request_id))
        v["log_path"] = str(vdir / "verify.log")
        audit(state, "verify_started", verify_id=verify_id, attempt_id=aid, sha=v["checkpoint_sha"][:8])
        commit(run, state)
        sha = v["checkpoint_sha"]
        cmd = v["cmd"]
        timeout_sec = v["timeout_sec"]
        repo = Path(ws["repo"])

    def started(pid):
        with locked(run):
            current = load(run)
            rec = next(x for x in current["verifications"] if x["verify_id"] == verify_id)
            if rec != v:
                raise ConflictError("Verification attempt changed")
            rec["attempts"][-1].update(pid=pid, pid_start=pid_identity(pid))
            commit(run, current)

    # Execute completely outside board lock in an isolated detached temp worktree with sanitized env
    log_path = vdir / "verify.log"
    temp_wt = Path(tempfile.mkdtemp(prefix=f"relay_verify_{verify_id}_", dir=str(config.temp_dir())))
    outcome = "unknown"
    exit_code = None
    summary_err = None
    try:
        checkpoint.git(repo, "worktree", "add", "--detach", str(temp_wt), sha)
        result = verification.execute(temp_wt, cmd, timeout_sec, log_path, started=started)
        outcome, exit_code = result["outcome"], result["exit_code"]
        summary_err = result.get("error")
    except Exception as exc:
        outcome = "env_error"
        summary_err = f"Verification setup error ({type(exc).__name__})"
        log_path.write_text(summary_err + "\n", encoding="utf-8")
    finally:
        try:
            checkpoint.git(repo, "worktree", "remove", "--force", str(temp_wt))
        except Exception:
            shutil.rmtree(temp_wt, ignore_errors=True)
            try:
                checkpoint.git(repo, "worktree", "prune")
            except Exception:
                pass

    # Re-acquire short lock to record outcome; stale SHA results are archived without advancing gates
    with locked(run):
        state = load(run)
        v = next(x for x in state["verifications"] if x["verify_id"] == verify_id)
        now = timestamp()
        if v["status"] != "running" or v["attempts"][-1]["attempt_id"] != aid:
            raise ConflictError("Verification attempt changed")
        v["status"] = outcome
        v["outcome"] = outcome
        v["exit_code"] = exit_code
        v["log_path"] = str(log_path)
        v["finished_at"] = now
        if summary_err:
            v["error"] = summary_err
        for att in v["attempts"]:
            if att["attempt_id"] == aid:
                att.update(status=outcome, exit_code=exit_code, finished_at=now)
        latest_del = latest_delivery_event(state)
        is_current = bool(
            latest_del
            and current_verification(state, v)
            and latest_del.get("checkpoint_sha") == sha
            and state["events"][-1]["seq"] == latest_del["seq"]
            and state["next"] == "reviewer"
        )
        audit(state, "verify_finished", verify_id=verify_id, sha=sha[:8], outcome=outcome, is_current=is_current)

        # In auto mode: only clear test_failed on current delivery triggers automatic bounded REVISE;
        # env_error / timeout / unknown escalate cleanly to user.
        if is_current and v["policy"] == "auto":
            tail_txt = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else ""
            if outcome == "test_failed":
                if state["used"] < state["limit"]:
                    state["used"] += 1
                    body = (
                        f"Automated verification ({verify_id}, sha={sha[:8]}) failed (exit={exit_code}).\n"
                        f"Log: {log_path}\n\n{tail_txt}"
                    )[:12000]
                    ev = event(state["events"][-1]["seq"] + 1, "reviewer", "REVISE", body)
                    state["events"].append(ev)
                    state["next"] = "worker"
                else:
                    escalate(state, f"Verification {verify_id} failed and feedback limit reached", log_path)
            elif outcome in ("env_error", "timeout", "unknown"):
                escalate(state, f"Verification {verify_id} ended with {outcome}", log_path)
        result = dict(v, executed=True) if report_execution else dict(v)
        _record_idempotency(state, request_id, result)
        commit(run, state)
        return result


def _sync_partner_after_attempt(run: Path, state: dict, part: dict, sid: str, smode: str) -> None:
    pmeta = state.get("partner")
    if not isinstance(pmeta, dict) or not pmeta.get("owner_id"):
        return
    from . import partner as partner_mod

    p_root = Path(pmeta["partner_root"]) if pmeta.get("partner_root") else config.partner_root()
    owner_id = str(pmeta["owner_id"])
    slot = str(pmeta.get("slot") or partner_mod.DEFAULT_SLOT)
    kind = pmeta.get("kind") or ("fork" if smode == "fork" or part.get("session_origin") == "partner_fork" else "main")
    try:
        if smode == "fork" or kind == "fork":
            partner_mod.record_launch(p_root, owner_id, kind="fork", session_id=sid, slot=slot)
        elif smode == "new" and kind == "main":
            partner_mod.record_launch(
                p_root,
                owner_id,
                kind="main",
                provider=part.get("provider"),
                session_id=sid,
                relay_run=str(Path(run).resolve()),
                slot=slot,
            )
    except (OSError, ValueError):
        pass


def _valid_session_str(sid) -> str | None:
    if not isinstance(sid, str):
        return None
    s = sid.strip()
    if not s or s.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return None
    return s


def reconcile(run: Path, state: dict) -> None:
    reconcile_verifications(run, state)
    reconcile_helpers(run, state)
    for a in state.get("attempts", []):
        if a["status"] not in ("claimed", "running"):
            continue
        d = Path(a["attempt_dir"])
        receipt = d / "receipt.json"
        reason = None
        evidence = d
        role = a.get("role", "worker")
        part = state.setdefault("participants", {}).setdefault(role, {})
        prov_spec = providers.get_provider(part.get("provider") or (state.get("config") or {}).get("provider") or "codex")
        requires_sid = bool(prov_spec["capabilities"].get("resume") and prov_spec["protocol"] == "codex_exec")
        smode = a.get("session_mode") or ("fork" if a.get("fork_from") else ("resume" if a.get("expected") else "new"))

        if receipt.exists():
            try:
                r = json.loads(receipt.read_text(encoding="utf-8"))
                if (r["attempt_id"], r["gate_seq"]) != (a["attempt_id"], a["gate_seq"]):
                    raise ValueError("Wrong receipt")
                clean_sid = _valid_session_str(r.get("session_id"))
                stream_err = r.get("stream_error")
                if a.get("cancelled"):
                    a.update(status="cancelled", delivery="sent", exit_code=r["exit_code"], resumable=False)
                    if smode == "fork" and a.get("fork_from"):
                        part["last_failed_fork_from"] = a["fork_from"]
                        part["fork_from_session"] = None
                        part["session_id"] = None
                        state.pop("session_id", None)
                else:
                    if r["exit_code"] != 0:
                        reason = f"Worker exited {r['exit_code']}"
                        evidence = d / "stderr.log"
                    elif stream_err:
                        reason = f"Provider error: {stream_err}"
                        evidence = d / "events.jsonl"
                    elif smode == "fork":
                        if not clean_sid or clean_sid == a.get("fork_from"):
                            reason = "Fork failed: missing new session ID or reused parent session ID"
                    elif smode == "resume":
                        if (requires_sid or a.get("expected")) and (
                            not clean_sid or (a.get("expected") and clean_sid != a["expected"])
                        ):
                            reason = "Missing or conflicting session ID"
                    elif requires_sid and not clean_sid:
                        reason = "Missing or conflicting session ID"

                    if reason:
                        part["session_id"] = None
                        state.pop("session_id", None)
                        if smode == "fork":
                            part["last_failed_fork_from"] = a.get("fork_from")
                            part["fork_from_session"] = None
                            a["fork_failed"] = True
                    elif smode == "fork" and clean_sid:
                        part["session_id"] = clean_sid
                        state["session_id"] = clean_sid
                        part["forked_from_session"] = a.get("fork_from")
                        part["fork_from_session"] = None
                        part["session_origin"] = "partner_fork"
                        a["resolved_session_id"] = clean_sid
                        _sync_partner_after_attempt(run, state, part, clean_sid, smode)
                    elif smode == "resume" and clean_sid:
                        part["session_id"] = clean_sid
                        state["session_id"] = clean_sid
                        a["resolved_session_id"] = clean_sid
                    elif clean_sid:
                        part["session_id"] = clean_sid
                        state["session_id"] = clean_sid
                        if not part.get("session_origin"):
                            part["session_origin"] = "relay_new"
                        a["resolved_session_id"] = clean_sid
                        _sync_partner_after_attempt(run, state, part, clean_sid, smode)

                    a.update(
                        status="finished",
                        delivery="sent",
                        exit_code=r["exit_code"],
                        resumable=reason is None and bool(clean_sid),
                    )
                    if gate(state) == a["gate_seq"]:
                        reason = reason or f"Worker exited {r['exit_code']} without advancing gate"
            except (ValueError, TypeError, KeyError, OSError) as exc:
                reason = f"Invalid receipt: {exc}"
                a["status"] = "uncertain"
                if smode == "fork" and a.get("fork_from"):
                    part["last_failed_fork_from"] = a["fork_from"]
                    part["fork_from_session"] = None
                    part["session_id"] = None
                    state.pop("session_id", None)
        elif a["status"] == "running" and a.get("launcher_start") and pid_identity(a.get("launcher")) == a["launcher_start"]:
            continue
        else:
            a["status"] = "uncertain"
            reason = "Uncertain dispatch or missing launcher receipt"
            if smode == "fork" and a.get("fork_from"):
                part["last_failed_fork_from"] = a["fork_from"]
                part["fork_from_session"] = None
                part["session_id"] = None
                state.pop("session_id", None)
        audit(state, "reconciled", attempt_id=a["attempt_id"], reason=reason)
        if reason and state["next"] not in ("user", "closed"):
            escalate(state, reason, evidence)
        commit(run, state)


def remaining(deadline: float | None, interval: float) -> float:
    if deadline is None:
        return interval
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Daemon expired. Reattach to the same run.")
    return min(left, interval)


def step(run: Path, deadline: float | None = None) -> bool:
    verify_to_run = None
    with locked(run):
        s = load(run)
        if not s.get("config"):
            raise ValueError("daemon requires an automatic run config")
        reconcile(run, s)
        # Check if any queued verification is ready (runs out-of-lock before notifying reviewer)
        queued_v = [v for v in s.get("verifications", []) if v.get("status") == "queued" and current_verification(s, v)]
        if queued_v and s["next"] not in ("closed", "user"):
            verify_to_run = queued_v[-1]["verify_id"]
        else:
            active = any(a["status"] == "running" for a in s.get("attempts", []))
            if s["next"] in ("closed", "user"):
                return active
            if s["next"] == "worker":
                if active:
                    return True
                a = claim_attempt(run, s, role="worker")
                action = "launch"
            else:
                # If a verification is pending_approval on current SHA, still allow reviewer notify
                rev_part = (s.get("participants") or {}).get("reviewer") or {}
                notifier = rev_part.get("notifier")
                if not notifier or notifier.get("type") == "manual":
                    return True
                seq = str(gate(s))
                notes = s.setdefault("notifications", {})
                if seq in notes:
                    if notes[seq] == "uncertain":
                        escalate(s, "Uncertain reviewer notification", run / "state.json")
                        commit(run, s)
                    return True
                notes[seq] = "uncertain"
                audit(s, "notify", gate_seq=int(seq))
                commit(run, s)
                action = "notify"

    if verify_to_run:
        run_verification(run, verify_to_run)
        return True

    if action == "launch":
        launcher_env = providers.ensure_pythonpath(dict(os.environ))
        try:
            with (Path(a["attempt_dir"]) / "launcher.log").open("a") as log:
                p = subprocess.Popen(
                    [sys.executable, "-m", "agent_relay.runtime", "attempt", str(run), a["attempt_id"]],
                    start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                    env=launcher_env,
                )
        except OSError:
            # A failed launcher spawn has no receipt. Mark it explicitly so the
            # partner slot can recover its batch without guessing about delivery.
            with locked(run):
                state = load(run)
                attempt = next(x for x in state["attempts"] if x["attempt_id"] == a["attempt_id"])
                if attempt["status"] == "claimed":
                    attempt.update(status="failed_to_start", delivery="failed", resumable=False)
                    audit(state, "failed_to_start", attempt_id=a["attempt_id"])
                    if gate(state) == attempt["gate_seq"] and state["next"] == "worker":
                        escalate(state, "Failed to start attempt launcher", Path(a["attempt_dir"]))
                    commit(run, state)
            raise
        Thread(target=p.wait, daemon=True).start()
        while p.returncode is None:
            with locked(run):
                attempt = next(item for item in load(run)["attempts"] if item["attempt_id"] == a["attempt_id"])
                if attempt["status"] != "claimed":
                    break
            time.sleep(remaining(deadline, POLL_INTERVAL))
    else:
        timeout = remaining(deadline, 20)
        pending_n = len(pending_steering(s))
        unresolved_n = len(unresolved_steering(s))
        steer_hint = (
            f" Steering: {pending_n} queued, {unresolved_n} unresolved. Inspect state.json before ACCEPT."
            if unresolved_n else ""
        )
        try:
            providers.notify_reviewer(
                rev_part.get("notifier"),
                f"Review agent-relay run {run.name} gate #{seq} ({run}/state.json). Post once as reviewer --at {seq}.{steer_hint}",
                timeout=timeout,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return True
        with locked(run):
            s = load(run)
            s["notifications"][seq] = "sent"
            audit(s, "notified", gate_seq=int(seq))
            commit(run, s)
    return True


def daemon(run: Path, timeout: int = 3600) -> None:
    if timeout < 0:
        raise ValueError("--timeout must be nonnegative")
    deadline = time.monotonic() + timeout if timeout else None
    with locked(run, ".watch-lock", nonblocking=True):
        while True:
            remaining(deadline, POLL_INTERVAL)
            if not step(run, deadline):
                print(f"NEXT_TURN: {load(run)['next']}", flush=True)
                return
            time.sleep(remaining(deadline, POLL_INTERVAL))


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "attempt":
        launch_attempt(Path(sys.argv[2]), sys.argv[3])
    elif mode == "helper":
        _launch_helper(Path(sys.argv[2]), sys.argv[3])
    elif mode == "verify":
        run_verification(Path(sys.argv[2]), sys.argv[3])
    else:
        raise SystemExit(f"Unknown runtime launcher mode: {mode}")
