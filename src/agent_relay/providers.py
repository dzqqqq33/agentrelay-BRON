"""Provider adapters & declarative profiles (Codex, Claude Code, DeepSeek, GLM, Kimi, Gemini, Generic)."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from . import config

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None

SANDBOX_MODES = ("safe", "workspace-write", "danger")

BUILTIN_PROVIDERS: dict[str, dict] = {
    "codex": {
        "cli": "codex",
        "protocol": "codex_exec",
        "stream_format": "codex_jsonl",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {"resume": True, "fork": True, "stream_json": True, "tool_use": True},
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
        "capabilities": {"resume": True, "fork": True, "stream_json": True, "tool_use": True},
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
        "capabilities": {"resume": True, "fork": True, "stream_json": True, "tool_use": True},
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
        "capabilities": {"resume": True, "fork": True, "stream_json": True, "tool_use": True},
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
        "capabilities": {"resume": True, "fork": True, "stream_json": True, "tool_use": True},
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
        "capabilities": {"resume": True, "fork": False, "stream_json": True, "tool_use": True},
        "verification_status": "example_unverified",
        "notes": "Google Gemini CLI (`gemini -p ... -o stream-json`).",
    },
    "generic": {
        "cli": "",
        "protocol": "generic_cli",
        "stream_format": "auto",
        "default_model": None,
        "env": {},
        "secret_env_map": {},
        "capabilities": {"resume": False, "fork": False, "stream_json": False, "tool_use": True},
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
        "capabilities": {"resume": False, "fork": False, "stream_json": False, "tool_use": False},
        "verification_status": "verified",
        "notes": "Human or external session posting directly via CLI.",
    },
}


def load_providers() -> dict[str, dict]:
    merged = {k: json.loads(json.dumps(v)) for k, v in BUILTIN_PROVIDERS.items()}
    path = config.providers_config_path()
    if tomllib is not None and path.is_file():
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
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
    caps = spec.get("capabilities") or {}
    if fork_from_session is not None and not caps.get("fork", False):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session fork")
    if resume_session_id is not None and not caps.get("resume", False):
        raise ValueError(f"Provider {provider_name!r} (protocol={protocol}) does not support native session resume")
    exe = cmd_override or spec["cli"]
    if not exe:
        raise ValueError(f"Provider {provider_name!r} requires --worker-cmd / cli executable")
    eff_model = model or spec.get("default_model")
    extra = list(extra_args or [])

    child_env = dict(os.environ)
    tmp = str(config.temp_dir())
    child_env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp)
    local_bin = str(Path.home() / ".local/bin")
    if local_bin not in child_env.get("PATH", "").split(os.pathsep):
        child_env["PATH"] = local_bin + os.pathsep + child_env.get("PATH", os.defpath)

    for k, v in (spec.get("env") or {}).items():
        child_env[k] = str(v)

    missing_secrets = []
    for target_var, src_var in (spec.get("secret_env_map") or {}).items():
        val = os.environ.get(src_var)
        if val:
            child_env[target_var] = val
        elif target_var not in os.environ:
            missing_secrets.append(src_var)
    if missing_secrets:
        uniq = sorted(set(missing_secrets))
        raise ValueError(
            f"Provider {provider_name!r} requires environment variable(s): {', '.join(uniq)}"
        )

    if extra_env:
        child_env.update({k: str(v) for k, v in extra_env.items()})
    child_env.update(
        RELAY_PROMPT_FILE=str(prompt_file),
        RELAY_FINAL_FILE=str(final_file),
        RELAY_RUN_DIR=str(run_dir),
    )
    ensure_pythonpath(child_env)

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
        opts = [*sandbox_args, "--skip-git-repo-check"]
        if eff_model:
            opts.extend(["-m", eff_model])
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
    )
    return argv, child_env, safe_meta


def inspect_stream(stream_format: str, events_path: Path) -> dict:
    """Extract session_id, API-level error status, and final assistant text from JSONL stream."""
    out = dict(session_id=None, is_error=False, error_message=None, final_text=None)
    if not events_path.exists():
        return out
    codex_ids = set()
    claude_ids = set()
    gemini_ids = set()
    last_text = None
    try:
        with events_path.open("r", encoding="utf-8", errors="replace") as f:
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
                    if isinstance(sid, str) and sid.strip() and not sid.startswith("-"):
                        codex_ids.add(sid.strip())
                elif etype in ("system", "result") and isinstance(obj.get("session_id"), str):
                    sid = obj["session_id"].strip()
                    if sid and not sid.startswith("-"):
                        claude_ids.add(sid)
                elif isinstance(obj.get("session_id"), str) and obj["session_id"].strip():
                    gemini_ids.add(obj["session_id"].strip())

                if etype == "result":
                    if obj.get("is_error") is True:
                        out["is_error"] = True
                        out["error_message"] = str(obj.get("result") or obj.get("error") or "Provider returned error")
                    elif isinstance(obj.get("result"), str) and obj["result"].strip():
                        last_text = obj["result"].strip()
                elif etype in ("turn.failed", "error"):
                    out["is_error"] = True
                    msg = obj.get("message") or (obj.get("error") or {}).get("message") or "Turn failed"
                    out["error_message"] = str(msg)
                elif etype == "item.completed" and isinstance(obj.get("item"), dict):
                    item = obj["item"]
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        last_text = item["text"].strip()
    except OSError:
        return out

    if stream_format == "codex_jsonl" or (stream_format == "auto" and codex_ids):
        out["session_id"] = codex_ids.pop() if len(codex_ids) == 1 else None
    elif stream_format == "claude_stream_json" or (stream_format == "auto" and claude_ids):
        out["session_id"] = claude_ids.pop() if len(claude_ids) == 1 else None
    elif stream_format == "gemini_stream_json" or (stream_format == "auto" and gemini_ids):
        out["session_id"] = gemini_ids.pop() if len(gemini_ids) == 1 else None
    out["final_text"] = last_text
    return out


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
