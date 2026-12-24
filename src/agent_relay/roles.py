"""Declarative role, model, reasoning effort, and weight configuration with CLI --override support."""
from dataclasses import dataclass, field, asdict, fields
import json
import math
from pathlib import Path

from . import config, store

EFFORTS = ("low", "medium", "high", "xhigh", "max")
AUTHORITIES = ("lead", "co_analyst", "challenger", "executor", "reviewer")
SANDBOX_MODES = ("safe", "workspace-write", "danger")
VERIFY_POLICIES = ("off", "ask", "auto")

class Record:
    to_dict = asdict

    @classmethod
    def from_dict(cls, data, *, default_stage=None, default_authority=None):
        values = {f.name: data[f.name] for f in fields(cls) if data and f.name in data}
        if default_stage:
            values.setdefault("stage", default_stage)
            if default_authority:
                values.setdefault("authority", default_authority)
            if default_stage == "execution":
                values.setdefault("sandbox", "workspace-write")
                values.setdefault("timeout_sec", 1200)
        try:
            return cls(**values)
        except TypeError as exc:
            raise ValueError(f"Invalid {cls.__name__}: {exc}") from exc

def choice(value, options, label):
    if value not in options:
        raise ValueError(f"Invalid {label} {value!r}, expected one of {options}")
    return value

@dataclass
class RoleSpec(Record):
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
        self.role_id = self.role_id.strip()
        self.provider = self.provider.strip().lower()
        self.partner_slot = self.partner_slot.strip() or self.role_id
        self.weight = float(self.weight)
        self.timeout_sec = int(self.timeout_sec)
        if not self.provider or not self.role_id or self.timeout_sec <= 0:
            raise ValueError("Expected role_id, provider and positive timeout_sec")
        if not math.isfinite(self.weight) or self.weight < 0:
            raise ValueError("Invalid weight")
        choice(self.stage, ("analysis", "execution", "review"), "stage")
        self.authority = choice(self.authority.lower(), AUTHORITIES, "authority")
        self.dispatch_mode = choice(self.dispatch_mode.lower(), ("separate_session", "in_session_subagent"), "dispatch_mode")
        choice(self.sandbox, SANDBOX_MODES, "sandbox")
        for key in ("model", "delegate_model", "effort", "delegate_effort"):
            value = (getattr(self, key) or "").strip()
            if value.lower() in ("", "none", "null"):
                value = None
            elif key.endswith("effort"):
                value = choice(value.lower(), EFFORTS, key)
            setattr(self, key, value)
        flag = str(self.delegate_fork_context).lower()
        choice(flag, ("true", "false", "1", "0", "yes", "no", "on", "off"), "delegate_fork_context")
        self.delegate_fork_context = flag in ("true", "1", "yes", "on")
        if any(config.SECRET_ENV_RE.search(k) for k in self.env):
            raise ValueError("Supply secrets via process environment only")

@dataclass
class ArbitrationPolicy(Record):
    mode: str = "evidence_weighted"
    hard_evidence_types: list[str] = field(default_factory=lambda: ["code_line", "test_output", "math_proof", "experiment_metric"])
    max_challenge_rounds: int = 1
    min_debate_rounds: int = 1

    def __post_init__(self) -> None:
        choice(self.mode, ("evidence_weighted", "human_gate"), "arbitration mode")
        self.hard_evidence_types = list(self.hard_evidence_types)
        if not self.hard_evidence_types or self.max_challenge_rounds < 0:
            raise ValueError("Invalid arbitration settings")
        if type(self.min_debate_rounds) is not int or not 1 <= self.min_debate_rounds <= 5:
            raise ValueError("min_debate_rounds must be an integer from 1 to 5")

@dataclass
class ExecutionBackendConfig(Record):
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
        choice(self.kind, ("agent_relay",), "execution_backend.kind")
        choice(self.verify_policy, VERIFY_POLICIES, "verify_policy")
        choice(self.helper_policy, ("off", "readonly", "worktree"), "helper_policy")
        choice(self.sandbox, SANDBOX_MODES, "sandbox")
        if self.verify_timeout <= 0 or self.limit < 0 or not math.isfinite(self.min_free_gib) or self.min_free_gib < 0:
            raise ValueError("Invalid execution limits")

@dataclass
class WorkflowProfile(Record):
    name: str
    analysts: list[RoleSpec]
    executor: RoleSpec
    reviewer: RoleSpec
    arbitration: ArbitrationPolicy = field(default_factory=ArbitrationPolicy)
    execution_backend: ExecutionBackendConfig = field(default_factory=ExecutionBackendConfig)

    def __post_init__(self):
        if len(self.all_roles()) != len(self.analysts) + 2:
            raise ValueError("Duplicate role_id")
        if any(a.stage != "analysis" for a in self.analysts) or self.executor.stage != "execution" or self.reviewer.stage != "review":
            raise ValueError("Invalid role stage")
        self.normalized_weights()

    @classmethod
    def from_dict(cls, data):
        return cls(data.get("name", "default"),
                   [RoleSpec.from_dict(a, default_stage="analysis") for a in data.get("analysts", [])],
                   RoleSpec.from_dict(data.get("executor"), default_stage="execution", default_authority="executor"),
                   RoleSpec.from_dict(data.get("reviewer"), default_stage="review", default_authority="reviewer"),
                   ArbitrationPolicy.from_dict(data.get("arbitration")),
                   ExecutionBackendConfig.from_dict(data.get("execution_backend")))

    def normalized_weights(self):
        total = sum(a.weight for a in self.analysts)
        if total <= 0 or not math.isfinite(total):
            raise ValueError("Expected positive finite total analyst weight")
        return {a.role_id: a.weight / total for a in self.analysts}

    @property
    def lead_analyst(self):
        return max(self.analysts, key=lambda a: (a.authority == "lead", a.weight))

    def all_roles(self):
        return {a.role_id: a for a in (*self.analysts, self.executor, self.reviewer)}

    def get_role(self, role_id):
        roles = self.all_roles()
        roles.setdefault("executor", self.executor)
        roles.setdefault("reviewer", self.reviewer)
        if role_id not in roles:
            raise ValueError(f"Unknown role_id {role_id!r}")
        return roles[role_id]

    def apply_overrides(self, overrides):
        data = self.to_dict()
        targets = {a["role_id"]: a for a in (*data["analysts"], data["executor"], data["reviewer"])}
        targets.update(executor=data["executor"], reviewer=data["reviewer"])
        keys = ("provider", "model", "effort", "weight")
        for raw in overrides or ():
            lhs, value = map(str.strip, raw.split("=", 1))
            role, _, attr = lhs.rpartition(".")
            if lhs in targets and value.count(":") < 4:
                targets[lhs].update((k, v.strip()) for k, v in zip(keys, value.split(":")) if v.strip())
            elif role in targets and attr in (*keys, "authority", "sandbox", "partner_slot", "timeout_sec",
                                             "dispatch_mode", "delegate_model", "delegate_effort", "delegate_fork_context"):
                targets[role][attr] = value
            else:
                raise ValueError(f"Invalid --override {raw!r}")
        return self.from_dict(data)

def default_profile():
    return WorkflowProfile("default_oss", [
        RoleSpec("analysis.host", "analysis", "host", "claude-sonnet-4-5", weight=.35),
        RoleSpec("analysis.lead", "analysis", "codex", "gpt-5-codex", "high", .65, "lead")],
        RoleSpec("execution.worker", "execution", "codex", "gpt-5-codex", "xhigh",
                 authority="executor", sandbox="workspace-write", timeout_sec=1200),
        RoleSpec("review.lead", "review", "deepseek", "deepseek-reasoner", "high", authority="reviewer"))

def profile_path(path: Path | str | None = None) -> Path | None:
    if path is not None:
        return Path(path).expanduser().resolve()
    default = config.roles_config_path()
    return default if default.is_file() else None

def load_profile(path=None, *, overrides=None):
    p = profile_path(path)
    if p is None:
        return default_profile().apply_overrides(overrides)
    parse = json.loads if p.suffix.lower() == ".json" else config.loads_toml
    return WorkflowProfile.from_dict(parse(p.read_text(encoding="utf-8"))).apply_overrides(overrides)

def render_profile_toml(prof: WorkflowProfile) -> str:
    """Serialize fixed profile fields only. Runtime environment mappings never travel."""
    data = prof.to_dict()
    for role in [*data["analysts"], data["executor"], data["reviewer"]]:
        role.pop("env", None)

    text = config.dump_profile_sections(data)
    parsed = WorkflowProfile.from_dict(config.loads_toml(text))
    if parsed.to_dict() != WorkflowProfile.from_dict(data).to_dict():
        raise ValueError("Profile did not round-trip through TOML")
    return text

def save_profile(prof: WorkflowProfile, path: Path | str) -> Path:
    path = Path(path).expanduser().absolute()
    store.atomic_write(path, render_profile_toml(prof))
    return path
