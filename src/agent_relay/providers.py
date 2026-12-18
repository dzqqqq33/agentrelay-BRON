"""Provider adapters & declarative profiles (Codex, Claude Code, DeepSeek, GLM, Kimi, Gemini, Host, Generic)."""
from dataclasses import dataclass
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import http.client
import urllib.error
import urllib.parse
import urllib.request
from itertools import islice
from typing import Iterable

from . import config, store, verification

SANDBOX_MODES = ("safe", "workspace-write", "danger")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

BUILTIN_PROVIDERS: dict[str, dict] = {
    "codex": {
        "cli": "codex",
        "protocol": "codex_exec",
        "stream_format": "codex_jsonl",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {
            "resume": True,
            "fork": True,
            "stream_json": True,
            "output_schema": True,
            "effort": True,
            "tool_use": True,
        },
        "verification_status": "verified",
        "notes": "OpenAI Codex CLI (`codex exec --json`).",
    },
    "claude": {
        "cli": "claude",
        "protocol": "anthropic_messages",
        "stream_format": "claude_stream_json",
        "default_model": None,
        "env": {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        "secret_env_map": {},
        "capabilities": {
            "resume": True,
            "fork": True,
            "stream_json": True,
            "output_schema": False,
            "effort": True,
            "tool_use": True,
        },
        "verification_status": "verified",
        "notes": "Anthropic Claude Code CLI (`claude -p --setting-sources \"\" --output-format stream-json`).",
    },
    "deepseek": {
        "cli": "claude",
        "protocol": "anthropic_messages",
        "stream_format": "claude_stream_json",
        "default_model": "deepseek-chat",
        "env": {
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "API_TIMEOUT_MS": "600000",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        },
        "secret_env_map": {
            "ANTHROPIC_AUTH_TOKEN": "DEEPSEEK_API_KEY",
            "ANTHROPIC_API_KEY": "DEEPSEEK_API_KEY",
        },
        "capabilities": {
            "resume": True,
            "fork": True,
            "stream_json": True,
            "output_schema": False,
            "effort": True,
            "tool_use": True,
        },
        "verification_status": "verified",
        "notes": "DeepSeek via Claude Code Anthropic-compatible endpoint (`DEEPSEEK_API_KEY`).",
    },
    "glm": {
        "cli": "claude",
        "protocol": "anthropic_messages",
        "stream_format": "claude_stream_json",
        "default_model": "glm-4.7",
        "env": {
            "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
            "API_TIMEOUT_MS": "600000",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-4.5-air",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-4.7",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-4.7",
        },
        "secret_env_map": {
            "ANTHROPIC_AUTH_TOKEN": "ZHIPU_API_KEY",
            "ANTHROPIC_API_KEY": "ZHIPU_API_KEY",
        },
        "capabilities": {
            "resume": True,
            "fork": True,
            "stream_json": True,
            "output_schema": False,
            "effort": True,
            "tool_use": True,
        },
        "verification_status": "example_unverified",
        "notes": "Zhipu GLM via Claude Code Anthropic-compatible endpoint (`ZHIPU_API_KEY`); example config pending live check.",
    },
    "kimi": {
        "cli": "claude",
        "protocol": "anthropic_messages",
        "stream_format": "claude_stream_json",
        "default_model": "kimi-k2-thinking",
        "env": {
            "ANTHROPIC_BASE_URL": "https://api.moonshot.cn/anthropic",
            "API_TIMEOUT_MS": "600000",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        },
        "secret_env_map": {
            "ANTHROPIC_AUTH_TOKEN": "MOONSHOT_API_KEY",
            "ANTHROPIC_API_KEY": "MOONSHOT_API_KEY",
        },
        "capabilities": {
            "resume": True,
            "fork": True,
            "stream_json": True,
            "output_schema": False,
            "effort": True,
            "tool_use": True,
        },
        "verification_status": "example_unverified",
        "notes": "Moonshot Kimi via Claude Code Anthropic-compatible endpoint (`MOONSHOT_API_KEY`); example config pending live check.",
    },
    "gemini": {
        "cli": "gemini",
        "protocol": "gemini_cli",
        "stream_format": "gemini_stream_json",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {
            "resume": True,
            "fork": False,
            "stream_json": True,
            "output_schema": False,
            "effort": False,
            "tool_use": True,
        },
        "verification_status": "example_unverified",
        "notes": "Google Gemini CLI (`gemini -p ... -o stream-json`).",
    },
    "host": {
        "cli": "",
        "protocol": "host",
        "stream_format": "none",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {
            "resume": False,
            "fork": False,
            "stream_json": False,
            "output_schema": False,
            "effort": False,
            "tool_use": False,
        },
        "verification_status": "verified",
        "notes": "In-band host session submitting structured payloads directly without spawning a subprocess.",
    },
    "generic": {
        "cli": "",
        "protocol": "generic_cli",
        "stream_format": "auto",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {
            "resume": False,
            "fork": False,
            "stream_json": False,
            "output_schema": False,
            "effort": False,
            "tool_use": True,
        },
        "verification_status": "verified",
        "notes": "Any custom command (stateless context handoff via prompt file & env vars).",
    },
    "manual": {
        "cli": "",
        "protocol": "manual",
        "stream_format": "none",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {
            "resume": False,
            "fork": False,
            "stream_json": False,
            "output_schema": False,
            "effort": False,
            "tool_use": False,
        },
        "verification_status": "verified",
        "notes": "Human or external session posting directly via CLI.",
    },
}

_FENCED_BLOCK_RE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.DOTALL)
_NON_DELEGATION_ITEM_TYPES = frozenset((
    "agent_message",
    "user_message",
    "reasoning",
    "command_execution",
    "file_change",
    "todo_list",
    "plan_update",
    "error",
    "web_search",
))
_NON_SPAWN_COLLAB_TOOLS = frozenset((
    "wait",
    "wait_agent",
    "close_agent",
    "send_input",
    "list_agents",
    "cancel_agent",
    "get_agent_status",
))
_DELEGATION_TOOL_TOKENS = ("spawn_agent", "delegate", "subagent")
_DELEGATION_ITEM_TYPE_TOKENS = ("collab", "subagent", "agent", "tool_call", "tool")
_DELEGATION_TOP_TYPE_TOKENS = ("collab", "spawn_agent", "subagent")


HTTP_PROTOCOL = "openai_compat_http"
_HTTP_ENDPOINTS = {
    "deepseek": ("https://api.deepseek.com/v1", ("DEEPSEEK_API_KEY",)),
    "kimi": ("https://api.moonshot.cn/v1", ("MOONSHOT_API_KEY", "KIMI_API_KEY")),
    "glm": ("https://open.bigmodel.cn/api/paas/v4", ("ZHIPU_API_KEY",)),
    "openai_compat": (None, ("OPENAI_API_KEY",)),
}
for vendor, (base_url, key_names) in _HTTP_ENDPOINTS.items():
    if vendor in BUILTIN_PROVIDERS:
        BUILTIN_PROVIDERS[vendor]["http_base_url"] = base_url
    name = vendor if vendor == "openai_compat" else vendor + "_api"
    BUILTIN_PROVIDERS[name] = dict(
        cli=None, protocol=HTTP_PROTOCOL, stream_format="json", http_base_url=base_url,
        default_model=BUILTIN_PROVIDERS.get(vendor, {}).get("default_model"),
        env={}, secret_env_map={}, capabilities=dict(resume=False, fork=False, stream_json=False,
            output_schema=False, effort=False, tool_use=False),
        verification_status="offline-tested", notes="Analysis/review only via " + " or ".join(key_names),
    )


@dataclass
class RoleRunResult:
    role_id: str
    provider: str
    model: str | None
    exit_code: int
    timed_out: bool
    session_id: str | None
    is_error: bool
    error_message: str | None
    warnings: list[str]
    final_text: str
    events_path: Path
    stderr_path: Path
    final_file: Path
    safe_meta: dict
    subagent_calls: list[dict]
    transport: str | None = None
    fallback_from: str | None = None


def load_providers() -> dict[str, dict]:
    merged = {k: json.loads(json.dumps(v)) for k, v in BUILTIN_PROVIDERS.items()}
    path = config.providers_config_path()
    if path.is_file():
        try:
            raw = config.loads_toml(path.read_text(encoding="utf-8"))
            for name, spec in (raw.get("providers") or {}).items():
                if not isinstance(spec, dict):
                    continue
                base = merged.get(name, json.loads(json.dumps(BUILTIN_PROVIDERS["generic"])))
                base.update({k: v for k, v in spec.items() if k not in ("env", "secret_env_map", "capabilities")})
                for sub in ("env", "secret_env_map", "capabilities"):
                    if isinstance(spec.get(sub), dict):
                        base.setdefault(sub, {}).update(spec[sub])
                base.setdefault("capabilities", {}).setdefault("fork", False)
                base["capabilities"].setdefault("resume", False)
                base["capabilities"].setdefault("output_schema", False)
                base["capabilities"].setdefault("effort", False)
                merged[name] = base
        except (OSError, ValueError):
            pass
    return merged


def get_provider(name: str) -> dict:
    providers = load_providers()
    if name not in providers:
        raise ValueError(f"Unknown provider {name!r}. Available: {', '.join(sorted(providers))}")
    return providers[name]


def validate_session_id(value: str | None, label: str = "session_id") -> str | None:
    """Validate an explicit session ID: reject empty strings, whitespace/control chars, or '-' prefix."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {label}: must be a non-empty string")
    if value.startswith("-"):
        raise ValueError(f"Invalid {label} {value!r}: must not start with '-'")
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(f"Invalid {label} {value!r}: must not contain whitespace or control characters")
    return value


def validate_extra_args(args: list[str]) -> list[str]:
    if not args:
        return []
    forbidden = {"--resume", "--fork", "--fork-session", "--ephemeral", "--last", "--all"}
    for item in args:
        if item in forbidden:
            raise ValueError(f"Managed flag {item!r} cannot be passed via --worker-arg")
    return list(args)


def translate_effort(provider: str, effort: str | None) -> tuple[list[str], dict]:
    """Translate unified reasoning effort into provider-specific CLI arguments and metadata."""
    spec = get_provider(provider)
    protocol = spec["protocol"]
    eff = None if effort is None else str(effort).strip().lower()
    if eff in ("", "none"):
        eff = None
    if eff is not None and eff not in EFFORTS:
        raise ValueError(f"Invalid effort {effort!r} (expected one of {EFFORTS})")

    if protocol == "codex_exec":
        if eff is None:
            return [], {"requested_effort": None, "effective_effort": None, "effort_ignored": False}
        mapped = "xhigh" if eff == "max" else eff
        return ["-c", f'model_reasoning_effort="{mapped}"'], {
            "requested_effort": eff,
            "effective_effort": mapped,
            "effort_ignored": False,
        }

    if protocol == "anthropic_messages":
        if eff is None:
            return [], {"requested_effort": None, "effective_effort": None, "effort_ignored": False}
        mapped = "max" if eff == "xhigh" else eff
        return ["--effort", mapped], {
            "requested_effort": eff,
            "effective_effort": mapped,
            "effort_ignored": False,
        }

    if protocol == "gemini_cli":
        return [], {
            "requested_effort": eff,
            "effective_effort": None,
            "effort_ignored": True,
        }

    if protocol in ("host", "manual"):
        return [], {
            "requested_effort": eff,
            "effective_effort": None,
            "effort_ignored": eff is not None,
        }

    # generic_cli: forwarded via RELAY_EFFORT environment variable
    return [], {
        "requested_effort": eff,
        "effective_effort": eff,
        "effort_ignored": False,
    }


def ensure_pythonpath(env: dict[str, str]) -> dict[str, str]:
    """Ensure PYTHONPATH includes the parent directory of the agent_relay package."""
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg_parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_parent, *parts])
    return env


def detect_git_common_dir(cwd: Path) -> Path | None:
    """Detect the Git common directory when cwd is a linked Git worktree."""
    dot_git = Path(cwd) / ".git"
    if not dot_git.is_file():
        return None
    try:
        lines = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not lines:
        return None
    first_line = lines[0].strip()
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw_gitdir = first_line.split(":", 1)[1].strip()
    if not raw_gitdir:
        return None
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = Path(cwd) / gitdir
    try:
        gitdir = gitdir.resolve()
    except OSError:
        return None
    if not gitdir.is_dir():
        return None
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw_common:
                common = Path(raw_common)
                if not common.is_absolute():
                    common = gitdir / common
                common = common.resolve()
                if common.is_dir():
                    return common
        except OSError:
            pass
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.is_dir():
        return gitdir.parent.parent.resolve()
    return gitdir


def _dedup_paths(paths: list[Path]) -> list[str]:
    """Deduplicate filesystem paths while preserving order."""
    out: list[str] = []
    seen: set[str] = set()
    for item in paths:
        p = Path(item)
        raw = str(p)
        try:
            key = str(p.resolve())
        except OSError:
            key = raw
        if key in seen:
            continue
        seen.add(key)
        out.append(raw)
    return out


def build_launch_spec(
    *,
    provider_name: str,
    prompt: str,
    prompt_file: Path,
    final_file: Path,
    run_dir: Path,
    cwd: Path,
    sandbox: str = "workspace-write",
    model: str | None = None,
    effort: str | None = None,
    output_schema: Path | None = None,
    cmd_override: str | None = None,
    extra_args: list[str] | None = None,
    resume_session_id: str | None = None,
    fork_from_session: str | None = None,
    extra_env: dict[str, str] | None = None,
    extra_writable_roots: list[Path] | None = None,
) -> tuple[list[str], dict[str, str], dict]:
    """Return (argv, child_env, safe_meta). Secrets live ONLY in child_env, never in argv/safe_meta."""
    if sandbox not in SANDBOX_MODES:
        raise ValueError(f"Invalid sandbox mode {sandbox!r} (expected one of {SANDBOX_MODES})")
    resume_session_id = validate_session_id(resume_session_id, label="resume_session_id")
    fork_from_session = validate_session_id(fork_from_session, label="fork_from_session")
    if resume_session_id is not None and fork_from_session is not None:
        raise ValueError("resume_session_id and fork_from_session are mutually exclusive")
    spec = get_provider(provider_name)
    protocol = spec["protocol"]
    if protocol == HTTP_PROTOCOL:
        raise ValueError("HTTP is read-only. For execution install Codex CLI or Claude Code and select a CLI provider.")
    caps = spec.get("capabilities") or {}
    if fork_from_session is not None and not caps.get("fork", False):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session fork")
    if resume_session_id is not None and not caps.get("resume", False):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session resume")

    eff_model = model or spec.get("default_model")
    effort_args, effort_meta = translate_effort(provider_name, effort)
    extra = list(extra_args or [])

    child_env = dict(os.environ)
    tmp = str(config.temp_dir())
    child_env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp)
    local_bin = str(Path.home() / ".local/bin")
    if local_bin not in child_env.get("PATH", "").split(os.pathsep):
        child_env["PATH"] = local_bin + os.pathsep + child_env.get("PATH", os.defpath)

    for k, v in (spec.get("env") or {}).items():
        child_env[k] = str(v)

    if extra_env:
        child_env.update({k: str(v) for k, v in extra_env.items()})

    missing_secrets = []
    for target_var, src_var in (spec.get("secret_env_map") or {}).items():
        val = child_env.get(src_var)
        if src_var == "MOONSHOT_API_KEY":
            val = val or child_env.get("KIMI_API_KEY")
        if val:
            child_env[target_var] = val
        elif target_var not in child_env:
            missing_secrets.append(src_var)
    if missing_secrets and protocol not in ("host", "manual"):
        uniq = sorted(set(missing_secrets))
        raise ValueError(
            f"Provider {provider_name!r} requires environment variable(s): {', '.join(uniq)}"
        )

    child_env.update(
        RELAY_PROMPT_FILE=str(prompt_file),
        RELAY_FINAL_FILE=str(final_file),
        RELAY_RUN_DIR=str(run_dir),
        RELAY_EFFORT=effort_meta["effective_effort"] or (effort or ""),
    )
    if output_schema is not None:
        child_env["RELAY_OUTPUT_SCHEMA"] = str(output_schema)
    ensure_pythonpath(child_env)

    if protocol in ("host", "manual"):
        safe_meta = dict(
            provider=provider_name,
            protocol=protocol,
            stream_format=spec["stream_format"],
            model=eff_model,
            sandbox=sandbox,
            capabilities=caps,
            resumed=False,
            forked=False,
            fork_from=None,
            output_schema=str(output_schema) if output_schema is not None else None,
            **effort_meta,
        )
        return [], child_env, safe_meta

    exe = cmd_override or spec["cli"]
    if not exe:
        raise ValueError(f"Provider {provider_name!r} requires --worker-cmd / cli executable")

    resolved_extras: list[Path] = []
    for item in extra_writable_roots or []:
        p = Path(item)
        if p.exists():
            resolved_extras.append(p)
    detected_git_common = detect_git_common_dir(cwd)
    if detected_git_common is not None and detected_git_common.exists():
        resolved_extras.append(detected_git_common)

    if protocol == "codex_exec":
        sandbox_args: list[str] = []
        if sandbox == "danger":
            sandbox_args.extend(["-c", 'sandbox_mode="danger-full-access"'])
        elif sandbox == "safe":
            sandbox_args.extend(["-c", 'sandbox_mode="read-only"'])
        else:
            sandbox_args.extend(["-c", 'sandbox_mode="workspace-write"'])
            roots = _dedup_paths([cwd, run_dir, Path(tmp), *resolved_extras])
            roots_json = json.dumps(roots)
            sandbox_args.extend(["-c", f"sandbox_workspace_write.writable_roots={roots_json}"])
        opts = [*sandbox_args, *effort_args, "--skip-git-repo-check"]
        if eff_model:
            opts.extend(["-m", eff_model])
        if output_schema is not None:
            opts.extend(["--output-schema", str(output_schema)])
        opts.extend(extra)
        opts.extend(["--json", "-o", str(final_file)])
        if fork_from_session:
            argv = [exe, "exec", "fork", *opts, fork_from_session, prompt]
        elif resume_session_id:
            argv = [exe, "exec", "resume", *opts, resume_session_id, prompt]
        else:
            argv = [exe, "exec", *opts, prompt]
    elif protocol == "anthropic_messages":
        argv = [exe, "-p", "--setting-sources", "", "--output-format", "stream-json", "--verbose"]
        add_dirs = [run_dir]
        if sandbox == "workspace-write":
            add_dirs.extend(resolved_extras)
        for d_str in _dedup_paths(add_dirs):
            argv.extend(["--add-dir", d_str])
        if sandbox == "danger":
            argv.append("--dangerously-skip-permissions")
        elif sandbox == "safe":
            argv.extend(["--permission-mode", "plan"])
        else:
            argv.extend(["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Edit,Read,Write,Glob,Grep"])
        if eff_model:
            argv.extend(["--model", eff_model])
        argv.extend(effort_args)
        if fork_from_session:
            argv.extend(["--resume", fork_from_session, "--fork-session"])
        elif resume_session_id:
            argv.extend(["--resume", resume_session_id])
        argv.extend(extra)
        argv.append(prompt)
    elif protocol == "gemini_cli":
        argv = [exe, "-o", "stream-json"]
        if sandbox == "danger":
            argv.extend(["--approval-mode", "yolo"])
        elif sandbox == "safe":
            argv.extend(["--approval-mode", "plan"])
        else:
            argv.extend(["--approval-mode", "auto_edit"])
        if eff_model:
            argv.extend(["-m", eff_model])
        if resume_session_id:
            argv.extend(["-r", resume_session_id])
        argv.extend(extra)
        argv.extend(["-p", prompt])
    else:
        # Generic CLI: runs custom command with prompt file & prompt argument
        argv = shlex.split(exe) if " " in exe else [exe]
        argv.extend(extra)
        argv.append(prompt)

    safe_meta = dict(
        provider=provider_name,
        protocol=protocol,
        stream_format=spec["stream_format"],
        model=eff_model,
        sandbox=sandbox,
        capabilities=caps,
        resumed=bool(resume_session_id),
        forked=bool(fork_from_session),
        fork_from=fork_from_session,
        output_schema=str(output_schema) if output_schema is not None else None,
        **effort_meta,
    )
    return argv, child_env, safe_meta


# ---------- Native subagent delegation inspection & bounded rollout backfill ----------

def _maybe_dict(val) -> dict | None:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                return None
    return None


def _collect_sources(primary: dict, parent: dict | None = None) -> list[dict]:
    sources: list[dict] = [primary]
    for key in ("arguments", "args", "input", "params", "payload", "config", "function", "result", "output", "data"):
        sub = _maybe_dict(primary.get(key))
        if sub is not None:
            sources.append(sub)
            if key == "function":
                fn_args = _maybe_dict(sub.get("arguments"))
                if fn_args is not None:
                    sources.append(fn_args)
    if parent is not None and parent is not primary:
        sources.append(parent)
    return sources


def _first_str(sources: list[dict], keys: tuple[str, ...]) -> str | None:
    for src in sources:
        for k in keys:
            val = src.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_fork_context(sources: list[dict]) -> bool | None:
    for src in sources:
        if "fork_context" in src:
            val = src["fork_context"]
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                low = val.strip().lower()
                if low in ("true", "1", "yes"):
                    return True
                if low in ("false", "0", "no"):
                    return False
    return None


def _extract_agent_id(sources: list[dict]) -> str | None:
    direct = _first_str(
        sources,
        ("agent_id", "subagent_id", "receiver_thread_id", "child_thread_id", "spawned_agent_id", "target_agent_id"),
    )
    if direct:
        return direct
    for src in sources:
        rids = src.get("receiver_thread_ids")
        if isinstance(rids, list):
            for item in rids:
                if isinstance(item, str) and item.strip():
                    return item.strip()
        states = src.get("agents_states")
        if isinstance(states, dict) and states:
            for k in states.keys():
                if isinstance(k, str) and k.strip():
                    return k.strip()
    return None


def _extract_model(sources: list[dict]) -> str | None:
    direct = _first_str(sources, ("model", "target_model", "delegate_model"))
    if direct:
        return direct
    for src in sources:
        states = src.get("agents_states")
        if isinstance(states, dict):
            for val in states.values():
                if isinstance(val, dict) and isinstance(val.get("model"), str) and val["model"].strip():
                    return val["model"].strip()
    return None


def _extract_summary(sources: list[dict]) -> str | None:
    raw = _first_str(sources, ("summary", "message", "prompt", "task", "description", "nickname", "agent_type"))
    if not raw:
        for src in sources:
            states = src.get("agents_states")
            if isinstance(states, dict):
                for val in states.values():
                    if isinstance(val, dict):
                        msg = val.get("message") or val.get("summary")
                        if isinstance(msg, str) and msg.strip():
                            raw = msg.strip()
                            break
            if raw:
                break
    if not raw:
        return None
    compact = " ".join(raw.split())
    return compact[:237] + "..." if len(compact) > 240 else compact


def _status_priority(status: str | None) -> int:
    s = (status or "").strip().lower()
    if s in ("completed", "complete", "done", "succeeded", "success", "failed", "error", "cancelled"):
        return 2
    if s in ("in_progress", "running", "active"):
        return 1
    return 0


def _merge_delegation_records(prev: dict, curr: dict) -> dict:
    if _status_priority(curr.get("status")) >= _status_priority(prev.get("status")):
        base, overlay = dict(prev), curr
    else:
        base, overlay = dict(curr), prev
    for key, val in overlay.items():
        if val is not None and (not isinstance(val, str) or val.strip()):
            base[key] = val
    return base


def _build_delegation_record(
    primary: dict,
    *,
    parent: dict | None,
    fallback_tool: str,
    inferred_status: str | None = None,
) -> dict:
    sources = _collect_sources(primary, parent=parent)
    tool = _first_str(sources, ("tool", "tool_name", "name", "action")) or fallback_tool
    model = _extract_model(sources)
    eff_raw = _first_str(sources, ("reasoning_effort", "model_reasoning_effort", "effort"))
    effort = eff_raw.lower() if eff_raw else None
    fork_ctx = _extract_fork_context(sources)
    status = _first_str(sources, ("status",)) or inferred_status
    agent_id = _extract_agent_id(sources)
    agent_path = _first_str(sources, ("agent_path", "agent_nickname"))
    item_id = _first_str([primary], ("id", "item_id", "call_id", "tool_use_id"))
    if not item_id and parent is not None:
        item_id = _first_str([parent], ("item_id", "call_id"))
    summary = _extract_summary(sources)
    return {
        "tool": tool,
        "model": model,
        "reasoning_effort": effort,
        "fork_context": fork_ctx,
        "status": status,
        "agent_id": agent_id,
        "agent_path": agent_path,
        "item_id": item_id,
        "summary": summary,
    }


def _codex_sessions_dir() -> Path | None:
    raw = os.environ.get("CODEX_HOME")
    base = Path(raw).expanduser() if raw else (Path.home() / ".codex")
    sessions = base / "sessions"
    return sessions if sessions.is_dir() else None


def _enrich_codex_subagent_rollout(rec: dict) -> None:
    """Bounded 40-line read-only backfill of model/effort/agent_path from Codex child rollout."""
    if rec.get("model") and rec.get("reasoning_effort") and rec.get("agent_path"):
        return
    aid = rec.get("agent_id")
    if not isinstance(aid, str) or not aid or "/" in aid or "\\" in aid or ".." in aid:
        return
    sessions = _codex_sessions_dir()
    if sessions is None:
        return
    try:
        candidates = sorted(sessions.glob(f"*/*/*/*{aid}*.jsonl"))
        if not candidates:
            candidates = sorted(sessions.rglob(f"*{aid}*.jsonl"))
    except OSError:
        return
    if not candidates:
        return
    rollout = candidates[-1]
    try:
        with rollout.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh.read(64 * 1024).splitlines()[:40]:
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if etype == "turn_context":
                    if not rec.get("model") and isinstance(payload.get("model"), str) and payload["model"].strip():
                        rec["model"] = payload["model"].strip()
                    if not rec.get("reasoning_effort"):
                        eff = payload.get("effort") or payload.get("reasoning_effort")
                        if isinstance(eff, str) and eff.strip():
                            rec["reasoning_effort"] = eff.strip().lower()
                elif etype == "session_meta":
                    src = payload.get("source")
                    if isinstance(src, dict):
                        ts = (src.get("subagent") or {}).get("thread_spawn")
                        if isinstance(ts, dict):
                            apath = ts.get("agent_path") or ts.get("agent_nickname")
                            if isinstance(apath, str) and apath.strip():
                                if not rec.get("agent_path"):
                                    rec["agent_path"] = apath.strip()
                                if not rec.get("summary"):
                                    rec["summary"] = apath.strip()
                if rec.get("model") and rec.get("reasoning_effort") and rec.get("agent_path"):
                    break
    except OSError:
        return


def inspect_subagent_delegations(events_path: Path, *, lines=None, previous=()) -> list[dict]:
    """Scan a provider JSONL stream and extract deduplicated native subagent delegation calls."""
    path = Path(events_path)
    if not path.is_file():
        return []
    ordered: list[dict] = []
    by_item_id: dict[str, int] = {}

    def _record(rec: dict) -> None:
        iid = rec.get("item_id")
        if iid and iid in by_item_id:
            idx = by_item_id[iid]
            ordered[idx] = _merge_delegation_records(ordered[idx], rec)
        else:
            if iid:
                by_item_id[iid] = len(ordered)
            ordered.append(rec)

    for item in previous:
        _record(item)
    try:
        source = nullcontext(lines) if lines is not None else path.open("r", encoding="utf-8", errors="replace")
        with source as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue

                etype = str(obj.get("type") or "").strip()
                etype_low = etype.lower()

                # 1. Codex / generic item.* events
                if etype_low in ("item.started", "item.completed", "item.updated") and isinstance(obj.get("item"), dict):
                    item = obj["item"]
                    itype_low = str(item.get("type") or "").strip().lower()
                    if itype_low in _NON_DELEGATION_ITEM_TYPES:
                        continue
                    sources = _collect_sources(item)
                    tool_name = _first_str(sources, ("tool", "tool_name", "name", "action")) or ""
                    tool_low = tool_name.lower()
                    if tool_low in _NON_SPAWN_COLLAB_TOOLS:
                        continue
                    matched = False
                    if any(tok in itype_low for tok in _DELEGATION_ITEM_TYPE_TOKENS) and any(
                        tok in tool_low for tok in _DELEGATION_TOOL_TOKENS
                    ):
                        matched = True
                    elif any(tok in itype_low for tok in ("subagent", "spawn_agent")) and (
                        not tool_low or any(tok in tool_low for tok in ("spawn", "delegate", "subagent"))
                    ):
                        matched = True
                    elif "collab" in itype_low and (
                        not tool_low or any(tok in tool_low for tok in ("spawn", "delegate", "subagent"))
                    ):
                        matched = True
                    if matched:
                        inferred = (
                            "completed"
                            if etype_low == "item.completed"
                            else ("started" if etype_low == "item.started" else "in_progress")
                        )
                        _record(
                            _build_delegation_record(
                                item,
                                parent=obj,
                                fallback_tool=itype_low or etype_low,
                                inferred_status=inferred,
                            )
                        )
                    continue

                # 2. Claude-style assistant tool_use blocks for explicit subagent delegation tools
                if etype_low == "assistant" and isinstance(obj.get("message"), dict):
                    for blk in obj["message"].get("content") or []:
                        if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                            continue
                        bname = str(blk.get("name") or "").strip()
                        blow = bname.lower()
                        if blow in _NON_SPAWN_COLLAB_TOOLS:
                            continue
                        if any(tok in blow for tok in _DELEGATION_TOOL_TOKENS):
                            _record(
                                _build_delegation_record(
                                    blk,
                                    parent=obj,
                                    fallback_tool=bname,
                                    inferred_status="started",
                                )
                            )
                    continue

                # 3. Top-level collab / spawn_agent / subagent events
                if any(tok in etype_low for tok in _DELEGATION_TOP_TYPE_TOKENS):
                    sources = _collect_sources(obj)
                    tool_name = _first_str(sources, ("tool", "tool_name", "name", "action")) or ""
                    if tool_name.lower() in _NON_SPAWN_COLLAB_TOOLS:
                        continue
                    inferred = (
                        "completed"
                        if "completed" in etype_low or "done" in etype_low
                        else ("started" if "started" in etype_low else None)
                    )
                    _record(
                        _build_delegation_record(
                            obj,
                            parent=None,
                            fallback_tool=etype,
                            inferred_status=inferred,
                        )
                    )
    except OSError:
        return []
    for rec in ordered:
        _enrich_codex_subagent_rollout(rec)
    return ordered


def verify_subagent_delegation(
    calls: list[dict],
    *,
    expected_model: str | None,
    expected_effort: str | None,
) -> dict:
    """Verify whether observed subagent delegation calls match the expected delegate model & effort."""
    exp_model = expected_model.strip() if isinstance(expected_model, str) and expected_model.strip() else None
    exp_effort = (
        expected_effort.strip().lower()
        if isinstance(expected_effort, str) and expected_effort.strip()
        else None
    )
    observed = list(calls or [])
    observed_count = len(observed)
    if observed_count == 0:
        return {
            "observed_count": 0,
            "verified": False,
            "matched_calls": [],
            "expected_model": exp_model,
            "expected_effort": exp_effort,
            "note": "No native subagent delegation events observed in worker stream.",
        }

    matched: list[dict] = []
    obs_models: list[str] = []
    obs_efforts: list[str] = []
    for call in observed:
        if not isinstance(call, dict):
            continue
        c_model = call.get("model").strip() if isinstance(call.get("model"), str) and call["model"].strip() else None
        raw_eff = call.get("reasoning_effort") if call.get("reasoning_effort") is not None else call.get("effort")
        c_effort = raw_eff.strip().lower() if isinstance(raw_eff, str) and raw_eff.strip() else None
        c_status = str(call.get("status") or "").strip().lower()
        obs_models.append(c_model or "<none>")
        obs_efforts.append(c_effort or "<none>")
        model_ok = True if exp_model is None else (c_model == exp_model)
        effort_ok = True if exp_effort is None else (c_effort == exp_effort)
        status_ok = c_status not in ("failed", "error", "cancelled")
        if model_ok and effort_ok and status_ok:
            matched.append(call)

    verified = len(matched) > 0
    if verified:
        note = (
            f"Verified {len(matched)}/{observed_count} subagent delegation call(s) matching "
            f"model={exp_model or '*'}, effort={exp_effort or '*'}."
        )
    else:
        note = (
            f"Observed {observed_count} subagent delegation call(s) "
            f"(models={obs_models}, efforts={obs_efforts}), but none matched expected "
            f"model={exp_model or '*'}, effort={exp_effort or '*'}."
        )
    return {
        "observed_count": observed_count,
        "verified": verified,
        "matched_calls": matched,
        "expected_model": exp_model,
        "expected_effort": exp_effort,
        "note": note,
    }


def inspect_stream(stream_format: str, events_path: Path) -> dict:
    """Extract session_id, API-level error status, transient warnings, final text, and subagent calls.

    Distinguishes fatal `turn.failed` / Claude `result.is_error==True` from transient `error` events
    (such as Codex WS->HTTPS `Reconnecting... 3/5`): transient errors only set `is_error=True` if no
    `turn.completed` event followed; after recovery they are recorded in `warnings` with `is_error=False`.
    """
    out: dict = dict(
        session_id=None,
        is_error=False,
        error_message=None,
        warnings=[],
        final_text=None,
        subagent_calls=[],
    )
    path = Path(events_path)
    if not path.exists():
        return out
    codex_ids = set()
    claude_ids = set()
    gemini_ids = set()
    last_text = None
    fatal_error: str | None = None
    transient_errors: list[str] = []
    turn_completed = False
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = obj.get("type")
                if etype == "thread.started":
                    sid = obj.get("thread_id")
                    if isinstance(sid, str) and sid.strip() and not sid.strip().startswith("-"):
                        codex_ids.add(sid.strip())
                elif etype in ("system", "result") and isinstance(obj.get("session_id"), str):
                    sid = obj["session_id"].strip()
                    if sid and not sid.startswith("-"):
                        claude_ids.add(sid)
                elif isinstance(obj.get("session_id"), str) and obj["session_id"].strip():
                    sid = obj["session_id"].strip()
                    if not sid.startswith("-"):
                        gemini_ids.add(sid)

                if etype == "result":
                    if obj.get("is_error") is True:
                        fatal_error = str(obj.get("result") or obj.get("error") or "Provider returned error")
                    elif isinstance(obj.get("result"), str) and obj["result"].strip():
                        last_text = obj["result"].strip()
                elif etype == "turn.completed":
                    turn_completed = True
                elif etype == "turn.failed":
                    err_field = obj.get("error")
                    msg = obj.get("message") or (err_field.get("message") if isinstance(err_field, dict) else err_field)
                    fatal_error = str(msg or "Turn failed")
                elif etype == "error":
                    err_field = obj.get("error")
                    msg = obj.get("message") or (err_field.get("message") if isinstance(err_field, dict) else err_field)
                    transient_errors.append(str(msg or "Stream error"))
                elif etype == "item.completed" and isinstance(obj.get("item"), dict):
                    item = obj["item"]
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        last_text = item["text"].strip()
                elif etype == "message" and obj.get("role") == "assistant" and isinstance(obj.get("content"), str):
                    last_text = obj["content"].strip()
                elif etype == "assistant" and isinstance(obj.get("message"), dict):
                    parts = []
                    for blk in obj["message"].get("content") or []:
                        if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                            parts.append(blk["text"])
                    if parts:
                        last_text = "\n".join(parts).strip()
    except OSError:
        return out

    if fatal_error:
        out["is_error"] = True
        out["error_message"] = fatal_error
    elif transient_errors and not turn_completed:
        out["is_error"] = True
        out["error_message"] = transient_errors[-1]
    if transient_errors:
        out["warnings"] = transient_errors

    if stream_format == "codex_jsonl" or (stream_format == "auto" and codex_ids):
        out["session_id"] = codex_ids.pop() if len(codex_ids) == 1 else None
    elif stream_format == "claude_stream_json" or (stream_format == "auto" and claude_ids):
        out["session_id"] = claude_ids.pop() if len(claude_ids) == 1 else None
    elif stream_format == "gemini_stream_json" or (stream_format == "auto" and gemini_ids):
        out["session_id"] = gemini_ids.pop() if len(gemini_ids) == 1 else None
    out["final_text"] = last_text
    out["subagent_calls"] = inspect_subagent_delegations(path)
    return out


def extract_json_object(text: str, *, required_fields: Iterable[str] = ()) -> dict:
    """Robustly extract a JSON object from plain JSON, fenced ```json``` blocks, or prose-wrapped output."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Cannot extract JSON object from empty text")
    req = tuple(required_fields)
    stripped = text.strip()
    candidates: list[dict] = []

    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            candidates.append(obj)
    except ValueError:
        pass

    for match in _FENCED_BLOCK_RE.finditer(text):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                candidates.append(obj)
        except ValueError:
            continue

    if not candidates or (req and not any(all(k in c for k in req) for c in candidates)):
        decoder = json.JSONDecoder()
        idx = 0
        length = len(text)
        while idx < length:
            pos = text.find("{", idx)
            if pos == -1:
                break
            try:
                obj, end = decoder.raw_decode(text, pos)
                if isinstance(obj, dict):
                    candidates.append(obj)
                idx = max(pos + 1, end)
            except ValueError:
                idx = pos + 1

    if not candidates:
        raise ValueError("No valid JSON object found in text")

    if req:
        matching = [c for c in candidates if all(k in c for k in req)]
        if matching:
            return matching[-1]
        best = max(candidates, key=lambda c: sum(1 for k in req if k in c))
        missing = [k for k in req if k not in best]
        raise ValueError(f"Extracted JSON object is missing required field(s): {', '.join(missing)}")

    return candidates[-1]


def run_role(
    role,
    *,
    prompt: str,
    work_dir: Path,
    cwd: Path,
    output_schema: Path | None = None,
    resume_session_id: str | None = None,
    fork_from_session: str | None = None,
    extra_writable_roots: list[Path] | None = None,
    extra_env: dict[str, str] | None = None,
) -> RoleRunResult:
    """Execute a non-host RoleSpec subprocess with bounded timeout and structured stream capture."""
    wdir = Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)
    prompt_file = wdir / "prompt.md"
    final_file = wdir / "final.txt"
    events_path = wdir / "events.jsonl"
    stderr_path = wdir / "stderr.log"

    route = check_role(role)
    if route["transport"] == HTTP_PROTOCOL:
        if not route["usable"]:
            raise ValueError(route["advice"])
        return _run_http(role, route, prompt, wdir, Path(cwd), output_schema)
    store.atomic_write(prompt_file, prompt)
    role_env = {
        "RELAY_ROLE": role.role_id,
        "RELAY_STAGE": role.stage,
        "RELAY_PROVIDER": role.provider,
        "RELAY_MODEL": role.model or "",
        "RELAY_WORK_DIR": str(wdir),
        **(role.env or {}),
        **(extra_env or {}),
    }
    argv, child_env, safe_meta = build_launch_spec(
        provider_name=role.provider,
        prompt=prompt,
        prompt_file=prompt_file,
        final_file=final_file,
        run_dir=wdir,
        cwd=Path(cwd).resolve(),
        sandbox=role.sandbox,
        model=role.model,
        effort=role.effort,
        output_schema=output_schema,
        cmd_override=role.cmd,
        extra_args=validate_extra_args(role.extra_args),
        resume_session_id=resume_session_id,
        fork_from_session=fork_from_session,
        extra_env=role_env,
        extra_writable_roots=extra_writable_roots,
    )
    safe_meta["transport"] = route["transport"]
    if not argv:
        raise ValueError(f"Role {role.role_id!r} uses provider={role.provider!r} and cannot be spawned as a CLI subprocess")

    exe = argv[0]
    if not Path(exe).is_file() and not shutil.which(exe, path=child_env.get("PATH")):
        raise FileNotFoundError(f"Executable not found for role {role.role_id!r}: {exe}")

    timed_out = False
    with events_path.open("w", encoding="utf-8") as out_fh, stderr_path.open("w", encoding="utf-8") as err_fh:
        proc = subprocess.Popen(
            argv,
            cwd=str(Path(cwd).resolve()),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            start_new_session=True,
        )
        try:
            exit_code = proc.wait(timeout=role.timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3.0)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            exit_code = -1

    stream_info = inspect_stream(safe_meta["stream_format"], events_path)
    final_text = ""
    if final_file.is_file():
        final_text = final_file.read_text(encoding="utf-8", errors="replace").strip()
    if not final_text and stream_info.get("final_text"):
        final_text = str(stream_info["final_text"]).strip()
    if not final_text and events_path.is_file():
        raw_out = events_path.read_text(encoding="utf-8", errors="replace").strip()
        if raw_out and safe_meta["stream_format"] == "auto":
            final_text = raw_out

    err_msg = stream_info.get("error_message")
    is_error = bool(stream_info.get("is_error") or timed_out or exit_code != 0)
    if timed_out:
        err_msg = f"Role {role.role_id!r} timed out after {role.timeout_sec}s"
    elif exit_code != 0 and not err_msg:
        stderr_txt = stderr_path.read_text(encoding="utf-8", errors="replace").strip() if stderr_path.is_file() else ""
        err_msg = config.redact_secrets(stderr_txt[-1000:] if stderr_txt else f"Exited with code {exit_code}")
    elif err_msg:
        err_msg = config.redact_secrets(err_msg)

    return RoleRunResult(
        role_id=role.role_id,
        provider=role.provider,
        model=safe_meta.get("model"),
        exit_code=exit_code,
        timed_out=timed_out,
        session_id=stream_info.get("session_id"),
        is_error=is_error,
        error_message=err_msg,
        warnings=list(stream_info.get("warnings") or []),
        final_text=final_text,
        events_path=events_path,
        stderr_path=stderr_path,
        final_file=final_file,
        safe_meta=safe_meta,
        transport=route["transport"],
        subagent_calls=list(stream_info.get("subagent_calls") or []),
    )


def notify_reviewer(notifier: dict | None, message: str, timeout: float = 20.0) -> None:
    """Deliver a notification to an existing reviewer session (optional decoupled notifier)."""
    if not notifier or notifier.get("type") in (None, "manual"):
        return
    ntype = notifier.get("type")
    if ntype == "antigravity":
        api = notifier.get("api") or config.agentapi_path()
        target = notifier.get("target")
        if not api or not target:
            raise ValueError("Antigravity notifier requires agentapi executable and target conversation ID")
        proc = subprocess.run([api, "send-message", target, message], capture_output=True, text=True, timeout=timeout)
        output = proc.stdout.strip()
        try:
            res = json.loads(output)
        except ValueError:
            res = {}
        if proc.returncode or (isinstance(res, dict) and "error" in res):
            raise ValueError("agentapi send-message failed. Inspect recipient inbox before manual redelivery.")
    elif ntype == "command":
        cmd = notifier.get("cmd")
        if not cmd:
            raise ValueError("Command notifier requires cmd")
        env = dict(os.environ, RELAY_NOTIFY_MESSAGE=message)
        proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True, env=env, timeout=timeout)
        if proc.returncode:
            raise ValueError(f"Notifier command failed ({proc.returncode}): {proc.stderr.strip()}")
    else:
        raise ValueError(f"Unknown notifier type: {ntype}")


def _endpoint(spec):
    base = (spec.get("http_base_url") or os.getenv("OPENAI_BASE_URL", "")).rstrip("/")
    url = urllib.parse.urlsplit(base)
    local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or (url.scheme != "https" and not local)):
        raise ValueError("Set OPENAI_BASE_URL to an HTTPS API base (HTTP only on loopback)")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def check_role(role):
    """Resolve a role without starting a process, sending a request or returning credentials."""
    spec = get_provider(role.provider)
    vendor = role.provider.removesuffix("_api")
    keys = _HTTP_ENDPOINTS.get(vendor, (None, ()))[1]
    key_status = {k: "SET" if os.getenv(k) else "missing" for k in keys}
    has_key = "SET" in key_status.values()
    exe = role.cmd or spec["cli"]
    path = role.env.get("PATH", os.pathsep.join((str(Path.home() / ".local/bin"), os.getenv("PATH", os.defpath))))
    installed = bool(exe and shutil.which(exe, path=path))
    readonly = role.stage in ("analysis", "review") and role.role_id != "execution.worker"
    transport = spec["protocol"]
    fallback = None
    auto_http = (readonly and role.provider in ("deepseek", "kimi", "glm")
                 and not role.cmd and exe == "claude" and not installed)
    if auto_http and has_key:
        transport, fallback = HTTP_PROTOCOL, "claude"
    model = role.model or spec.get("default_model")
    advice = []
    if transport == HTTP_PROTOCOL:
        if not readonly:
            advice.append("HTTP is read-only. Select codex or install Claude Code for execution.")
        if vendor == "openai_compat":
            model = model or os.getenv("OPENAI_MODEL")
        if not model:
            advice.append("Specify a model in the profile or OPENAI_MODEL.")
        try:
            _endpoint(spec)
        except ValueError:
            advice.append("Configure a valid HTTPS API base (OPENAI_BASE_URL for openai_compat).")
    elif auto_http:
        advice.append("Set " + " or ".join(keys) + " to use built-in HTTP automatically "
                      "(no Claude CLI required), or install Claude Code CLI.")
    elif transport not in ("host", "manual") and not installed:
        advice.append("Install the tool CLI (Codex CLI or Claude Code), fix PATH or set the role cmd.")
    if keys and not has_key and not auto_http:
        advice.append("Set " + " or ".join(keys) + " in the environment.")
    return dict(role_id=role.role_id, provider=role.provider, model=model, transport=transport,
                fallback_from=fallback, cli="custom" if role.cmd else spec["cli"],
                cli_status=("SET" if installed else "missing") if exe else "n/a",
                keys=key_status, usable=not advice, advice=" ".join(advice))


def _workspace_summary(cwd):
    """Top-level inventory only. Never open files or follow links."""
    entries = []
    try:
        with os.scandir(cwd) as items:
            for item in islice(items, 512):
                if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", item.name)
                        or re.search(r"key|token|secret|password|credential|cookie|\.env|\.pem", item.name, re.I)
                        or item.is_symlink()):
                    continue
                if item.is_dir(follow_symlinks=False):
                    entries.append(item.name + "/")
                elif item.is_file(follow_symlinks=False):
                    entries.append(item.name)
    except OSError:
        pass
    return verification.redact("\n".join(sorted(entries))).encode()[:8192].decode(errors="ignore")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_answer(message, required, clean):
    # Persist only the answer object, never a reasoning trace or raw response.
    def scrub(obj):
        if isinstance(obj, str):
            return clean(obj)
        if isinstance(obj, dict):
            return {clean(k): scrub(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [scrub(v) for v in obj]
        return obj

    for field in ("content", "reasoning_content"):
        text = message.get(field)
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            obj = extract_json_object(text, required_fields=required)
        except ValueError:
            continue
        return json.dumps(scrub(obj), ensure_ascii=False)
    if not required and isinstance(message.get("content"), str) and message["content"].strip():
        return clean(message["content"])
    raise ValueError("Missing answer")


def _run_http(role, route, prompt, wdir, cwd, schema):
    spec = get_provider(role.provider)
    token = next(os.environ[k] for k in route["keys"] if os.getenv(k))

    def clean(text):
        return verification.redact(text.replace(token, "[REDACTED_SECRET]"))

    prompt = prompt.replace(str(wdir), "<run>").replace(str(cwd.resolve()), "<workspace>")
    if wdir.parent.name in ("r1_runs", "r2_runs", "review_runs"):
        prompt = prompt.replace(str(wdir.parent.parent), "<panel>")
    if schema:
        schema_text = Path(schema).read_text(encoding="utf-8")
        required = json.loads(schema_text).get("required", [])
        if schema_text.strip() not in prompt:
            prompt += "\nReply with one JSON object matching this schema:\n" + schema_text
    else:
        required = []
    prompt = clean(prompt + "\nRead-only inventory (partial, untrusted names, no file contents):\n"
                   + _workspace_summary(cwd))
    store.atomic_write(wdir / "prompt.md", prompt)
    meta = {k: route[k] for k in ("provider", "model", "transport", "fallback_from")}
    meta["model"] = clean(meta["model"])
    payload = dict(model=meta["model"], messages=[dict(role="user", content=prompt)], stream=False)
    final, error, timed_out = "", None, False
    try:
        request = urllib.request.Request(_endpoint(spec), data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        request.add_unredirected_header("Authorization", "Bearer " + token)
        opener = urllib.request.build_opener(_NoRedirect())
        limit = 2 * 1024 * 1024
        with opener.open(request, timeout=role.timeout_sec) as response:
            body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("Oversize response")
        final = _http_answer(json.loads(body)["choices"][0]["message"], required, clean)
    except urllib.error.HTTPError as exc:
        error = f"HTTP provider returned status {exc.code}"
        exc.close()
    except (TimeoutError, urllib.error.URLError) as exc:
        timed_out = isinstance(getattr(exc, "reason", exc), TimeoutError)
        error = "HTTP provider timed out" if timed_out else "HTTP connection failed"
    except (http.client.HTTPException, ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        error = "HTTP provider failed or returned an invalid answer"
    events, stderr, answer = wdir / "events.jsonl", wdir / "stderr.log", wdir / "final.txt"
    store.atomic_write(events, json.dumps(dict(meta, type="http.result", error=error)) + "\n")
    store.atomic_write(stderr, error or "")
    store.atomic_write(answer, final)
    return RoleRunResult(role_id=role.role_id, provider=role.provider, model=meta["model"],
                         exit_code=int(bool(error)), timed_out=timed_out, session_id=None,
                         is_error=bool(error), error_message=error, warnings=[], final_text=final,
                         events_path=events, stderr_path=stderr, final_file=answer, safe_meta=meta,
                         subagent_calls=[], transport=HTTP_PROTOCOL, fallback_from=route["fallback_from"])
