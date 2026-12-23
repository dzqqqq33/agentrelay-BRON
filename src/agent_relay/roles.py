"""Declarative role, model, reasoning effort, and weight configuration with CLI --override support."""
from dataclasses import dataclass, field, replace
import json
import math
import re
from pathlib import Path

from . import config, store, verification

STAGES = ("analysis", "execution", "review")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
AUTHORITIES = ("lead", "co_analyst", "challenger", "executor", "reviewer")
SANDBOX_MODES = ("safe", "workspace-write", "danger")
DISPATCH_MODES = ("separate_session", "in_session_subagent")
ARBITRATION_MODES = ("evidence_weighted", "human_gate")
VERIFY_POLICIES = ("off", "ask", "auto")
HELPER_POLICIES = ("off", "readonly", "worktree")
EXECUTION_BACKEND_KINDS = ("agent_relay",)
_DOT_OVERRIDE_ATTRS = frozenset((
    "dispatch_mode",
    "delegate_model",
    "delegate_effort",
    "delegate_fork_context",
    "partner_slot",
    "authority",
    "sandbox",
    "timeout_sec",
))
DEFAULT_HARD_EVIDENCE_TYPES = (
    "code_line",
    "test_output",
    "math_proof",
    "experiment_metric",
)


def _parse_bool(value, *, label: str = "boolean") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"Invalid {label}: {value!r} (expected true/false)")


@dataclass
class RoleSpec:
    role_id: str
    stage: str
    provider: str
    model: str | None = None
    effort: str | None = None
    weight: float = 1.0
    authority: str = "co_analyst"
    sandbox: str = "safe"
    partner_slot: str = ""
    cmd: str | None = None
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    timeout_sec: int = 300
    dispatch_mode: str = "separate_session"
    delegate_model: str | None = None
    delegate_effort: str | None = None
    delegate_fork_context: bool = False

    def __post_init__(self) -> None:
        self.role_id = str(self.role_id).strip()
        if not self.role_id:
            raise ValueError("RoleSpec.role_id must be non-empty")
        if self.stage not in STAGES:
            raise ValueError(f"Invalid stage {self.stage!r} for role {self.role_id!r} (expected one of {STAGES})")
        self.provider = str(self.provider).strip().lower()
        if not self.provider:
            raise ValueError(f"RoleSpec.provider must be non-empty for role {self.role_id!r}")
        if self.model is not None:
            m = str(self.model).strip()
            self.model = m if m else None
        if self.effort is not None:
            e = str(self.effort).strip().lower()
            if not e or e == "none":
                self.effort = None
            elif e not in EFFORTS:
                raise ValueError(
                    f"Invalid effort {self.effort!r} for role {self.role_id!r} (expected one of {EFFORTS})"
                )
            else:
                self.effort = e
        self.weight = float(self.weight)
        if not math.isfinite(self.weight) or self.weight < 0.0:
            raise ValueError(f"Invalid weight {self.weight!r} for role {self.role_id!r}: must be finite and >= 0")
        self.authority = str(self.authority).strip().lower()
        if self.authority not in AUTHORITIES:
            raise ValueError(
                f"Invalid authority {self.authority!r} for role {self.role_id!r} (expected one of {AUTHORITIES})"
            )
        if self.sandbox not in SANDBOX_MODES:
            raise ValueError(
                f"Invalid sandbox {self.sandbox!r} for role {self.role_id!r} (expected one of {SANDBOX_MODES})"
            )
        slot = str(self.partner_slot).strip() if self.partner_slot else ""
        self.partner_slot = slot or self.role_id
        if self.cmd is not None:
            c = str(self.cmd).strip()
            self.cmd = c if c else None
        self.extra_args = [str(x) for x in (self.extra_args or [])]
        self.env = {str(k): str(v) for k, v in (self.env or {}).items()}
        if any(config.SECRET_ENV_RE.search(k) for k in self.env):
            raise ValueError("Role settings are persisted. Supply secrets via process environment only.")
        self.timeout_sec = int(self.timeout_sec)
        if self.timeout_sec <= 0:
            raise ValueError(f"Invalid timeout_sec {self.timeout_sec!r} for role {self.role_id!r}: must be > 0")
        dm = str(self.dispatch_mode or "separate_session").strip().lower()
        if dm not in DISPATCH_MODES:
            raise ValueError(
                f"Invalid dispatch_mode {self.dispatch_mode!r} for role {self.role_id!r} "
                f"(expected one of {DISPATCH_MODES})"
            )
        self.dispatch_mode = dm
        if self.delegate_model is not None:
            dmod = str(self.delegate_model).strip()
            self.delegate_model = dmod if dmod and dmod.lower() not in ("none", "null") else None
        if self.delegate_effort is not None:
            deff = str(self.delegate_effort).strip().lower()
            if not deff or deff in ("none", "null"):
                self.delegate_effort = None
            elif deff not in EFFORTS:
                raise ValueError(
                    f"Invalid delegate_effort {self.delegate_effort!r} for role {self.role_id!r} "
                    f"(expected one of {EFFORTS})"
                )
            else:
                self.delegate_effort = deff
        self.delegate_fork_context = _parse_bool(
            self.delegate_fork_context, label=f"delegate_fork_context for role {self.role_id!r}"
        )

    def to_dict(self) -> dict:
        return {
            "role_id": self.role_id,
            "stage": self.stage,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "weight": self.weight,
            "authority": self.authority,
            "sandbox": self.sandbox,
            "partner_slot": self.partner_slot,
            "cmd": self.cmd,
            "extra_args": list(self.extra_args),
            "env": dict(self.env),
            "timeout_sec": self.timeout_sec,
            "dispatch_mode": self.dispatch_mode,
            "delegate_model": self.delegate_model,
            "delegate_effort": self.delegate_effort,
            "delegate_fork_context": self.delegate_fork_context,
        }

    @classmethod
    def from_dict(cls, data: dict, *, default_stage: str | None = None, default_authority: str | None = None) -> "RoleSpec":
        if not isinstance(data, dict):
            raise ValueError("Role specification must be a mapping")
        stage = data.get("stage") or default_stage
        if not stage:
            raise ValueError(f"Role {data.get('role_id')!r} missing required 'stage'")
        authority = data.get("authority") or default_authority or (
            "executor" if stage == "execution" else ("reviewer" if stage == "review" else "co_analyst")
        )
        default_sandbox = "workspace-write" if stage == "execution" else "safe"
        default_timeout = 1200 if stage == "execution" else 300
        return cls(
            role_id=data["role_id"],
            stage=stage,
            provider=data["provider"],
            model=data.get("model"),
            effort=data.get("effort"),
            weight=data.get("weight", 1.0),
            authority=authority,
            sandbox=data.get("sandbox", default_sandbox),
            partner_slot=data.get("partner_slot", ""),
            cmd=data.get("cmd"),
            extra_args=list(data.get("extra_args") or []),
            env=dict(data.get("env") or {}),
            timeout_sec=int(data.get("timeout_sec", default_timeout)),
            dispatch_mode=data.get("dispatch_mode", "separate_session"),
            delegate_model=data.get("delegate_model"),
            delegate_effort=data.get("delegate_effort"),
            delegate_fork_context=data.get("delegate_fork_context", False),
        )


@dataclass
class ArbitrationPolicy:
    mode: str = "evidence_weighted"
    hard_evidence_types: tuple[str, ...] = DEFAULT_HARD_EVIDENCE_TYPES
    max_challenge_rounds: int = 1
    min_debate_rounds: int = 1

    def __post_init__(self) -> None:
        if self.mode not in ARBITRATION_MODES:
            raise ValueError(f"Invalid arbitration mode {self.mode!r} (expected one of {ARBITRATION_MODES})")
        self.hard_evidence_types = tuple(str(x).strip() for x in self.hard_evidence_types if str(x).strip())
        if not self.hard_evidence_types:
            raise ValueError("ArbitrationPolicy.hard_evidence_types must not be empty")
        if type(self.min_debate_rounds) is not int or not 1 <= self.min_debate_rounds <= 5:
            raise ValueError("min_debate_rounds must be an integer from 1 to 5")
        self.max_challenge_rounds = int(self.max_challenge_rounds)
        if self.max_challenge_rounds < 0:
            raise ValueError("ArbitrationPolicy.max_challenge_rounds must be >= 0")

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "hard_evidence_types": list(self.hard_evidence_types),
            "max_challenge_rounds": self.max_challenge_rounds,
            "min_debate_rounds": self.min_debate_rounds,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "ArbitrationPolicy":
        if not data:
            return cls()
        return cls(
            mode=data.get("mode", "evidence_weighted"),
            hard_evidence_types=tuple(data.get("hard_evidence_types") or DEFAULT_HARD_EVIDENCE_TYPES),
            min_debate_rounds=data.get("min_debate_rounds", 1),
            max_challenge_rounds=int(data.get("max_challenge_rounds", 1)),
        )


@dataclass
class ExecutionBackendConfig:
    kind: str = "agent_relay"
    relay_bin: str | None = None
    verify_policy: str = "ask"
    verify_cmd: str | None = None
    verify_timeout: int = 300
    helper_policy: str = "off"
    sandbox: str = "workspace-write"
    limit: int = 3
    min_free_gib: float = 0.0
    agy_reviewer: str | None = None
    notify_cmd: str | None = None

    def __post_init__(self) -> None:
        self.kind = str(self.kind or "agent_relay").strip()
        if self.kind not in EXECUTION_BACKEND_KINDS:
            raise ValueError(
                f"Invalid execution_backend.kind {self.kind!r} (expected one of {EXECUTION_BACKEND_KINDS})"
            )
        if self.relay_bin is not None:
            rb = str(self.relay_bin).strip()
            self.relay_bin = rb if rb else None
        if self.verify_policy not in VERIFY_POLICIES:
            raise ValueError(f"Invalid verify_policy {self.verify_policy!r} (expected one of {VERIFY_POLICIES})")
        if self.verify_cmd is not None:
            vc = str(self.verify_cmd).strip()
            self.verify_cmd = vc if vc else None
        self.verify_timeout = int(self.verify_timeout)
        if self.verify_timeout <= 0:
            raise ValueError("verify_timeout must be > 0")
        if self.helper_policy not in HELPER_POLICIES:
            raise ValueError(f"Invalid helper_policy {self.helper_policy!r} (expected one of {HELPER_POLICIES})")
        if self.sandbox not in SANDBOX_MODES:
            raise ValueError(f"Invalid execution_backend.sandbox {self.sandbox!r} (expected one of {SANDBOX_MODES})")
        self.limit = int(self.limit)
        if self.limit < 0:
            raise ValueError("execution_backend.limit must be >= 0")
        self.min_free_gib = float(self.min_free_gib)
        if self.min_free_gib < 0.0:
            raise ValueError("execution_backend.min_free_gib must be >= 0")
        if self.agy_reviewer is not None:
            ar = str(self.agy_reviewer).strip()
            self.agy_reviewer = ar if ar else None
        if self.notify_cmd is not None:
            nc = str(self.notify_cmd).strip()
            self.notify_cmd = nc if nc else None

    def to_dict(self) -> dict:
        out = {
            "kind": self.kind,
            "relay_bin": self.relay_bin,
            "verify_policy": self.verify_policy,
            "verify_cmd": self.verify_cmd,
            "verify_timeout": self.verify_timeout,
            "helper_policy": self.helper_policy,
            "sandbox": self.sandbox,
            "limit": self.limit,
            "min_free_gib": self.min_free_gib,
        }
        if self.agy_reviewer is not None:
            out["agy_reviewer"] = self.agy_reviewer
        if self.notify_cmd is not None:
            out["notify_cmd"] = self.notify_cmd
        return out

    @classmethod
    def from_dict(cls, data: dict | None) -> "ExecutionBackendConfig":
        if not data:
            return cls()
        return cls(
            kind=data.get("kind", "agent_relay"),
            relay_bin=data.get("relay_bin"),
            verify_policy=data.get("verify_policy", "ask"),
            verify_cmd=data.get("verify_cmd"),
            verify_timeout=int(data.get("verify_timeout", 300)),
            helper_policy=data.get("helper_policy", "off"),
            sandbox=data.get("sandbox", "workspace-write"),
            limit=int(data.get("limit", 3)),
            min_free_gib=float(data.get("min_free_gib", 0.0)),
            agy_reviewer=data.get("agy_reviewer"),
            notify_cmd=data.get("notify_cmd"),
        )


@dataclass
class BenchmarksConfig:
    file: str | None = None
    default_focus: str = "overall"
    temperature: float = 10.0
    min_weight: float = 0.15
    max_weight: float = 0.80
    ask_focus: bool = True

    def __post_init__(self) -> None:
        if self.file is not None:
            f = str(self.file).strip()
            self.file = f if f else None
        self.ask_focus = _parse_bool(self.ask_focus, label="benchmarks.ask_focus")
        self.default_focus = str(self.default_focus or "overall").strip().lower() or "overall"
        self.temperature = float(self.temperature)
        if not math.isfinite(self.temperature) or self.temperature <= 0.0:
            raise ValueError("benchmarks.temperature must be finite and > 0")
        self.min_weight = float(self.min_weight)
        self.max_weight = float(self.max_weight)
        if not (0.0 <= self.min_weight <= self.max_weight <= 1.0):
            raise ValueError("benchmarks min_weight/max_weight must satisfy 0 <= min_weight <= max_weight <= 1")

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "default_focus": self.default_focus,
            "ask_focus": self.ask_focus,
            "temperature": self.temperature,
            "min_weight": self.min_weight,
            "max_weight": self.max_weight,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "BenchmarksConfig":
        if not data:
            return cls()
        return cls(
            file=data.get("file"),
            default_focus=data.get("default_focus", "overall"),
            ask_focus=data.get("ask_focus", True),
            temperature=float(data.get("temperature", 10.0)),
            min_weight=float(data.get("min_weight", 0.15)),
            max_weight=float(data.get("max_weight", 0.80)),
        )


@dataclass
class WorkflowProfile:
    name: str
    analysts: list[RoleSpec]
    executor: RoleSpec
    reviewer: RoleSpec
    arbitration: ArbitrationPolicy = field(default_factory=ArbitrationPolicy)
    execution_backend: ExecutionBackendConfig = field(default_factory=ExecutionBackendConfig)
    benchmarks: BenchmarksConfig = field(default_factory=BenchmarksConfig)

    def __post_init__(self) -> None:
        self.name = str(self.name).strip() or "default"
        if not self.analysts:
            raise ValueError("WorkflowProfile requires at least one analyst")
        seen: set[str] = set()
        for a in self.analysts:
            if a.stage != "analysis":
                raise ValueError(f"Analyst {a.role_id!r} must have stage='analysis'")
            if a.role_id in seen:
                raise ValueError(f"Duplicate analyst role_id: {a.role_id!r}")
            seen.add(a.role_id)
        if sum(a.weight for a in self.analysts) <= 0.0:
            raise ValueError("Sum of analyst weights must be strictly positive")
        if self.executor.stage != "execution":
            raise ValueError(f"Executor {self.executor.role_id!r} must have stage='execution'")
        if self.reviewer.stage != "review":
            raise ValueError(f"Reviewer {self.reviewer.role_id!r} must have stage='review'")

    def normalized_weights(self) -> dict[str, float]:
        total = sum(a.weight for a in self.analysts)
        if total <= 0.0:
            raise ValueError("Sum of analyst weights must be strictly positive")
        return {a.role_id: a.weight / total for a in self.analysts}

    @property
    def lead_analyst(self) -> RoleSpec:
        explicit = [a for a in self.analysts if a.authority == "lead"]
        candidates = explicit if explicit else list(self.analysts)
        best = candidates[0]
        for cand in candidates[1:]:
            if cand.weight > best.weight:
                best = cand
        return best

    def all_roles(self) -> dict[str, RoleSpec]:
        out: dict[str, RoleSpec] = {}
        for a in self.analysts:
            out[a.role_id] = a
        out[self.executor.role_id] = self.executor
        out[self.reviewer.role_id] = self.reviewer
        return out

    def get_role(self, role_id: str) -> RoleSpec:
        roles = self.all_roles()
        if role_id in roles:
            return roles[role_id]
        if role_id == "executor":
            return self.executor
        if role_id == "reviewer":
            return self.reviewer
        raise ValueError(f"Unknown role_id {role_id!r}. Available: {', '.join(sorted(roles))}")

    def apply_overrides(self, overrides: list[str] | None) -> "WorkflowProfile":
        """Apply CLI --override <role_id>=<provider>:<model>:<effort>:<weight> or <role_id>.<attr>=<val>."""
        if not overrides:
            return WorkflowProfile.from_dict(self.to_dict())
        analysts = [replace(a, extra_args=list(a.extra_args), env=dict(a.env)) for a in self.analysts]
        executor = replace(self.executor, extra_args=list(self.executor.extra_args), env=dict(self.executor.env))
        reviewer = replace(self.reviewer, extra_args=list(self.reviewer.extra_args), env=dict(self.reviewer.env))

        benchmarks = replace(self.benchmarks)
        for raw in overrides:
            role_id, parsed = parse_override_spec(raw)
            if role_id == "benchmarks" and "ask_focus" in parsed:
                benchmarks = replace(benchmarks, **parsed)
                continue
            matched = False
            for idx, a in enumerate(analysts):
                if a.role_id == role_id:
                    analysts[idx] = _apply_parsed_override(a, parsed)
                    matched = True
            if executor.role_id == role_id or role_id == "executor":
                executor = _apply_parsed_override(executor, parsed)
                matched = True
            if reviewer.role_id == role_id or role_id == "reviewer":
                reviewer = _apply_parsed_override(reviewer, parsed)
                matched = True
            if not matched:
                known = sorted({*(a.role_id for a in analysts), executor.role_id, reviewer.role_id})
                raise ValueError(f"Override target {role_id!r} not found in profile. Known roles: {', '.join(known)}")

        return WorkflowProfile(
            name=self.name,
            analysts=analysts,
            executor=executor,
            reviewer=reviewer,
            arbitration=ArbitrationPolicy.from_dict(self.arbitration.to_dict()),
            execution_backend=ExecutionBackendConfig.from_dict(self.execution_backend.to_dict()),
            benchmarks=benchmarks,
        )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "analysts": [a.to_dict() for a in self.analysts],
            "executor": self.executor.to_dict(),
            "reviewer": self.reviewer.to_dict(),
            "arbitration": self.arbitration.to_dict(),
            "execution_backend": self.execution_backend.to_dict(),
            "benchmarks": self.benchmarks.to_dict(),
        }

    def summary_dict(self) -> dict:
        weights = self.normalized_weights()
        lead = self.lead_analyst
        return {
            "name": self.name,
            "lead_analyst": lead.role_id,
            "normalized_weights": weights,
            "analysts": [
                {**a.to_dict(), "normalized_weight": round(weights[a.role_id], 6), "is_lead": a.role_id == lead.role_id}
                for a in self.analysts
            ],
            "executor": self.executor.to_dict(),
            "reviewer": self.reviewer.to_dict(),
            "arbitration": self.arbitration.to_dict(),
            "execution_backend": self.execution_backend.to_dict(),
            "benchmarks": self.benchmarks.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WorkflowProfile":
        if not isinstance(data, dict):
            raise ValueError("WorkflowProfile config must be a mapping")
        raw_analysts = data.get("analysts")
        if not isinstance(raw_analysts, list) or not raw_analysts:
            raise ValueError("WorkflowProfile requires a non-empty 'analysts' list")
        analysts = [RoleSpec.from_dict(item, default_stage="analysis") for item in raw_analysts]
        raw_exec = data.get("executor")
        if not isinstance(raw_exec, dict):
            raise ValueError("WorkflowProfile requires an 'executor' section")
        executor = RoleSpec.from_dict(raw_exec, default_stage="execution", default_authority="executor")
        raw_rev = data.get("reviewer")
        if not isinstance(raw_rev, dict):
            raise ValueError("WorkflowProfile requires a 'reviewer' section")
        reviewer = RoleSpec.from_dict(raw_rev, default_stage="review", default_authority="reviewer")
        return cls(
            name=data.get("name", "default"),
            analysts=analysts,
            executor=executor,
            reviewer=reviewer,
            arbitration=ArbitrationPolicy.from_dict(data.get("arbitration")),
            execution_backend=ExecutionBackendConfig.from_dict(data.get("execution_backend")),
            benchmarks=BenchmarksConfig.from_dict(data.get("benchmarks")),
        )


def parse_override_spec(raw: str) -> tuple[str, dict]:
    """Parse '<role_id>=<provider>:<model>:<effort>:<weight>' or '<role_id>.<attr>=<val>' into (role_id, updates)."""
    if not isinstance(raw, str) or "=" not in raw:
        raise ValueError(
            f"Invalid --override {raw!r}: expected '<role_id>=<provider>:<model>:<effort>:<weight>' "
            "or '<role_id>.<attr>=<val>'"
        )
    lhs, rhs = raw.split("=", 1)
    lhs = lhs.strip()
    if not lhs:
        raise ValueError(f"Invalid --override {raw!r}: missing role_id before '='")

    if lhs == "benchmarks.ask_focus":
        return "benchmarks", {"ask_focus": _parse_bool(rhs, label=lhs)}
    if "." in lhs:
        base_role, attr = lhs.rsplit(".", 1)
        attr_clean = attr.strip()
        if attr_clean in _DOT_OVERRIDE_ATTRS:
            role_id = base_role.strip()
            if not role_id:
                raise ValueError(f"Invalid --override {raw!r}: missing role_id before '.{attr_clean}'")
            val_s = rhs.strip()
            if attr_clean == "dispatch_mode":
                return role_id, {"dispatch_mode": val_s.lower()}
            if attr_clean == "delegate_model":
                return role_id, {"delegate_model": None if val_s.lower() in ("", "none", "null") else val_s}
            if attr_clean == "delegate_effort":
                return role_id, {"delegate_effort": None if val_s.lower() in ("", "none", "null") else val_s.lower()}
            if attr_clean == "delegate_fork_context":
                return role_id, {"delegate_fork_context": _parse_bool(val_s, label=f"--override {raw!r}")}
            if attr_clean == "partner_slot":
                return role_id, {"partner_slot": val_s}
            if attr_clean == "authority":
                return role_id, {"authority": val_s.lower()}
            if attr_clean == "sandbox":
                return role_id, {"sandbox": val_s.lower()}
            if attr_clean == "timeout_sec":
                try:
                    return role_id, {"timeout_sec": int(val_s)}
                except ValueError as exc:
                    raise ValueError(f"Invalid timeout_sec {val_s!r} in --override {raw!r}") from exc

    role_id = lhs
    parts = rhs.split(":")
    if len(parts) > 4:
        raise ValueError(
            f"Invalid --override {raw!r}: expected at most 4 colon-separated fields "
            f"(provider:model:effort:weight), got {len(parts)}"
        )
    while len(parts) < 4:
        parts.append("")
    prov_s, model_s, effort_s, weight_s = [p.strip() for p in parts]
    updates: dict = {}
    if prov_s:
        updates["provider"] = prov_s.lower()
    if model_s:
        updates["model"] = None if model_s.lower() in ("none", "null") else model_s
    if effort_s:
        updates["effort"] = None if effort_s.lower() in ("none", "null") else effort_s.lower()
    if weight_s:
        try:
            updates["weight"] = float(weight_s)
        except ValueError as exc:
            raise ValueError(f"Invalid weight {weight_s!r} in --override {raw!r}") from exc
    return role_id, updates


def split_overrides_for_focus(overrides: list[str] | None) -> tuple[list[str], list[str]]:
    """Split overrides into (identity/config overrides applied before focus, weight/authority overrides applied after)."""
    pre: list[str] = []
    post: list[str] = []
    for raw in overrides or []:
        _, parsed = parse_override_spec(raw)
        if set(parsed.keys()).issubset({"weight", "authority"}):
            post.append(raw)
        elif "weight" in parsed or "authority" in parsed:
            pre.append(raw)
            post.append(raw)
        else:
            pre.append(raw)
    return pre, post


def _format_delegate_cell(role: RoleSpec) -> str:
    if role.delegate_model and role.delegate_effort:
        return f"{role.delegate_model}:{role.delegate_effort}"
    if role.delegate_model:
        return role.delegate_model
    if role.delegate_effort:
        return f"-:{role.delegate_effort}"
    return "-"


def format_roles_table(prof: WorkflowProfile) -> str:
    """Render a compact human-readable table of resolved roles, dispatch mode, and subagent delegate config."""
    weights = prof.normalized_weights()
    lead_id = prof.lead_analyst.role_id
    lines = [
        f"Profile: {prof.name}",
        f"Arbitration: mode={prof.arbitration.mode} | min_debate_rounds={prof.arbitration.min_debate_rounds} | max_challenge_rounds={prof.arbitration.max_challenge_rounds} "
        f"| hard_evidence={','.join(prof.arbitration.hard_evidence_types)}",
        f"ExecutionBackend: kind={prof.execution_backend.kind} | verify={prof.execution_backend.verify_policy} "
        f"| helper={prof.execution_backend.helper_policy} | sandbox={prof.execution_backend.sandbox}",
        f"Benchmarks: default_focus={prof.benchmarks.default_focus} | ask_focus={str(prof.benchmarks.ask_focus).lower()} | T={prof.benchmarks.temperature} "
        f"| bounds=[{prof.benchmarks.min_weight:.2f}, {prof.benchmarks.max_weight:.2f}]",
        "",
        f"{'ROLE_ID':<20} {'STAGE':<10} {'PROVIDER':<10} {'MODEL':<18} {'EFFORT':<7} {'WEIGHT':<14} "
        f"{'AUTH':<11} {'SANDBOX':<15} {'MODE':<20} {'DELEGATE':<22} SLOT",
        "-" * 168,
    ]
    for a in prof.analysts:
        tag = "*" if a.role_id == lead_id else ""
        w_str = f"{a.weight:.2f} ({weights[a.role_id]:.2f}){tag}"
        mode_str = a.dispatch_mode if a.dispatch_mode != "separate_session" else "-"
        lines.append(
            f"{a.role_id:<20} {a.stage:<10} {a.provider:<10} {(a.model or '-'):<18} {(a.effort or '-'):<7} "
            f"{w_str:<14} {a.authority:<11} {a.sandbox:<15} {mode_str:<20} {_format_delegate_cell(a):<22} {a.partner_slot}"
        )
    for r in (prof.executor, prof.reviewer):
        mode_str = r.dispatch_mode if (r.stage == "execution" or r.dispatch_mode != "separate_session") else "-"
        lines.append(
            f"{r.role_id:<20} {r.stage:<10} {r.provider:<10} {(r.model or '-'):<18} {(r.effort or '-'):<7} "
            f"{'-':<14} {r.authority:<11} {r.sandbox:<15} {mode_str:<20} {_format_delegate_cell(r):<22} {r.partner_slot}"
        )
    return "\n".join(lines)


def _apply_parsed_override(role: RoleSpec, updates: dict) -> RoleSpec:
    data = role.to_dict()
    data.update(updates)
    return RoleSpec.from_dict(data)


def default_profile() -> WorkflowProfile:
    """Built-in open-source default workflow profile using public models."""
    return WorkflowProfile(
        name="default_oss",
        analysts=[
            RoleSpec(
                role_id="analysis.host",
                stage="analysis",
                provider="host",
                model="claude-sonnet-4-5",
                effort=None,
                weight=0.35,
                authority="co_analyst",
                sandbox="safe",
            ),
            RoleSpec(
                role_id="analysis.lead",
                stage="analysis",
                provider="codex",
                model="gpt-5-codex",
                effort="high",
                weight=0.65,
                authority="lead",
                sandbox="safe",
            ),
        ],
        executor=RoleSpec(
            role_id="execution.worker",
            stage="execution",
            provider="codex",
            model="gpt-5-codex",
            effort="xhigh",
            weight=1.0,
            authority="executor",
            sandbox="workspace-write",
            timeout_sec=1200,
        ),
        reviewer=RoleSpec(
            role_id="review.lead",
            stage="review",
            provider="deepseek",
            model="deepseek-reasoner",
            effort="high",
            weight=1.0,
            authority="reviewer",
            sandbox="safe",
        ),
        arbitration=ArbitrationPolicy(),
        execution_backend=ExecutionBackendConfig(),
        benchmarks=BenchmarksConfig(),
    )


def profile_path(path: Path | str | None = None) -> Path | None:
    if path is not None:
        return Path(path).expanduser().resolve()
    default = config.roles_config_path()
    return default if default.is_file() else None


def load_profile(path: Path | str | None = None, *, overrides: list[str] | None = None) -> WorkflowProfile:
    """Load WorkflowProfile from .toml or .json (or ~/.agent-relay/roles.toml / built-in default), then apply overrides."""
    p = profile_path(path)
    if p is None:
        prof = default_profile()
    else:
        if not p.is_file():
            raise FileNotFoundError(f"Profile config not found: {p}")
        text = p.read_text(encoding="utf-8")
        suffix = p.suffix.lower()
        if suffix == ".toml":
            raw = config.loads_toml(text)
        elif suffix == ".json":
            raw = json.loads(text)
        else:
            try:
                raw = config.loads_toml(text)
            except ValueError:
                raw = json.loads(text)
        prof = WorkflowProfile.from_dict(raw)
    return prof.apply_overrides(overrides)


def render_profile_toml(prof: WorkflowProfile) -> str:
    """Serialize fixed profile fields only. Runtime environment mappings never travel."""
    from .weights import parse_focus

    parse_focus(prof.benchmarks.default_focus)
    data = prof.to_dict()
    for role in [*data["analysts"], data["executor"], data["reviewer"]]:
        role.pop("env", None)

    def literal(value):
        # These sections only contain scalars and arrays of strings.
        return json.dumps(value, ensure_ascii=False, allow_nan=False).replace("\x7f", "\\u007f")

    lines = [f'name = {literal(data["name"])}']
    for section in ("benchmarks", "arbitration", "execution_backend", "analysts", "executor", "reviewer"):
        many = section == "analysts"
        for values in data[section] if many else [data[section]]:
            lines.extend(("", f"[[{section}]]" if many else f"[{section}]"))
            for key, value in values.items():
                if value is not None:
                    lines.append(f"{key} = {literal(value)}")
    text = "\n".join(lines) + "\n"
    # Reject credentials in command strings, URLs and split argument lists before writing.
    if verification.redact(text) != text or re.search(
        r'(?i)--(?:api[-_]?key|password|token|secret|auth[-_]?token)\b|://[^/\s"]+:[^/\s"]+@'
        r'|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----', text
    ):
        raise ValueError("Profile contains possible credentials. Use process environment variables instead.")
    parsed = WorkflowProfile.from_dict(config.loads_toml(text))
    if parsed.to_dict() != WorkflowProfile.from_dict(data).to_dict():
        raise ValueError("Profile did not round-trip through TOML")
    return text


def save_profile(prof: WorkflowProfile, path: Path | str) -> Path:
    """Validate before creating or atomically replacing the target."""
    path = Path(path).expanduser().absolute()
    store.atomic_write(path, render_profile_toml(prof))
    return path
