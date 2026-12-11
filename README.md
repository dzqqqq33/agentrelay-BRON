# `agent-relay`

> Lightweight, file-backed, Git-worktree relay protocol for cooperating local CLI coding agents — with depth-1 cross-vendor subagent helpers, permission-gated verification, non-interrupting soft-steering, and a zero-token web UI.

**Python core has zero third-party runtime dependencies** (pure stdlib, Python 3.10+). **Observability consumes zero LLM tokens.**

---

## Why `agent-relay`?

Most multi-agent frameworks force you into a database, cloud platform, or single-vendor desktop shell. `agent-relay` takes the Unix route for developers who already use local CLI coding agents (**Codex CLI**, **Claude Code**, **DeepSeek**, **GLM**, **Kimi**, **Gemini CLI**, or custom CLIs):

1. **Single-source-of-truth file board (`state.json` + `board.md`)**: `flock` + atomic write + optimistic `--at <rev>` locking. Any agent can crash or exit and humans can inspect or take over cleanly from the terminal.
2. **SHA-locked Git worktree isolation & crash-safe landing**: Every `READY_FOR_REVIEW` captures an immutable checkpoint SHA; `ACCEPT` and `relay land` strictly lock onto that exact reviewed SHA (immune to stray manual checkpoints or post-commit sync crashes).
3. **Depth-1 cross-vendor subagent helpers (`relay helper`)**: A lead worker can spawn parallel read-only (`inherit`) or write-isolated (`worktree`) helpers using **any provider/model** (e.g., Codex delegating tests to DeepSeek/GLM/Kimi for speedup and code-style diversity), wait without burning LLM turns, preview diffs, and cleanly land helper patches into its own worktree before delivering once to the reviewer.
4. **Permission-gated verification (`--verify-policy off | ask | auto`)**: Runs deterministic tests (`pytest`, `ruff`, `tsc`) **outside the board lock** in a detached temp worktree on the locked delivery SHA with all model API keys stripped. Stale SHA results can never satisfy `ACCEPT` for a newer delivery.
5. **Non-interrupting soft-steering (`relay steer`)**: Queue mid-run guidance (`queued -> injected -> addressed`) without killing the active agent; reviewers cannot silently `ACCEPT` past unaddressed user steering.
6. **Zero-token standalone Web UI (`relay serve`)**: Pure-stdlib loopback server sharing a vendor-agnostic HTML/CSS/JS dashboard (plus an optional Antigravity Sidecar integration under `integrations/antigravity/`).

---

## 30-Second Quickstart (Zero API Keys Required)

```bash
pip install -e .
relay demo
```

`relay demo` spins up a temporary local Git repo and exercises the full loop offline in ~2 seconds: parallel `inherit` + `worktree` helpers, soft-steering, `READY_FOR_REVIEW` → `REVISE` → v2 delivery, `--verify-policy ask` approval + out-of-lock execution, SHA-locked `ACCEPT`, and `relay land --clean`.

---

## Everyday Usage

```bash
# 1. Start a Git-worktree relay with DeepSeek worker, manual/heterogeneous reviewer,
#    ask-gated verification, and worktree helpers enabled
export DEEPSEEK_API_KEY="sk-..."
RUN=$(relay init \
  --worker deepseek --reviewer manual \
  --worktree --repo /path/to/your/repo \
  --verify-policy ask --verify-cmd "pytest -q" \
  --helper-policy worktree \
  <<< "Implement feature X and cover edge cases with unit tests.")

# 2. Launch the orchestrator loop
relay daemon "$RUN" &

# 3. Open the zero-token interactive web dashboard (default writable for a single run)
relay serve "$RUN"
# Or read-only overview of all active runs & cross-worktree overlaps:
relay serve

# 4. Queue non-interrupting guidance mid-run (or use the web dashboard)
relay steer "$RUN" "Preserve backward compatibility for existing CLI flags."

# 5. Approve verification gate & land ONLY the accepted SHA
relay verify approve "$RUN" v-1 --sha <checkpoint_sha>
relay land "$RUN" --commit-msg "feat: implement feature X" --clean
```

---

## Provider & Chinese Model Support Matrix

Run `relay providers` to inspect active profiles (customizable via `~/.agent-relay/providers.toml`; see [configs/providers.example.toml](configs/providers.example.toml)). Secrets are injected **only** into the target child process environment and never persisted to `state.json`, `argv`, or logs.

| Provider | CLI / Protocol | Key Env Var | Status (2026-12-11) |
| --- | --- | --- | --- |
| `codex` | `codex exec --json` | Codex CLI auth | Verified |
| `claude` | `claude -p --setting-sources "" --output-format stream-json` | `ANTHROPIC_API_KEY` | Verified |
| `deepseek` | Claude Code → `https://api.deepseek.com/anthropic` (`deepseek-chat`) | `DEEPSEEK_API_KEY` | Verified (live edit + tool call + revise + redeliver) |
| `glm` | Claude Code → `https://open.bigmodel.cn/api/anthropic` (`glm-4.7`) | `ZHIPU_API_KEY` | Example config (unverified on CI) |
| `kimi` | Claude Code → `https://api.moonshot.cn/anthropic` (`kimi-k2-thinking`) | `MOONSHOT_API_KEY` | Example config (unverified on CI) |
| `gemini` | `gemini -p ... -o stream-json` | Gemini CLI auth | Example config (unverified on CI) |
| `generic` | Any custom CLI (`--worker-cmd`, stateless context handoff) | Custom | Verified |

---

## Platform Capabilities & Security Boundary

| Capability | Linux (with user `systemd`) | Linux (no systemd) / macOS |
| --- | --- | --- |
| Board state, worktree checkpoints, helpers, verify, `relay serve` | Full | Full (macOS skips `/proc/self/mountinfo` gracefully) |
| Hard-cancel (`relay cancel`) | Whole process tree via `systemd-run --user --scope` | Best-effort `start_new_session` + `killpg` (honestly reported; detached grandchildren may survive) |
| Liveness detection | 3-state (`alive` / `exited` / `unknown`) | 3-state via `ps` / `os.kill(pid, 0)` |

- **Default sandbox**: `workspace-write` (never `danger-full-access` unless you explicitly pass `--sandbox danger`).
- **`--verify-policy auto` caution**: Only use `auto` on trusted local repositories; for untrusted code, use `ask` (inspect diff first) or `off`.
- **`relay serve` security**: Loopback `127.0.0.1` only, strict `Host` & same-origin `Origin` checks, one-time bootstrap URL exchanged for an in-memory `X-Relay-Token`, `409 Conflict` on stale gate/SHA edits, and `request_id` idempotency.

See [PROTOCOL.md](PROTOCOL.md) for the authoritative protocol specification.
