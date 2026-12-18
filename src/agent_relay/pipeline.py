"""Decoupled execution & read-only CLI review engine reusing native agent-relay worktree/SHA/verify/land."""
from abc import ABC, abstractmethod
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from uuid import uuid4

from . import config, panel, partner, providers, roles, store

REVIEW_REQUIRED_FIELDS = ("verdict", "summary", "findings")
REVIEW_VERDICTS = ("ACCEPT", "REVISE", "ESCALATE")
DEFAULT_EXEC_TIMEOUT = 1200

REVIEW_JSON_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": list(REVIEW_REQUIRED_FIELDS),
    "properties": {
        "verdict": {"type": "string", "enum": list(REVIEW_VERDICTS)},
        "summary": {"type": "string", "minLength": 1},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "file", "detail"],
                "properties": {
                    "severity": {"type": "string", "enum": ["blocking", "minor"]},
                    "file": {"type": "string"},
                    "detail": {"type": "string"},
                },
            },
        },
    },
}


def validate_review_payload(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Review payload must be a JSON object")
    missing = [k for k in REVIEW_REQUIRED_FIELDS if k not in data]
    if missing:
        raise ValueError(f"Review payload missing required field(s): {', '.join(missing)}")
    verdict = str(data["verdict"]).strip().upper()
    if verdict not in REVIEW_VERDICTS:
        raise ValueError(f"Invalid review verdict {verdict!r} (expected one of {REVIEW_VERDICTS})")
    summary = str(data["summary"]).strip()
    if not summary:
        raise ValueError("Review payload 'summary' must be non-empty")
    raw_findings = data["findings"]
    if not isinstance(raw_findings, list):
        raise ValueError("Review payload 'findings' must be a list")
    findings: list[dict] = []
    for idx, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            raise ValueError(f"findings[{idx}] must be an object")
        sev = str(item.get("severity") or "minor").strip().lower()
        if sev not in ("blocking", "minor"):
            raise ValueError(f"findings[{idx}].severity {sev!r} must be 'blocking' or 'minor'")
        findings.append({
            "severity": sev,
            "file": str(item.get("file") or "").strip(),
            "detail": str(item.get("detail") or "").strip(),
        })
    return {"verdict": verdict, "summary": summary, "findings": findings}


class ExecutionBackend(ABC):
    """Abstract execution backend interface for pluggable worktree/checkpoint/verify/land runners."""

    @abstractmethod
    def init_run(
        self,
        *,
        brief: str,
        repo: Path,
        executor: roles.RoleSpec,
        reviewer: roles.RoleSpec,
        sandbox: str,
        verify_policy: str,
        verify_cmd: str | None,
        verify_timeout: int,
        helper_policy: str,
        limit: int,
        min_free_gib: float,
        worker_session: str | None = None,
        fork_session: str | None = None,
    ) -> Path:
        raise NotImplementedError

    @abstractmethod
    def run_until_gate(
        self,
        run_path: Path,
        *,
        timeout: int = DEFAULT_EXEC_TIMEOUT,
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        raise NotImplementedError

    @abstractmethod
    def status_detail(self, run_path: Path) -> dict:
        raise NotImplementedError

    @abstractmethod
    def post(
        self,
        run_path: Path,
        *,
        actor: str,
        at: int,
        kind: str,
        body: str,
        expected_sha: str | None = None,
    ) -> dict:
        raise NotImplementedError

    @abstractmethod
    def verify_approve(self, run_path: Path, verify_id: str, *, sha: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def verify_run(self, run_path: Path, verify_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def land(self, run_path: Path, *, commit_msg: str | None = None, clean: bool = True) -> dict:
        raise NotImplementedError

    @abstractmethod
    def cancel(self, run_path: Path, *, action: str = "PAUSE", reason: str = "Cancelled") -> dict:
        raise NotImplementedError


def resolve_relay_cmd(
    explicit: str | None = None,
    profile_cfg: roles.ExecutionBackendConfig | None = None,
) -> list[str]:
    """Resolve CLI command prefix, defaulting natively to `[sys.executable, '-m', 'agent_relay.cli']`."""
    candidates = [
        explicit,
        os.environ.get("RELAY_CLI_BIN"),
        profile_cfg.relay_bin if profile_cfg else None,
    ]
    for cand in candidates:
        if not cand or not str(cand).strip():
            continue
        s = str(cand).strip()
        if s == "relay":
            found = shutil.which("relay")
            if found:
                return [found]
            continue
        p = Path(s).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return [str(p.resolve())]
        found = shutil.which(s)
        if found:
            return [found]
    return [sys.executable, "-m", "agent_relay.cli"]


class AgentRelayBackend(ExecutionBackend):
    """Native ExecutionBackend invoking `agent_relay.cli` directly (zero-install safe)."""

    def __init__(
        self,
        *,
        relay_cmd: list[str] | None = None,
        relay_home: Path | None = None,
        agy_reviewer: str | None = None,
        notify_cmd: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.relay_cmd = list(relay_cmd) if relay_cmd else [sys.executable, "-m", "agent_relay.cli"]
        self.relay_home = Path(relay_home).expanduser().resolve() if relay_home else None
        self.agy_reviewer = agy_reviewer
        self.notify_cmd = notify_cmd
        self.extra_env = dict(extra_env or {})

    def _env(self, overrides: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        tmp = str(config.temp_dir())
        env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp, RELAY_TMPDIR=tmp)
        if self.relay_home is not None:
            self.relay_home.mkdir(parents=True, exist_ok=True)
            env["RELAY_HOME"] = str(self.relay_home)
            env.pop("RELAY_ROOT", None)
        providers.ensure_pythonpath(env)
        env.update(self.extra_env)
        if overrides:
            env.update({str(k): str(v) for k, v in overrides.items()})
        return env

    def _call(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        timeout: int = 120,
        extra_env: dict[str, str] | None = None,
    ) -> str:
        cmd = [*self.relay_cmd, *args]
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=self._env(extra_env),
            timeout=timeout,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"relay {' '.join(args[:2])} failed (rc={proc.returncode}): {detail}")
        return proc.stdout.strip()

    def init_run(
        self,
        *,
        brief: str,
        repo: Path,
        executor: roles.RoleSpec,
        reviewer: roles.RoleSpec,
        sandbox: str,
        verify_policy: str,
        verify_cmd: str | None,
        verify_timeout: int,
        helper_policy: str,
        limit: int,
        min_free_gib: float,
        worker_session: str | None = None,
        fork_session: str | None = None,
    ) -> Path:
        worker_args = providers.validate_extra_args(executor.extra_args)

        cmd: list[str] = [
            "init",
            "--worker",
            executor.provider,
            "--reviewer",
            reviewer.provider,
            "--sandbox",
            sandbox,
            "--worktree",
            "--repo",
            str(Path(repo).resolve()),
            "--limit",
            str(limit),
            "--min-free-gib",
            str(min_free_gib),
            "--verify-policy",
            verify_policy,
            "--verify-timeout",
            str(verify_timeout),
            "--helper-policy",
            helper_policy,
        ]
        if executor.model:
            cmd.extend(["--worker-model", executor.model])
        if executor.effort:
            cmd.extend(["--worker-effort", executor.effort])
        if reviewer.model:
            cmd.extend(["--reviewer-model", reviewer.model])
        if executor.cmd:
            cmd.extend(["--worker-cmd", executor.cmd])
        if self.agy_reviewer:
            cmd.extend(["--agy-reviewer", self.agy_reviewer])
        elif self.notify_cmd:
            cmd.extend(["--notify-cmd", self.notify_cmd])
        for arg in worker_args:
            cmd.append(f"--worker-arg={arg}")
        if verify_policy != "off" and verify_cmd:
            cmd.extend(["--verify-cmd", verify_cmd])
        if worker_session:
            cmd.extend(["--worker-session", worker_session])
        elif fork_session:
            cmd.extend(["--fork-session", fork_session])

        out = self._call(cmd, stdin_text=brief, extra_env=executor.env)
        run_line = [ln.strip() for ln in out.splitlines() if ln.strip()][-1]
        return Path(run_line).resolve()

    def _daemon_cmd(self, run_dir: Path, timeout: int) -> list[str]:
        return [*self.relay_cmd, "daemon", str(run_dir), "--timeout", str(timeout)]

    def run_until_gate(
        self,
        run_path: Path,
        *,
        timeout: int = DEFAULT_EXEC_TIMEOUT,
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        run_dir = Path(run_path).resolve()
        initial_detail = self.status_detail(run_dir)
        init_nxt = initial_detail.get("next")
        init_att = initial_detail.get("latest_attempt")
        init_att_busy = bool(init_att and init_att.get("status") in ("claimed", "running"))
        init_verify_busy = _verification_busy(initial_detail)
        if init_nxt in ("reviewer", "user", "closed") and not init_att_busy and not init_verify_busy:
            return initial_detail

        log_path = run_dir / "pipeline_daemon.log"
        cmd = self._daemon_cmd(run_dir, timeout)
        deadline = time.monotonic() + max(5, int(timeout))

        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                env=self._env(extra_env),
                start_new_session=True,
            )

        def _stop_daemon() -> None:
            if proc.poll() is not None:
                return
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()

        try:
            while True:
                detail = self.status_detail(run_dir)
                nxt = detail.get("next")
                att = detail.get("latest_attempt")
                att_busy = bool(att and att.get("status") in ("claimed", "running"))
                verify_busy = _verification_busy(detail)
                if nxt in ("reviewer", "user", "closed") and not att_busy and not verify_busy:
                    _stop_daemon()
                    return self.status_detail(run_dir)

                rc = proc.poll()
                if rc is not None:
                    detail = self.status_detail(run_dir)
                    if detail.get("next") in ("reviewer", "user", "closed"):
                        return detail
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:] if log_path.is_file() else ""
                    raise RuntimeError(
                        f"relay daemon exited unexpectedly (rc={rc}, next={detail.get('next')}): {tail}"
                    )

                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out after {timeout}s waiting for relay run {run_dir.name} to reach gate "
                        f"(next={nxt}, att_busy={att_busy}, verify_busy={verify_busy})"
                    )
                time.sleep(0.15)
        finally:
            _stop_daemon()

    def status_detail(self, run_path: Path) -> dict:
        out = self._call(["status", str(Path(run_path).resolve()), "--detail"])
        return json.loads(out)

    def post(
        self,
        run_path: Path,
        *,
        actor: str,
        at: int,
        kind: str,
        body: str,
        expected_sha: str | None = None,
    ) -> dict:
        cmd = ["post", str(Path(run_path).resolve()), "--as", actor, "--at", str(at)]
        if expected_sha:
            cmd.extend(["--sha", expected_sha])
        cmd.append(kind)
        out = self._call(cmd, stdin_text=body)
        return json.loads(out)

    def verify_approve(self, run_path: Path, verify_id: str, *, sha: str) -> dict:
        out = self._call(
            ["verify", "approve", str(Path(run_path).resolve()), verify_id, "--sha", sha],
            timeout=600,
        )
        return json.loads(out)

    def verify_run(self, run_path: Path, verify_id: str) -> dict:
        out = self._call(
            ["verify", "run", str(Path(run_path).resolve()), verify_id],
            timeout=600,
        )
        return json.loads(out)

    def land(self, run_path: Path, *, commit_msg: str | None = None, clean: bool = True) -> dict:
        cmd = ["land", str(Path(run_path).resolve())]
        if commit_msg:
            cmd.extend(["--commit-msg", commit_msg])
        if clean:
            cmd.append("--clean")
        cfg = store.load(run_path).get("verify_config") or {}
        out = self._call(cmd, timeout=180 + int(cfg.get("timeout_sec") or 300))
        return json.loads(out)

    def cancel(self, run_path: Path, *, action: str = "PAUSE", reason: str = "Cancelled") -> dict:
        out = self._call(
            ["cancel", str(Path(run_path).resolve()), "--action", action, "--reason", reason],
            timeout=60,
        )
        return json.loads(out)


def _make_backend(
    state_root: Path,
    profile: roles.WorkflowProfile,
    *,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> ExecutionBackend:
    if backend is not None:
        return backend
    eb_cfg = profile.execution_backend
    resolved_cmd = resolve_relay_cmd(explicit=relay_bin, profile_cfg=eb_cfg)
    return AgentRelayBackend(
        relay_cmd=resolved_cmd,
        relay_home=Path(state_root).expanduser().resolve(),
        agy_reviewer=eb_cfg.agy_reviewer,
        notify_cmd=eb_cfg.notify_cmd,
    )


def _format_partner_context(decision: dict | None) -> str:
    if not decision:
        return ""
    lines: list[str] = []
    handoff = decision.get("inherit_handoff")
    backflows = decision.get("pending_backflow") or []
    if handoff or backflows:
        lines.append("## Partner Slot Context")
        if isinstance(handoff, dict):
            lines.append(
                f"- Inherited handoff from {handoff.get('from_owner_id') or 'previous owner'} "
                f"(slot={handoff.get('from_slot') or '-'}, prev_sid={handoff.get('from_session_id') or '-'})"
            )
            if handoff.get("handoff_file"):
                lines.append(f"- Handoff file: {handoff['handoff_file']}")
            if handoff.get("summary"):
                lines.append(f"- Summary: {handoff['summary']}")
        for bf in backflows:
            if isinstance(bf, dict):
                lines.append(f"- Backflow {bf.get('id', '')} [{bf.get('time') or ''}]: {bf.get('summary') or ''}")
    return "\n".join(lines)


def _resolve_exec_timeout(timeout: int | None, executor: roles.RoleSpec) -> int:
    if timeout is not None:
        val = int(timeout)
        if val <= 0:
            raise ValueError(f"Invalid timeout {timeout!r}: must be > 0")
        return val
    if executor.timeout_sec and executor.timeout_sec > 0:
        return int(executor.timeout_sec)
    return DEFAULT_EXEC_TIMEOUT


def _format_in_session_subagent_brief(executor: roles.RoleSpec) -> str:
    parent_label = executor.model or executor.provider
    if executor.effort:
        parent_label = f"{parent_label} ({executor.effort})"
    delegate_model = executor.delegate_model or "<configured-delegate-model>"
    delegate_effort = executor.delegate_effort or "high"
    fork_str = "true" if executor.delegate_fork_context else "false"
    lines = [
        "## In-Session Subagent Delegation Protocol",
        f"- You are running as the bound lead partner (`{parent_label}`) inside your existing top-level session.",
        "- Do NOT implement the full patch directly yourself unless native subagent delegation is unavailable.",
        "- Use your native in-session subagent tool (e.g. `spawn_agent`) to delegate implementation and unit tests in this worktree with explicit parameters:",
        f'  - `model="{delegate_model}"`',
        f'  - `reasoning_effort="{delegate_effort}"`',
        f'  - fresh context: `fork_turns="none"` (or `fork_context={fork_str}` depending on active tool schema)',
        "- Provide the subagent a concise, self-contained task brief covering the locked plan, file scope, invariants, and required tests.",
        "- After the subagent completes, YOU (the same bound lead partner in this session) must inspect `git diff` and verify every locked invariant and test result in-place.",
        "- If you find any blocking issue or missing invariant, direct the subagent inside this session to fix it and re-verify before delivery.",
        "- Once your in-session review passes cleanly, post a single `READY_FOR_REVIEW` summary describing what was delegated and verified.",
        "- HONESTY RULE: If the runtime tool does not support native subagent spawning or rejects `model`/`reasoning_effort`/`fork_context`, report the exact limitation truthfully in your summary. NEVER fabricate a subagent delegation.",
    ]
    return "\n".join(lines)


def _resolve_latest_attempt_events_path(run_path: Path, detail: dict | None = None) -> tuple[Path | None, str | None]:
    run_dir = Path(run_path).resolve()
    latest_att = (detail or {}).get("latest_attempt") if isinstance(detail, dict) else None
    if isinstance(latest_att, dict):
        att_dir = latest_att.get("attempt_dir")
        att_id = latest_att.get("attempt_id")
        if att_dir:
            cand = Path(att_dir) / "events.jsonl"
            if cand.is_file():
                return cand, str(att_id) if att_id else cand.parent.name
        if att_id:
            cand = run_dir / "attempts" / str(att_id) / "events.jsonl"
            if cand.is_file():
                return cand, str(att_id)

    state_file = run_dir / "state.json"
    if state_file.is_file():
        try:
            st_data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st_data = None
        if isinstance(st_data, dict):
            attempts = st_data.get("attempts") or []
            for att in reversed(attempts):
                if not isinstance(att, dict):
                    continue
                att_id = att.get("attempt_id")
                att_dir = att.get("attempt_dir")
                if att_dir:
                    cand = Path(att_dir) / "events.jsonl"
                    if cand.is_file():
                        return cand, str(att_id) if att_id else cand.parent.name
                if att_id:
                    cand = run_dir / "attempts" / str(att_id) / "events.jsonl"
                    if cand.is_file():
                        return cand, str(att_id)

    attempts_root = run_dir / "attempts"
    if attempts_root.is_dir():
        candidates = sorted(
            (p for p in attempts_root.glob("*/events.jsonl") if p.is_file()),
            key=lambda p: (p.stat().st_mtime, p.parent.name),
        )
        if candidates:
            best = candidates[-1]
            return best, best.parent.name
    return None, None


def _build_subagent_audit(
    run_path: Path,
    detail: dict,
    *,
    executor: roles.RoleSpec,
    bound_session_id_before: str | None,
    requested_worker_session: str | None,
) -> dict:
    parent_session_id = detail.get("session_id")
    reused_bound_session = bool(
        bound_session_id_before
        and requested_worker_session == bound_session_id_before
        and parent_session_id == bound_session_id_before
    )
    events_path, attempt_id = _resolve_latest_attempt_events_path(run_path, detail)
    calls = providers.inspect_subagent_delegations(events_path) if (events_path and events_path.is_file()) else []
    delegation = providers.verify_subagent_delegation(
        calls,
        expected_model=executor.delegate_model,
        expected_effort=executor.delegate_effort,
    )
    return {
        "dispatch_mode": executor.dispatch_mode,
        "reused_bound_session": reused_bound_session,
        "bound_session_id_before": bound_session_id_before,
        "requested_worker_session": requested_worker_session,
        "parent_session_id": parent_session_id,
        "attempt_id": attempt_id,
        "events_path": str(events_path) if events_path else None,
        "subagent_calls": calls,
        "delegation": delegation,
        "audited_at": store.timestamp(),
    }


def _finalize_execution_gate(
    state_root: Path,
    panel_id: str,
    *,
    run_path: Path,
    detail: dict,
    executor: roles.RoleSpec,
    owner_id: str | None,
    partner_kind: str,
    bound_session_id_before: str | None,
    requested_worker_session: str | None,
) -> dict:
    worker_sid = detail.get("session_id")
    nxt = detail.get("next")
    checkpoint_sha = detail.get("locked_sha")

    if owner_id:
        if nxt == "closed":
            partner.record_finish(
                state_root,
                owner_id,
                kind=partner_kind,
                session_id=worker_sid,
                relay_run=str(run_path),
                slot=executor.partner_slot,
            )
        elif worker_sid:
            partner.record_launch(
                state_root,
                owner_id,
                kind=partner_kind,
                provider=executor.provider,
                session_id=worker_sid,
                relay_run=str(run_path) if partner_kind == "main" else None,
                slot=executor.partner_slot,
            )

    subagent_audit = None
    if executor.dispatch_mode == "in_session_subagent":
        subagent_audit = _build_subagent_audit(
            run_path,
            detail,
            executor=executor,
            bound_session_id_before=bound_session_id_before,
            requested_worker_session=requested_worker_session,
        )

    new_status = "in_review" if nxt == "reviewer" else ("completed" if nxt == "closed" else "needs_user")
    pdir = panel.panel_dir(state_root, panel_id)
    with store.locked(pdir):
        st = panel.load_panel(state_root, panel_id)
        st["status"] = new_status
        st["execution"].update({
            "next": nxt,
            "revision": detail.get("revision"),
            "checkpoint_sha": checkpoint_sha,
            "worker_session_id": worker_sid,
            "worktree_path": (detail.get("workspace") or {}).get("worktree_path"),
            "updated_at": store.timestamp(),
        })
        if subagent_audit is not None:
            st["execution"]["subagent_audit"] = subagent_audit
        panel.save_panel(state_root, panel_id, st)

    return {
        "panel_id": panel_id,
        "status": new_status,
        "run_path": str(run_path),
        "dispatch_mode": executor.dispatch_mode,
        "next": nxt,
        "revision": detail.get("revision"),
        "checkpoint_sha": checkpoint_sha,
        "worker_session_id": worker_sid,
        "partner_slot": executor.partner_slot,
        "partner_kind": partner_kind,
        "verifications": detail.get("verifications") or [],
        "subagent_audit": subagent_audit,
    }


def _verification_busy(detail):
    current = _verification_for_sha(detail, detail.get("locked_sha"))
    return bool(current and current.get("status") in ("queued", "running"))


def _verification_for_sha(detail: dict, sha: str | None) -> dict | None:
    if not sha:
        return None
    matches = [v for v in (detail.get("verifications") or [])
               if v.get("checkpoint_sha") == sha and v.get("delivery_seq") == detail.get("revision")]
    return matches[-1] if matches else None


def execute_panel(
    state_root: Path,
    panel_id: str,
    *,
    repo: Path | str | None = None,
    sandbox: str | None = None,
    verify_policy: str | None = None,
    verify_cmd: str | None = None,
    timeout: int | None = None,
    overrides: list[str] | None = None,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> dict:
    """Execute a locked panel spec in an isolated Git worktree via the ExecutionBackend."""
    st, spec_data, spec_md = panel.verify_locked_spec(state_root, panel_id)
    if st["status"] != "spec_locked":
        raise ValueError(
            f"Panel {panel_id!r} status is {st['status']!r}; expected 'spec_locked' to start execution"
        )
    prof = roles.WorkflowProfile.from_dict(st["profile"]).apply_overrides(overrides)
    executor = prof.executor
    reviewer = prof.reviewer
    eb_cfg = prof.execution_backend
    owner_id = st.get("owner_id")
    exec_backend = _make_backend(state_root, prof, relay_bin=relay_bin, backend=backend)
    eff_timeout = _resolve_exec_timeout(timeout, executor)

    target_repo = Path(repo).expanduser().resolve() if repo else Path(st["repo"]).resolve()
    eff_sandbox = sandbox or executor.sandbox or eb_cfg.sandbox
    eff_verify_cmd = (
        verify_cmd.strip()
        if isinstance(verify_cmd, str) and verify_cmd.strip()
        else (spec_data.get("verify_cmd") or eb_cfg.verify_cmd or "")
    )
    if verify_policy is not None:
        eff_verify_policy = verify_policy
        if eff_verify_policy != "off" and not eff_verify_cmd:
            raise ValueError(f"--verify-policy {eff_verify_policy!r} requires a non-empty verify_cmd")
    else:
        eff_verify_policy = eb_cfg.verify_policy
        if eff_verify_policy != "off" and not eff_verify_cmd:
            eff_verify_policy = "off"

    worker_session = None
    fork_session = None
    partner_kind = "main"
    consume_handoff = False
    consume_backflow = False
    partner_decision = None
    partner_action = None
    bound_session_id_before = None
    if owner_id:
        partner_decision = partner.resolve_partner(
            state_root,
            owner_id,
            mode="relay",
            provider=executor.provider,
            slot=executor.partner_slot,
        )
        act = partner_decision["action"]
        partner_action = act
        bound_session_id_before = partner_decision.get("partner_session_id")
        if act == "resume":
            worker_session = partner_decision["session_id"]
            partner_kind = "main"
            consume_backflow = bool(partner_decision.get("pending_backflow"))
        elif act == "fork":
            fork_session = partner_decision["fork_from_session"]
            partner_kind = "fork"
        elif act == "new_with_handoff":
            partner_kind = "main"
            consume_handoff = True
        else:
            if partner_decision.get("busy") or partner_decision.get("reason") == "provider_no_fork_fallback":
                partner_kind = "fork"
            else:
                partner_kind = "main"

    # In in_session_subagent mode, promote the lead analyst's session on the shared slot if no primary bound yet.
    if (
        executor.dispatch_mode == "in_session_subagent"
        and worker_session is None
        and fork_session is None
        and not consume_handoff
        and not (partner_decision and partner_decision.get("busy"))
    ):
        lead = prof.lead_analyst
        exec_caps = providers.get_provider(executor.provider).get("capabilities") or {}
        if (
            exec_caps.get("resume")
            and lead.provider == executor.provider
            and lead.partner_slot == executor.partner_slot
        ):
            lead_sub = (st.get("r1_submissions") or {}).get(lead.role_id) or {}
            lead_sid = lead_sub.get("session_id")
            if isinstance(lead_sid, str) and lead_sid.strip():
                worker_session = providers.validate_session_id(lead_sid.strip(), label="lead_session_id")
                bound_session_id_before = worker_session
                partner_kind = "main"
                partner_action = "resume_lead_session"

    partner_ctx = _format_partner_context(partner_decision)
    task_title = ""
    raw_lines = spec_md.splitlines()
    tb_start = next((i + 1 for i, ln in enumerate(raw_lines) if ln.strip().lower() == "## task brief"), 0)
    for ln in raw_lines[tb_start:]:
        s = ln.strip()
        if not s or s.startswith("<!--") or set(s) <= {"-", "=", "*"}:
            continue
        s = s.lstrip("#").strip()
        if s.lower() in ("task brief", "目标", "背景", "背景与目标"):
            continue
        task_title = s[:120]
        break
    brief_parts = []
    if task_title:
        brief_parts.append(f"# {task_title}")
    brief_parts.extend([
        f"Execute locked specification for panel `{panel_id}` (digest `{spec_data['spec_digest']}`).",
        "Follow the plan, invariants, and file scope strictly. Run tests before posting READY_FOR_REVIEW.",
    ])
    if executor.dispatch_mode == "in_session_subagent":
        brief_parts.extend(["", _format_in_session_subagent_brief(executor)])
    brief_parts.extend(["", spec_md.strip()])
    if partner_ctx:
        brief_parts.extend(["", partner_ctx])
    brief = "\n".join(brief_parts) + "\n"

    pdir = panel.panel_dir(state_root, panel_id)
    operation = uuid4().hex
    with store.locked(pdir):
        current, current_spec, _ = panel.verify_locked_spec(state_root, panel_id)
        if current["status"] != "spec_locked" or current_spec != spec_data or current.get("execution"):
            raise ValueError("Panel changed or execution already claimed")
        st = current
        st["status"] = "launching"
        st["execution"] = dict(operation_id=operation, started_at=store.timestamp())
        panel.save_panel(state_root, panel_id, st)

    def claimed():
        current = panel.load_panel(state_root, panel_id)
        if current["status"] != "launching" or (current.get("execution") or {}).get("operation_id") != operation:
            raise ValueError("Execution claim changed; inspect the panel before recovery")
        return current

    try:
        run_path = exec_backend.init_run(
            brief=brief,
            repo=target_repo,
            executor=executor,
            reviewer=reviewer,
            sandbox=eff_sandbox,
            verify_policy=eff_verify_policy,
            verify_cmd=eff_verify_cmd or None,
            verify_timeout=eb_cfg.verify_timeout,
            helper_policy=eb_cfg.helper_policy,
            limit=eb_cfg.limit,
            min_free_gib=eb_cfg.min_free_gib,
            worker_session=worker_session,
            fork_session=fork_session,
        )

        with store.locked(pdir):
            st = claimed()
            st["profile"] = prof.to_dict()
            st["execution"] = {
                "operation_id": operation,
                "run_path": str(run_path),
                "repo": str(target_repo),
                "executor": executor.to_dict(),
                "dispatch_mode": executor.dispatch_mode,
                "delegate_model": executor.delegate_model,
                "delegate_effort": executor.delegate_effort,
                "delegate_fork_context": executor.delegate_fork_context,
                "sandbox": eff_sandbox,
                "verify_policy": eff_verify_policy,
                "verify_cmd": eff_verify_cmd or None,
                "partner_slot": executor.partner_slot,
                "partner_kind": partner_kind,
                "partner_action": partner_action,
                "bound_session_id_before": bound_session_id_before,
                "requested_worker_session": worker_session,
                "timeout_sec": eff_timeout,
                "started_at": store.timestamp(),
            }
            panel.save_panel(state_root, panel_id, st)

        batch = None
        if owner_id:
            launch = partner.record_launch(
                state_root,
                owner_id,
                kind=partner_kind,
                provider=executor.provider,
                session_id=worker_session if partner_kind == "main" else None,
                relay_run=str(run_path) if partner_kind == "main" else None,
                consume_handoff=consume_handoff,
                consume_backflow=consume_backflow,
                backflow_ids=[n["id"] for n in partner_decision["pending_backflow"]] if consume_backflow else [],
                slot=executor.partner_slot,
            )
            batch = launch.get("backflow_batch")

    except Exception as exc:
        with store.locked(pdir):
            st = claimed()
            st["status"] = "launch_failed"
            st["execution"]["error"] = type(exc).__name__
            panel.save_panel(state_root, panel_id, st)
        raise
    with store.locked(pdir):
        st = claimed()
        st["status"] = "executing"
        st["execution"]["backflow_batch"] = batch
        panel.save_panel(state_root, panel_id, st)

    detail = exec_backend.run_until_gate(run_path, timeout=eff_timeout, extra_env=executor.env)
    if batch:
        partner.sync_backflow(state_root, owner_id, slot=executor.partner_slot, batch_id=batch,
                              run=str(run_path), attempt=detail.get("latest_attempt") or {})
    return _finalize_execution_gate(
        state_root,
        panel_id,
        run_path=run_path,
        detail=detail,
        executor=executor,
        owner_id=owner_id,
        partner_kind=partner_kind,
        bound_session_id_before=bound_session_id_before,
        requested_worker_session=worker_session,
    )


def attach_panel(
    state_root: Path,
    panel_id: str,
    *,
    timeout: int | None = None,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> dict:
    """Attach to an already-initialized execution run without recreating it, wait for gate, and finalize audit."""
    st = panel.load_panel(state_root, panel_id)
    if st["status"] == "launching":
        raise ValueError("Execution launch still in progress")
    exec_meta = st.get("execution")
    if not isinstance(exec_meta, dict) or not exec_meta.get("run_path"):
        raise ValueError(f"Panel {panel_id!r} has no existing execution run to attach to. Run `relay pipeline execute` first.")
    run_path = Path(exec_meta["run_path"]).resolve()
    if not run_path.exists():
        raise FileNotFoundError(f"Execution run directory not found for panel {panel_id!r}: {run_path}")

    prof = roles.WorkflowProfile.from_dict(st["profile"])
    executor = (
        roles.RoleSpec.from_dict(exec_meta["executor"], default_stage="execution", default_authority="executor")
        if isinstance(exec_meta.get("executor"), dict)
        else prof.executor
    )
    exec_backend = _make_backend(state_root, prof, relay_bin=relay_bin, backend=backend)
    eff_timeout = _resolve_exec_timeout(timeout, executor)

    detail = exec_backend.run_until_gate(run_path, timeout=eff_timeout, extra_env=executor.env)
    return _finalize_execution_gate(
        state_root,
        panel_id,
        run_path=run_path,
        detail=detail,
        executor=executor,
        owner_id=st.get("owner_id"),
        partner_kind=exec_meta.get("partner_kind") or "main",
        bound_session_id_before=exec_meta.get("bound_session_id_before"),
        requested_worker_session=exec_meta.get("requested_worker_session"),
    )


def audit_delegation(
    state_root: Path,
    panel_id: str,
    *,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> dict:
    """Inspect latest worker attempt stream and return structured subagent delegation audit for a panel."""
    st = panel.load_panel(state_root, panel_id)
    if st["status"] == "launching":
        raise ValueError("Execution launch still in progress")
    exec_meta = st.get("execution")
    if not isinstance(exec_meta, dict) or not exec_meta.get("run_path"):
        raise ValueError(f"Panel {panel_id!r} has no execution run. Run `relay pipeline execute` first.")
    run_path = Path(exec_meta["run_path"]).resolve()
    if not run_path.exists():
        raise FileNotFoundError(f"Execution run directory not found for panel {panel_id!r}: {run_path}")

    prof = roles.WorkflowProfile.from_dict(st["profile"])
    executor = (
        roles.RoleSpec.from_dict(exec_meta["executor"], default_stage="execution", default_authority="executor")
        if isinstance(exec_meta.get("executor"), dict)
        else prof.executor
    )
    exec_backend = _make_backend(state_root, prof, relay_bin=relay_bin, backend=backend)
    detail = exec_backend.status_detail(run_path)
    subagent_audit = _build_subagent_audit(
        run_path,
        detail,
        executor=executor,
        bound_session_id_before=exec_meta.get("bound_session_id_before"),
        requested_worker_session=exec_meta.get("requested_worker_session"),
    )

    pdir = panel.panel_dir(state_root, panel_id)
    with store.locked(pdir):
        cur = panel.load_panel(state_root, panel_id)
        if isinstance(cur.get("execution"), dict):
            cur["execution"]["subagent_audit"] = subagent_audit
            panel.save_panel(state_root, panel_id, cur)

    return {
        "panel_id": panel_id,
        "status": st["status"],
        "run_path": str(run_path),
        "dispatch_mode": executor.dispatch_mode,
        "subagent_audit": subagent_audit,
    }


_PATCH_LIMITS = {"changes_patch": 40000, "incremental_patch": 20000}


def _review_gap(detail):
    diff = detail.get("diff") or {}
    gaps = []
    for name, limit in _PATCH_LIMITS.items():
        part = diff.get(name) or {}
        if name == "changes_patch" and part.get("text") is None:
            gaps.append("missing changes_patch")
        elif part.get("truncated") or len(part.get("text") or "") > limit:
            gaps.append(name)
    if not gaps:
        return ""
    sha = detail.get("locked_sha")
    run_id = detail.get("id") or Path(detail.get("run") or "").name
    return (f"truncated or unavailable: {', '.join(gaps)}. Manual review required. Read relay_get_diff "
            f"with run_id={run_id} (mode full or incremental), follow next_cursor until exhausted "
            f"and verify checkpoint_sha={sha} on every page. Stop on SHA change. Do not ACCEPT.")


def _build_review_prompt(
    *,
    panel_id: str,
    round_num: int,
    spec_md: str,
    detail: dict,
) -> str:
    schema_str = json.dumps(REVIEW_JSON_SCHEMA, ensure_ascii=False, indent=2)
    diff_info = detail.get("diff") or {}
    review_md = (diff_info.get("review_md") or {}).get("text") or "(no REVIEW.md)"
    changes_patch = (diff_info.get("changes_patch") or {}).get("text") or "(no changes.patch)"
    inc_patch = (diff_info.get("incremental_patch") or {}).get("text") or ""
    locked_sha = detail.get("locked_sha") or ""
    vrec = _verification_for_sha(detail, locked_sha)

    lines = [
        f"You are the read-only final code reviewer for panel `{panel_id}` (review round #{round_num}).",
        "READ-ONLY RULE: Do NOT modify any files in the repository or worktree.",
        "Evaluate the delivered patch strictly against the locked specification, invariants, and verification output.",
        "Return ONLY a JSON object matching the schema below:",
        '- "ACCEPT": implementation satisfies spec, invariants, and verification with zero blocking issues.',
        '- "REVISE": actionable defects or missing requirements exist that the executor must fix.',
        '- "ESCALATE": policy/scope conflict, unresolvable verification error, or human decision required.',
        "",
        "## Delivery Metadata",
        f"- Run: `{detail.get('run')}`",
        f"- Revision: `#{detail.get('revision')}` | Feedback used: `{detail.get('used')}/{detail.get('limit')}`",
        f"- Checkpoint SHA: `{locked_sha}`",
        f"- Unresolved steering notes: `{detail.get('unresolved_steering_count', 0)}`",
        f"- Queued steering notes: `{detail.get('pending_steering_count', 0)}`",
    ]
    if detail.get("unresolved_steering_count") or detail.get("pending_steering_count"):
        lines.append("- WARNING: Unresolved user steering blocks ACCEPT.")
    if vrec:
        lines.extend([
            "",
            "## Verification Gate Result",
            f"- verify_id={vrec.get('verify_id')} | policy={vrec.get('policy')} | status={vrec.get('status')} | exit_code={vrec.get('exit_code')}",
        ])
        log_prev = (vrec.get("log_preview") or {}).get("text")
        if log_prev:
            lines.extend(["```", log_prev[-4000:], "```"])
    lines.extend([
        "",
        "## Locked Specification (spec.md)",
        spec_md.strip(),
        "",
        "## Delivery Summary (REVIEW.md)",
        review_md.strip(),
        "",
        "## Changes Patch (changes.patch)",
        "```diff",
        changes_patch[:_PATCH_LIMITS["changes_patch"]],
        "```",
    ])
    if gap := _review_gap(detail):
        lines.append(gap)
    if inc_patch.strip():
        lines.extend(["", "## Incremental Patch (since prior checkpoint)", "```diff", inc_patch[:_PATCH_LIMITS["incremental_patch"]], "```"])
    lines.extend(["", f"## Required JSON Schema\n```json\n{schema_str}\n```"])
    return "\n".join(lines) + "\n"


def _format_review_body(verdict_obj: dict, *, guard_note: str | None = None) -> str:
    lines = []
    if guard_note:
        lines.append(f"[GATE GUARD] {guard_note}")
        lines.append("")
    lines.append(verdict_obj["summary"])
    if verdict_obj["findings"]:
        lines.append("")
        lines.append("Findings:")
        for f in verdict_obj["findings"]:
            loc = f" ({f['file']})" if f["file"] else ""
            lines.append(f"- [{f['severity']}]{loc}: {f['detail']}")
    return "\n".join(lines).strip()


def review_panel(
    state_root: Path,
    panel_id: str,
    *,
    auto_approve_verify: bool = False,
    auto_land: bool = False,
    max_rounds: int = 3,
    commit_msg: str | None = None,
    overrides: list[str] | None = None,
    timeout: int | None = None,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> dict:
    """Run automated read-only CLI review (with REVISE loop, gate guards, and optional auto-land)."""
    if max_rounds <= 0:
        raise ValueError("max_rounds must be > 0")
    st, spec_data, spec_md = panel.verify_locked_spec(state_root, panel_id)
    if st["status"] == "launching":
        raise ValueError("Execution launch still in progress")
    exec_meta = st.get("execution")
    if not exec_meta or not exec_meta.get("run_path"):
        raise ValueError(f"Panel {panel_id!r} has no execution run. Run `relay pipeline execute` first.")

    prof = roles.WorkflowProfile.from_dict(st["profile"]).apply_overrides(overrides)
    reviewer = prof.reviewer
    executor = prof.executor
    owner_id = st.get("owner_id")
    exec_backend = _make_backend(state_root, prof, relay_bin=relay_bin, backend=backend)
    eff_timeout = _resolve_exec_timeout(timeout, executor)

    run_path = Path(exec_meta["run_path"])
    pdir = panel.panel_dir(state_root, panel_id)
    worker_partner_kind = exec_meta.get("partner_kind") or "main"
    rounds_log: list[dict] = []
    landed_info = None

    schema_path = pdir / "review_schema.json"
    store.atomic_write(schema_path, json.dumps(REVIEW_JSON_SCHEMA, ensure_ascii=False, indent=2) + "\n")

    for round_idx in range(1, max_rounds + 1):
        detail = exec_backend.status_detail(run_path)
        nxt = detail.get("next")
        if nxt != "reviewer":
            return {
                "panel_id": panel_id,
                "status": st["status"],
                "next": nxt,
                "run_path": str(run_path),
                "rounds": rounds_log,
                "landed": landed_info,
            }

        locked_sha = detail.get("locked_sha")
        revision = int(detail.get("revision") or 0)
        vcfg = detail.get("verify_config") or {"policy": "off"}
        vrec = _verification_for_sha(detail, locked_sha)

        if vrec and vrec.get("status") == "pending_approval" and auto_approve_verify and locked_sha:
            exec_backend.verify_approve(run_path, vrec["verify_id"], sha=locked_sha)
            detail = exec_backend.status_detail(run_path)
            vrec = _verification_for_sha(detail, locked_sha)
        elif vrec and vrec.get("status") == "queued":
            exec_backend.verify_run(run_path, vrec["verify_id"])
            detail = exec_backend.status_detail(run_path)
            vrec = _verification_for_sha(detail, locked_sha)

        if detail.get("next") != "reviewer":
            if detail.get("next") == "worker" and round_idx < max_rounds:
                detail = exec_backend.run_until_gate(run_path, timeout=eff_timeout, extra_env=executor.env)
                continue
            return {
                "panel_id": panel_id,
                "status": "needs_user" if detail.get("next") == "user" else st["status"],
                "next": detail.get("next"),
                "run_path": str(run_path),
                "rounds": rounds_log,
                "landed": landed_info,
            }

        locked_sha = detail.get("locked_sha")
        revision = int(detail.get("revision") or 0)
        vrec = _verification_for_sha(detail, locked_sha)

        if reviewer.provider in ("manual", "host"):
            diff_info = detail.get("diff") or {}
            review_pkg = {
                "panel_id": panel_id,
                "run_path": str(run_path),
                "revision": revision,
                "checkpoint_sha": locked_sha,
                "spec_md": st["spec"]["spec_md"],
                "review_md": (diff_info.get("review_md") or {}).get("path"),
                "changes_patch": (diff_info.get("changes_patch") or {}).get("path"),
                "verification": vrec,
                "pending_steering_count": detail.get("pending_steering_count", 0),
                "unresolved_steering_count": detail.get("unresolved_steering_count", 0),
                "coverage_gap": _review_gap(detail),
                "reviewer_provider": reviewer.provider,
                "dispatch_mode": executor.dispatch_mode,
                "subagent_audit": exec_meta.get("subagent_audit"),
            }
            return {
                "panel_id": panel_id,
                "status": "awaiting_manual_review",
                "next": "reviewer",
                "run_path": str(run_path),
                "review_package": review_pkg,
                "rounds": rounds_log,
                "landed": landed_info,
            }

        rev_resume = None
        rev_fork = None
        rev_partner_kind = "main"
        if owner_id:
            rdec = partner.resolve_partner(
                state_root,
                owner_id,
                mode="review",
                provider=reviewer.provider,
                slot=reviewer.partner_slot,
            )
            if rdec["action"] == "resume":
                rev_resume = rdec["session_id"]
            elif rdec["action"] == "fork":
                rev_fork = rdec["fork_from_session"]
                rev_partner_kind = "fork"

        rev_dir = pdir / "review_runs" / f"round_{round_idx}_rev{revision}"
        prompt = _build_review_prompt(
            panel_id=panel_id,
            round_num=round_idx,
            spec_md=spec_md,
            detail=detail,
        )
        ws = detail.get("workspace") or {}
        review_cwd = Path(ws.get("worktree_path") or st["repo"])
        if not review_cwd.exists():
            review_cwd = Path(st["repo"])

        run_res = providers.run_role(
            reviewer,
            prompt=prompt,
            work_dir=rev_dir,
            cwd=review_cwd,
            output_schema=schema_path,
            resume_session_id=rev_resume,
            fork_from_session=rev_fork,
            extra_env={
                "RELAY_PANEL_ID": panel_id,
                "RELAY_PANEL_PHASE": "review",
                "RELAY_REVIEW_ROUND": str(round_idx),
                "RELAY_CHECKPOINT_SHA": locked_sha or "",
            },
        )
        if owner_id and run_res.session_id:
            partner.record_finish(
                state_root,
                owner_id,
                kind=rev_partner_kind,
                session_id=run_res.session_id,
                slot=reviewer.partner_slot,
            )
        if run_res.is_error:
            raise RuntimeError(f"CLI reviewer {reviewer.role_id!r} failed on round {round_idx}: {run_res.error_message}")

        parsed = providers.extract_json_object(run_res.final_text, required_fields=REVIEW_REQUIRED_FIELDS)
        verdict_obj = validate_review_payload(parsed)
        raw_verdict = verdict_obj["verdict"]
        effective_verdict = raw_verdict
        guard_note = None

        if effective_verdict == "ACCEPT":
            if gap := _review_gap(detail):
                effective_verdict = "ESCALATE"
                guard_note = gap
            elif detail.get("unresolved_steering_count") or detail.get("pending_steering_count"):
                effective_verdict = "ESCALATE"
                guard_note = (
                    f"Blocked ACCEPT due to user steering ({detail.get('pending_steering_count', 0)} queued, "
                    f"{detail.get('unresolved_steering_count', 0)} unresolved)."
                )
            elif vcfg.get("policy") in ("ask", "auto") and locked_sha:
                vst = vrec.get("status") if vrec else "missing"
                if vst not in ("pass", "waived"):
                    effective_verdict = "ESCALATE"
                    guard_note = (
                        f"Blocked ACCEPT because mandatory verification gate ({vcfg['policy']}) for checkpoint "
                        f"{locked_sha[:8]} is not satisfied (status={vst})."
                    )

        body = _format_review_body(verdict_obj, guard_note=guard_note)
        post_res = exec_backend.post(
            run_path,
            actor="reviewer",
            at=revision,
            kind=effective_verdict,
            body=body,
            expected_sha=locked_sha if effective_verdict == "ACCEPT" else None,
        )
        actual_kind = (post_res.get("event") or {}).get("kind") or effective_verdict

        round_rec = {
            "round": round_idx,
            "revision": revision,
            "checkpoint_sha": locked_sha,
            "reviewer_role": reviewer.role_id,
            "reviewer_provider": reviewer.provider,
            "reviewer_model": run_res.model,
            "transport": run_res.safe_meta.get("transport"),
            "fallback_from": run_res.safe_meta.get("fallback_from"),
            "reviewer_session_id": run_res.session_id,
            "raw_verdict": raw_verdict,
            "effective_verdict": actual_kind,
            "guard_blocked_accept": guard_note is not None,
            "guard_note": guard_note,
            "summary": verdict_obj["summary"],
            "findings": verdict_obj["findings"],
            "verification_status": vrec.get("status") if vrec else None,
            "next_after_post": post_res.get("next"),
            "timestamp": store.timestamp(),
        }
        rounds_log.append(round_rec)

        with store.locked(pdir):
            st = panel.load_panel(state_root, panel_id)
            st.setdefault("review_rounds", []).append(round_rec)
            panel.save_panel(state_root, panel_id, st)

        if actual_kind == "ACCEPT":
            if auto_land:
                msg = commit_msg or f"relay({panel_id}): {spec_data['adopted_approach']}"
                landed_info = exec_backend.land(run_path, commit_msg=msg, clean=True)
            final_status = "completed" if landed_info else "accepted"
            if owner_id:
                bf = (
                    f"Panel {panel_id} accepted at {str(locked_sha)[:8]}"
                    + (f" and landed {landed_info.get('commit_sha', '')[:8]}" if landed_info else "")
                )
                partner.record_finish(
                    state_root,
                    owner_id,
                    kind=worker_partner_kind,
                    session_id=detail.get("session_id"),
                    relay_run=str(run_path),
                    backflow=bf if worker_partner_kind == "fork" else None,
                    slot=executor.partner_slot,
                )
            with store.locked(pdir):
                st = panel.load_panel(state_root, panel_id)
                st["status"] = final_status
                st["execution"]["next"] = "closed"
                st["execution"]["accepted_sha"] = locked_sha
                if landed_info:
                    st["execution"]["landed"] = landed_info
                panel.save_panel(state_root, panel_id, st)
            return {
                "panel_id": panel_id,
                "status": final_status,
                "verdict": "ACCEPT",
                "checkpoint_sha": locked_sha,
                "run_path": str(run_path),
                "rounds": rounds_log,
                "landed": landed_info,
            }

        if actual_kind == "REVISE" and post_res.get("next") == "worker":
            if round_idx < max_rounds:
                detail = exec_backend.run_until_gate(run_path, timeout=eff_timeout, extra_env=executor.env)
                worker_sid = detail.get("session_id")
                if owner_id and worker_sid:
                    partner.record_launch(
                        state_root,
                        owner_id,
                        kind=worker_partner_kind,
                        provider=executor.provider,
                        session_id=worker_sid,
                        relay_run=str(run_path) if worker_partner_kind == "main" else None,
                        slot=executor.partner_slot,
                    )
                rev_audit = None
                if executor.dispatch_mode == "in_session_subagent":
                    rev_audit = _build_subagent_audit(
                        run_path,
                        detail,
                        executor=executor,
                        bound_session_id_before=exec_meta.get("bound_session_id_before"),
                        requested_worker_session=exec_meta.get("requested_worker_session"),
                    )
                with store.locked(pdir):
                    st = panel.load_panel(state_root, panel_id)
                    st["execution"].update({
                        "next": detail.get("next"),
                        "revision": detail.get("revision"),
                        "checkpoint_sha": detail.get("locked_sha"),
                        "worker_session_id": worker_sid,
                        "updated_at": store.timestamp(),
                    })
                    if rev_audit is not None:
                        st["execution"]["subagent_audit"] = rev_audit
                    panel.save_panel(state_root, panel_id, st)
                continue
            return {
                "panel_id": panel_id,
                "status": "in_review",
                "verdict": "REVISE",
                "reason": f"Reached max_rounds={max_rounds}",
                "run_path": str(run_path),
                "rounds": rounds_log,
                "landed": None,
            }

        with store.locked(pdir):
            st = panel.load_panel(state_root, panel_id)
            st["status"] = "escalated"
            st["execution"]["next"] = post_res.get("next")
            panel.save_panel(state_root, panel_id, st)
        return {
            "panel_id": panel_id,
            "status": "escalated",
            "verdict": actual_kind,
            "guard_note": guard_note,
            "run_path": str(run_path),
            "rounds": rounds_log,
            "landed": None,
        }

    return {
        "panel_id": panel_id,
        "status": st["status"],
        "run_path": str(run_path),
        "rounds": rounds_log,
        "landed": landed_info,
    }


def pipeline_status(
    state_root: Path,
    panel_id: str,
    *,
    relay_bin: str | None = None,
    backend: ExecutionBackend | None = None,
) -> dict:
    """Inspect combined panel + execution backend status."""
    st = panel.load_panel(state_root, panel_id)
    prof = roles.WorkflowProfile.from_dict(st["profile"])
    out = {
        "panel_id": panel_id,
        "status": st["status"],
        "owner_id": st.get("owner_id"),
        "repo": st.get("repo"),
        "focus": st.get("focus"),
        "spec": st.get("spec"),
        "execution": st.get("execution"),
        "subagent_audit": (st.get("execution") or {}).get("subagent_audit"),
        "review_rounds_count": len(st.get("review_rounds") or []),
        "relay_detail": None,
    }
    run_path = (st.get("execution") or {}).get("run_path")
    if run_path and Path(run_path).exists():
        exec_backend = _make_backend(state_root, prof, relay_bin=relay_bin, backend=backend)
        out["relay_detail"] = exec_backend.status_detail(Path(run_path))
    return out
