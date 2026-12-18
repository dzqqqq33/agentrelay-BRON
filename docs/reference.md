# agent-relay reference

[Home](../README.md) · [CLI](#everyday-usage) · [Helpers](#helpers-and-verification) · [MCP tools](#tool-arguments) · [Inbox](#action-required-inbox) · [Partners](#partner-binding--session-seeding-quickstart) · [Profiles](#modular-roles-capability-weighting--panel-pipeline) · [Troubleshooting](#troubleshooting)

Run examples from the checkout root. Use `relay --help` to list commands and
`relay <command> [subcommand] --help` for flags, defaults and accepted values.

> Lightweight, file-backed, Git-worktree relay protocol for cooperating local CLI coding agents — with 1:1 long-lived partner session binding, native session forking, depth-1 cross-vendor subagent helpers, permission-gated verification, non-interrupting soft-steering, and a zero-token web UI.

**Python core has zero third-party runtime dependencies** (pure stdlib, Python 3.10+). **Observability consumes zero LLM tokens.**

---

## Why `agent-relay`?

Most multi-agent frameworks force you into a database, cloud platform, or single-vendor desktop shell. `agent-relay` takes the Unix route for developers who already use local CLI coding agents (**Codex CLI**, **Claude Code**, **DeepSeek**, **GLM**, **Kimi**, **Gemini CLI**, or custom CLIs):

1. **Single-source-of-truth file board (`state.json` + `board.md`)**: `flock` + atomic write + optimistic `--at <rev>` locking. Any agent can crash or exit and humans can inspect or take over cleanly from the terminal.
2. **1:1 long-lived partner binding & native session forking (`relay partner`, `--partner`, `--worker-session`, `--fork-session`)**: Bind each host conversation/workspace to one persistent partner session with busy/idle protection across active workers AND open review gates, automatic fork isolation for side-tracks and double-blind debates, backflow summaries into the next idle resume, and lazy cross-session handoffs.
3. **SHA-locked Git worktree isolation & crash-safe landing**: Every `READY_FOR_REVIEW` captures an immutable checkpoint SHA; `ACCEPT` and `relay land` strictly lock onto that exact reviewed SHA (immune to stray manual checkpoints or post-commit sync crashes).
4. **Depth-1 cross-vendor subagent helpers (`relay helper`)**: A lead worker can spawn parallel read-only (`inherit`) or write-isolated (`worktree`) helpers using **any provider/model** (e.g., Codex delegating tests to DeepSeek/GLM/Kimi for speedup and code-style diversity), wait without burning LLM turns, preview diffs, and cleanly land helper patches into its own worktree before delivering once to the reviewer.
5. **Permission-gated verification (`--verify-policy off | ask | auto`)**: Runs deterministic tests (`pytest`, `ruff`, `tsc`) **outside the board lock** in a detached temp worktree on the locked delivery SHA with all model API keys stripped. Stale SHA results can never satisfy `ACCEPT` for a newer delivery.
6. **Non-interrupting soft-steering (`relay steer`)**: Queue guidance while the worker runs. Acceptance requires evidence for the current delivery or an explicit reviewer/user decision on every delivered note.
7. **Zero-token standalone Web UI (`relay serve`)**: Pure-stdlib loopback server sharing a vendor-agnostic HTML/CSS/JS dashboard (plus an optional Antigravity side-pane plugin under `integrations/antigravity/`).
8. **Modular roles, benchmark capability weighting & decoupled pipeline (`relay roles / weights / panel / pipeline`)**: Declarative `roles.toml` with CLI `--override` hot-swaps, 6-category benchmark Softmax weighting (`overall` default, `coding`, `reasoning`, `long_context`, `writing`, `multimodal`) with dynamic Lead election, N≥2 blind analysis with tiered evidence-weighted arbitration, SHA-256 locked specs, and dual execution modes (`separate_session` with automated read-only CLI reviewer or `in_session_subagent` with rollout-backed delegation audit).

---

## When to Use `agent-relay`

| Scenario | Recommended Mode | Why |
| --- | --- | --- |
| Collaborative analysis, joint debugging, build-and-review loops, or gated verification | **`agent-relay` (default)** | Ordered `--at <rev>` gates, SHA-locked worktrees, `steer` soft-steering, zero-token live observability, and automatic `--partner` session reuse. |
| Multi-agent (N≥2) blind design + benchmark weighting + decoupled execution & CLI review | **Modular Panel → Pipeline (`relay roles / weights / panel / pipeline`)** | Dynamic benchmark Softmax weights & Lead switching across 6 capability categories, tiered evidence-weighted arbitration, SHA-256 locked specs, and `separate_session` or audited `in_session_subagent` execution. |
| Structured cross-model debate (logic, design, or methodology disagreement) | **R1 Double-Blind → `agent-relay`** ([`cross-model-debate`](../skills/cross-model-debate/SKILL.md)) | `relay partner resolve --mode debate` isolates Peer R1 in a fork so R1 stays blind; substantive conflicts then move onto an `agent-relay` board (`--worker-session <r1_peer_sid>`) and backflow conclusions to the main partner. |
| Simple, deterministic, one-way, one-shot task | **Direct provider CLI dispatch** | Minimal overhead; still coordinate with `relay partner resolve / record-launch / record-finish` so concurrent dispatches never corrupt the primary partner session. |
| Homogeneous same-platform parallel subtasks | **Host-native subagents** (or `relay helper` inside a relay run) | Fast fan-out inside one vendor; use `relay helper` when a relay worker needs cross-vendor or Git-worktree-isolated depth-1 helpers. |

See [docs/workflows.md](../docs/workflows.md) for the complete routing guide, partner state machine, and end-to-end CLI recipes.

---

## Install as a Skill (Codex App / Claude Code)

For a first install, copy this repository's HTTPS URL from **Code** on GitHub. Run the block in Bash with Git and Python 3.10+ available. It links the checkout so a later update also updates the Skill. Existing installations are left in place.

```bash
read -rp "GitHub clone URL: " RELAY_URL
git clone "$RELAY_URL" agent-relay && (
  cd agent-relay || exit 1
  mkdir -p "$HOME/.local/bin" "$HOME/.codex/skills" "$HOME/.claude/skills"
  if [ ! -e "$HOME/.local/bin/relay" ]; then
    ln -s "$PWD/bin/relay" "$HOME/.local/bin/relay"
  fi
  for skills in "$HOME/.codex/skills" "$HOME/.claude/skills"; do
    if [ ! -e "$skills/bron" ]; then
      ln -s "$PWD/skills/bron" "$skills/bron"
    fi
  done
)
export PATH="$HOME/.local/bin:$PATH"
read -rsp "DeepSeek API key: " DEEPSEEK_API_KEY && export DEEPSEEK_API_KEY
printf '\n'
relay roles show
relay providers check --profile agent-relay/configs/codex-deepseek.example.toml
```

If your Codex version uses [the user Skill directory](https://learn.chatgpt.com/docs/build-skills) at `~/.agents/skills`, use that directory in place of `~/.codex/skills`. [Claude Code personal Skills](https://code.claude.com/docs/en/skills) use `~/.claude/skills`. Start a new session with access to the same PATH and environment. A desktop app launched separately may need its own environment setup. Keep credentials out of prompts, Git and profiles.

### Try it in conversation

Open the target project. The example uses a signed-in Codex CLI for the worker and reviewer. With only Claude Code installed, also request Claude Code for those two roles. Make sure you can share the brief and review material with the selected providers.

> 用 bron 和 ds 一起分析缓存失效问题，用 medium 落实并存为默认。权重直接用综合能力，以后不询问权重。

The current chat writes its own independent R1 stance. Relay runs DeepSeek as the external analyst. The Skill saves the roles, effort and focus preference to `~/.agent-relay/roles.toml`. In a new session, select the next task or describe it, then say the following.

> 使用 bron 与 codex 进行探讨。

Or, to run both analysis and implementation with the saved defaults:

> 使用 bron 分析和落实。

Run `relay roles show` to see the active source and preferences. `relay roles save-default --no-ask-focus` reuses the current template and skips future weighting questions. `--ask-focus` restores the optional one-round question. Older profiles default to `ask_focus = true`. Say “直接默认” to skip it once. These preferences guide conversation. The CLI stays non-interactive.

The following command saves the same template from the checkout.

```bash
relay roles save-default --profile configs/codex-deepseek.example.toml \
  --override analysis.lead=host:host-session:none --override analysis.lead.authority=lead \
  --override analysis.challenger.authority=challenger --override execution.worker=::medium \
  --focus overall --no-ask-focus
relay roles show
```

Use `--output PATH` for a separate TOML file, then `relay roles show --profile PATH` to inspect it. `--focus` applies weights and saves the selected `default_focus`. `--benchmarks PATH` saves the benchmark file location. Explicit question flags take precedence over `--override benchmarks.ask_focus=false`. Saving omits role environment mappings. The default path follows `RELAY_ROLES_FILE` or `RELAY_HOME` when configured. Use `--json` for the saved path and full profile.

---

## 30-Second Quickstart (Zero API Keys & Zero Environment Setup)

`agent-relay` requires **only Python 3.10+ (pure stdlib)** — whether you use a virtualenv, `pip`, `pipx`, `uv`, or no package manager at all is completely up to you.

### Option 1: Zero-Install Direct Run (Fastest — no `venv` or `pip` needed)

```bash
./bin/relay demo

# Optional: expose `relay` globally on your PATH (symlink-safe on Linux & macOS)
mkdir -p ~/.local/bin && ln -s "$(pwd)/bin/relay" ~/.local/bin/relay
```

`./bin/relay` automatically propagates `PYTHONPATH` to worker and helper subprocesses, so `python3 -m agent_relay.cli ...` works inside sub-agents even without `pip install`.

### Option 2: Optional Package Install (if you prefer `pip` / `venv` / `pipx` / `uv`)

```bash
pip install -e .
relay demo
```

> **Note (Ubuntu / Debian PEP 668)**: If your system Python blocks global `pip install` (`externally-managed-environment`), either use your preferred `venv` / `pipx` / `uv` or simply skip installation and run `./bin/relay` directly.

`relay demo` spins up a temporary local Git repo and exercises the full loop offline in ~2 seconds: parallel `inherit` + `worktree` helpers, soft-steering, `READY_FOR_REVIEW` → `REVISE` → v2 delivery, `--verify-policy ask` approval + out-of-lock execution, SHA-locked `ACCEPT`, and `relay land --clean`.

### Reading results and scripting

`relay show "$RUN" --after 3` lists events after revision 3 and shows the current turn, active attempt, unresolved steering IDs and board path. Each event body defaults to 1,200 characters. Use `--max-body-chars N` to change the limit or `--full` to expand bodies. `--json` returns the original unabridged snapshot with the same event filter.

Panel creation, R1 submission and collection, arbitration, R2, escalation resolution and spec locking now print concise summaries. Look for each analyst's position, risks, artifact paths and next command. Pipeline execution and review summarize the run, verdict and verification gate. **Scripts parsing these results must pass `--json`** to receive the original full object. This is a display change only. The full artifacts remain available on disk.

### Try Codex and DeepSeek together

Start in this checkout with a signed-in Codex CLI and a clean Git repository you can use for a trial. The example sends the brief and potentially workspace information to both providers. Use material approved for sharing. Model calls can incur charges.

```bash
export PATH="$PWD/bin:$PATH"
read -rsp "DeepSeek API key: " DEEPSEEK_API_KEY && export DEEPSEEK_API_KEY
printf '\n'
PROFILE=configs/codex-deepseek.example.toml
relay providers check --profile configs/codex-deepseek.example.toml
```

Check that Codex is available and the DeepSeek key shows `SET`. With no Claude Code CLI, the challenger uses built-in HTTP. To force HTTP on a machine with Claude Code, add `--override analysis.challenger=deepseek_api:deepseek-reasoner` to initialization. The example uses the profile's 55/45 weights. Add `--focus overall` for benchmark-based weights.

```bash
REPO=/path/to/your/test-repo
PANEL=$(relay panel init --json --profile "$PROFILE" --repo "$REPO" \
  --brief "Add a short example to the README and check the formatting." \
  --verify-cmd "git diff --check HEAD^ HEAD" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["panel_id"])')
relay panel run-r1 "$PANEL"
relay panel arbitrate "$PANEL"
```

Inspect the decision. For `r2_challenge_required`, run `relay panel challenge-r2 "$PANEL"`. For `escalate_to_user`, review both proposals before using `relay panel resolve-escalation`. Continue only at `ready_to_lock`.

```bash
relay panel lock-spec "$PANEL"
relay pipeline execute "$PANEL" --relay-bin "$PWD/bin/relay"
relay serve
```

Open the printed one-time URL. You can also start the dashboard in a second terminal during execution. For verification approval, use the run UUID with `relay serve --run UUID`.

**Choose one execution mode before launching.** The example's `separate_session` default gives the worker its own slot and supports a separate `relay pipeline review "$PANEL"`. For a bound Codex partner, we recommend `in_session_subagent` to keep the lead's context and audit delegated work. Supply `--owner workspace-alpha` at panel initialization and use the matching idle lead slot. Replace the execute line above with the following command.

```bash
relay pipeline execute "$PANEL" --relay-bin "$PWD/bin/relay" \
  --override execution.worker.dispatch_mode=in_session_subagent \
  --override execution.worker.partner_slot=analysis.lead \
  --override execution.worker.delegate_model=gpt-5-codex \
  --override execution.worker.delegate_effort=medium
relay pipeline audit-delegation "$PANEL"
```

For a new panel, omit those overrides to switch back to the example's separate worker. Avoid launching the same locked panel twice.

For Antigravity or the separate debate Skill, link the desired directory under `skills/` into your client's skill directory.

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
relay serve "$RUN" --open
# Or read-only overview of all active runs & cross-worktree overlaps:
relay serve --open

# 4. Queue non-interrupting guidance mid-run (or use the web dashboard)
relay steer "$RUN" "Preserve backward compatibility for existing CLI flags."

# 5. Approve verification gate & land ONLY the accepted SHA
relay verify approve "$RUN" v-1 --sha <checkpoint_sha>
relay land "$RUN" --commit-msg "feat: implement feature X" --clean
```

### Helpers and verification

A worker can delegate one level deep. Use `inherit` for a read-only review or
`worktree` for edits. The lead inspects the helper patch before incorporating
it into the worker tree. The reviewer sees one combined delivery.

```bash
relay helper add "$RUN" --name tests --provider deepseek --workspace worktree --brief "Cover empty inputs"
relay helper status "$RUN"
relay helper wait "$RUN"
relay helper diff "$RUN" tests
# After inspecting the patch
relay helper land "$RUN" tests
```

To stop a running helper, use `relay helper kill "$RUN" tests`. Inspect the
worktree before opting into removal with `--remove-worktree`.

For an ask-policy verification, inspect the command and full checkpoint SHA
in the run. The approver authorizes that specific delivery. If the check is
still queued, the runner can start it explicitly.

```bash
relay verify approve "$RUN" "$VERIFY_ID" --sha "$SHA"
relay verify run "$RUN" "$VERIFY_ID" --sha "$SHA"
relay status "$RUN"
```

Check the result before acceptance. A waiver requires a reason. See
[verification and landing](../PROTOCOL.md#2-sha-locked-delivery-verification--landing)
for changed targets, interrupted checks and recovery.

### Recording steering decisions

After the worker receives a note in its prompt, use its stable ID with `relay post`. For example, at worker gate 3 with two delivered notes, the worker can document a test and propose a deferral. The reviewer can confirm the deferral after inspecting the delivery and satisfying any verification gate.

```bash
printf '%s\n' 'Preserved CLI flags and tested compatibility.' | relay post "$RUN" --as worker --at 3 READY_FOR_REVIEW \
  --steer-disposition '{"id":"st-1","disposition":"adopted","evidence":"tests/test_cli.py covers legacy flags"}' \
  --steer-disposition '{"id":"st-2","disposition":"deferred","reason":"New flags require a separate API review"}'
printf '%s\n' 'Reviewed tests and scope.' | relay post "$RUN" --as reviewer --at 4 ACCEPT --sha "$SHA" \
  --steer-disposition '{"id":"st-2","disposition":"confirmed","reason":"Approved separate API review"}'
```

Use the current gate and delivery SHA from `relay show "$RUN"`. Omit `--sha` for non-Git runs. See [the steering protocol](../PROTOCOL.md#3-non-interrupting-soft-steering) for waivers, cancellations and reminders.

### Connect an MCP client

`relay mcp` runs a local stdio server using only the Python standard library. The default role is `operator`. Writable sessions return a risk reminder in `initialize.instructions` asking clients to confirm whether to switch to `--readonly` or narrow the role and run. This message does not suspend writes. For observation, start with `--readonly`. From the repository root, choose the registration command for [Codex](https://developers.openai.com/codex/mcp/) or [Claude Code](https://code.claude.com/docs/en/mcp).

```bash
codex mcp add relay -- "$PWD/bin/relay" mcp --readonly
claude mcp add --transport stdio relay -- "$PWD/bin/relay" mcp --readonly
```

For a client that accepts an `mcpServers` map, install `relay` on its PATH or replace `relay` in `command` with the absolute path to `bin/relay`.

```json
{
  "mcpServers": {
    "relay": {
      "command": "relay",
      "args": ["mcp", "--readonly"]
    }
  }
}
```

Ask the client to call `relay_list_runs`, then read `relay://runs/<UUID>/board`. To let a reviewer post on one board, replace `--readonly` with `--role reviewer --run <UUID>`. Use the ID from the list. Pass `--state-root <DIR>` to select the directory containing `runs/`, `partners/` and `panels/`.

**Without restrictions the server grants operator access**, including verification, cancellation, panel writes and Git landing. Grant this only to a trusted client. A run binding limits scope but leaves the selected role's run permissions intact. See the [MCP contract](../PROTOCOL.md#9-mcp-over-stdio) for roles, retries and trusted commands.

### Tool arguments

All 23 tools are available to an unbound operator. The live `inputSchema` defines required fields, types, bounds and enums. Unknown fields are rejected.

| Read tool | Inputs and purpose |
| --- | --- |
| `relay_list_runs` | Set `include_all` to include closed runs. |
| `relay_get_status` | `run_id` and optional `tail` for event previews (0–100, default 10). For paged JSON text set `detail` to `events`, `steering` or `verifications`. |
| `relay_get_diff` | `run_id` and `mode` of `full`, `incremental` or `review` for the delivery checkpoint. The default is `full`. Follow `next_cursor` while `truncated` and verify `checkpoint_sha` on every page. |
| `relay_list_panels`, `relay_get_panel` | List panels or inspect one by `panel_id`. |
| `relay_partner_show`, `relay_partner_backflow_list` | Supply `owner_id` and optionally `slot`. Show supports `all_slots`. |
| `relay_weights_categories`, `relay_weights_recommend` | Inspect capability categories or request weights for `models` and `focus`. |

Run writes take `run_id`. Read status first to obtain the current revision, delivery SHA and verification identifiers.

| Write tool | Inputs and effect |
| --- | --- |
| `relay_post` | Supply `actor`, `at`, `kind` and `body`. Use `expected_sha` to pin review, `red` to escalate a worker request and `steer_dispositions` for the objects in [steering decisions](#recording-steering-decisions). The server binds each decision to its delivery. |
| `relay_steer`, `relay_steer_clear` | Queue `body` with optional `resume` and `expected_revision`, or cancel pending notes by `target` (ID or `all`). |
| `relay_cancel` | Use `action` of `PAUSE` (default) or `STOP` and an optional `reason`. Copy the active `attempt_id` to `expected_attempt_id`. Inspect each termination result, especially `unknown`. |
| `relay_verify_approve`, `relay_verify_waive` | Supply `verify_id` and matching `sha`. A waiver requires a `reason`. |
| `relay_verify_run` | Supply `verify_id` and optionally `sha`. Only a queued verification can start. Check `executed` and `status` to distinguish a skipped call from a passed or failed check. |
| `relay_land` | Use `dry_run` to check applicability, `commit_msg` to commit, `clean` to remove the workspace after landing. See the candidate controls below. |
| `relay_partner_backflow_resolve`, `relay_partner_backflow_requeue` | Supply `owner_id`, `note_id`, `batch_id`, `actor` and optional `slot`. Resolve with `disposition` and `evidence` or `reason`, optionally `resolved_run` and `resolved_sha`. Requeue with `reason` and optional `delivered_run` and `attempt`. |
| `relay_panel_init` | Supply inline `brief` text and a `repo` inside the state root. Optional inputs include `panel_id`, `owner_id`, `focus`, `approach_options` and `default_approach_id`. File-like brief text is literal. |
| `relay_panel_submit_r1` | Supply `panel_id`, `role_id` and a structured R1 `payload`. MCP submissions retain `proposed_verify_cmd` as evidence only. Arbitration excludes these proposals when selecting a command for the pipeline. |
| `relay_panel_arbitrate`, `relay_panel_lock_spec` | Supply `panel_id`. Arbitration leaves challenges for explicit follow-up. Only a ready panel can lock. Neither tool launches analysts. |

### Execution and retries

Use a stable `request_id` for retries of the same post, steer, clear, cancel or verification operation. Changed parameters return `IDEMPOTENCY_CONFLICT`. The cache separates tools and acting identities. Use a new key for a new intent. A client timeout can leave a verification or landing in progress. Query status before retrying and inspect any interrupted publication as described in [landing and recovery](../PROTOCOL.md#2-sha-locked-delivery-verification--landing).

Status detail and diff pages accept `cursor` and `max_bytes` (4–65536, default 12288). Concatenate text before parsing. A changed file invalidates the cursor. The per-session redacted cache expires after 60 seconds and holds up to 16 entries or 32 MiB. Use `structuredContent` for data and inspect error fields `code`, `field`, `current_revision`, `retryable` and `next_action`.

For a moved target, choose either `approve_reverify` or the exact registered `verify_cmd`. Recovery, synchronization retries and skipping revalidation require the local CLI. Inspect an interrupted verification and its process before approving a new attempt.

Treat local state, registered workspaces and commands as trusted. A registered Git workspace may be outside the state root. A detached Git worktree shares repository data and provides no process sandbox. Output is bounded and redacted. Keep credentials out of board text, patches, briefs and test output because these can reach the connected client.

See the [stdio protocol](../PROTOCOL.md#9-mcp-over-stdio) for permissions and resources.

### Action Required inbox

`relay serve` opens a read-only overview. Click a run to inspect its gate, active attempt and sync status. User turns, unresolved steering IDs and failed syncs take priority over routine reviews, including failed sync after closure. Click a panel to see its next CLI command for R1, arbitration, escalation, locking or execution.

`relay serve --run UUID` or `relay serve "$RUN"` limits the page to one writable run and hides panels. Append `--readonly` for inspection. Pause and Stop require a second click on the same run, revision, attempt and action. They stop dispatch. Use `relay cancel` for process termination. A delivered note still needs resolution. At a user acceptance gate, explicitly confirm a rejection or deferral, or waive an eligible note with a reason. Queued notes require delivery or cancellation.

### Local vs. Remote `relay serve`

- **Local machine (macOS / Linux desktop)**: Run `relay serve "$RUN" --open` to bind `127.0.0.1` and open the one-time bootstrap URL directly in your default browser — **no port forwarding needed**.
- **Remote SSH host**: Run `relay serve "$RUN"` on the remote host, forward the printed loopback port from your local machine, and open the one-time URL locally:
  ```bash
  ssh -N -L <port>:127.0.0.1:<port> <host>
  ```
- **Automatic port fallback**: When `--port` is omitted, `relay serve` tries `8765` and automatically switches to an available loopback port if `8765` is busy (pass `--port 0` to pick any free port directly; passing an explicit `--port <N>` fails loudly if `<N>` is occupied).

---

## Partner Binding & Session Seeding Quickstart

Maintain one persistent 1:1 worker partner per host session (`<owner_id>`) without risking concurrent session corruption:

```bash
# Option A (Automatic): let `relay init --partner` resolve new/resume/fork,
# backfill the Turn 1 session ID, inject handoff/backflow context, and unlock on close.
RUN=$(relay init \
  --worker codex --reviewer manual \
  --partner workspace-alpha \
  --worktree --repo /path/to/your/repo \
  <<< "Investigate failing integration test and propose minimal fix.")
relay daemon "$RUN"

# While RUN is still open (active worker OR open reviewer/user gate),
# starting an independent branch with `--partner workspace-alpha` automatically
# forks an isolated child session instead of corrupting the primary partner!
# (For same-topic updates, inspect `steer_hint` and use `relay steer "$RUN" ...`.)

# Isolated double-blind debate R1 (always forks when supported, never pollutes primary):
DEBATE_DECISION=$(relay partner resolve workspace-alpha --mode debate --provider codex --json)

# Manual / external dispatch integration & backflow:
relay partner resolve workspace-alpha --mode dispatch --provider codex --json
relay partner record-launch workspace-alpha --kind main --provider codex --task-ref job-42 --pid 12345
relay partner record-finish workspace-alpha --kind fork --session-id <fork_sid> \
  --backflow "Fork verified migration order; safe to reuse schema v2."

# Lazy cross-session handoff (summarizes old partner in <=4k chars; new partner starts only when needed):
relay partner prepare-handoff \
  --old-owner workspace-alpha \
  --new-owner workspace-beta \
  --summary "Core invariants and open items..." \
  --handoff-file /path/to/handoff.md

# Explicit one-off session seeding (never target an interactive IDE/terminal session!):
relay init --worker codex --worker-session <existing_sid> --worktree --repo /path/to/your/repo <<< "..."
relay init --worker claude --fork-session <source_sid> --worktree --repo /path/to/your/repo <<< "..."

# Safe fork hygiene (always computes `selected_forks - all_primaries` globally across all slots):
relay partner list-forks --json
```

### Follow up on partner summaries

An idle main session receives fork summaries with stable IDs. Inspect the current delivery batch before recording a decision. Use the same `--slot` on every command for a named slot.

```bash
relay partner backflow list workspace-alpha
# Copy batch_id from the delivered note into BATCH.
relay partner backflow resolve workspace-alpha bf-1 adopted --batch "$BATCH" --actor reviewer --evidence "Cache regression test passes"
```

For `deferred` or `dismissed`, supply `--reason`. To retry an unresolved delivery after inspecting an uncertain attempt, use `relay partner backflow requeue workspace-alpha bf-1 --batch "$BATCH" --actor reviewer --reason "Confirmed no worker started"`. A new delivery retains the note ID and gets a new batch. See [partner binding](../PROTOCOL.md#6-11-partner-binding-invariants-relay-partner) for automatic failure recovery.

---

## Modular Roles, Capability Weighting & Panel Pipeline

Compose N≥2 analysts, an isolated executor, and a read-only CLI reviewer declaratively in `roles.toml` (see [configs/roles.example.toml](../configs/roles.example.toml)) and weight analysts dynamically from [configs/benchmarks.example.toml](../configs/benchmarks.example.toml):

```bash
# 1. Inspect 6 capability dimensions (default: overall) & preview dynamic Lead switching
relay weights categories
relay weights recommend --profile configs/roles.example.toml --focus coding
relay weights recommend --profile configs/roles.example.toml --focus writing,long_context

# 2. Hot-swap any role or attribute via --override (zero TOML edits)
relay roles show --profile configs/roles.example.toml \
  --override analysis.challenger=gemini:gemini-2.5-pro:high \
  --focus long_context

# 3. Run N>=2 blind R1 analysis -> tiered evidence-weighted arbitration -> SHA-256 locked spec
PANEL=$(relay panel init --json \
  --brief "Refactor scheduler retry loop and add regression coverage." \
  --repo /path/to/your/repo --owner workspace-alpha \
  --profile configs/roles.example.toml --focus coding \
  --verify-cmd "pytest -q" | python3 -c "import json,sys; print(json.load(sys.stdin)['panel_id'])")
relay panel submit-r1 "$PANEL" --role analysis.host --file host_r1.json
relay panel run-r1 "$PANEL"
relay panel arbitrate "$PANEL"
relay panel lock-spec "$PANEL"

# 4. Execute in `separate_session` mode (default) + automated read-only CLI review & landing
relay pipeline execute "$PANEL"
relay pipeline review "$PANEL" --auto-approve-verify --auto-land

# Or hot-swap execution to `in_session_subagent` (reuse bound lead session + audit delegation):
relay pipeline execute "$PANEL" \
  --override execution.worker.dispatch_mode=in_session_subagent \
  --override execution.worker.delegate_model=gpt-5-codex \
  --override execution.worker.delegate_effort=xhigh \
  --override execution.worker.partner_slot=analysis.lead
relay pipeline audit-delegation "$PANEL"

# Refresh benchmark scores anytime from JSON:
relay weights update --from-json scores.json --output ~/.agent-relay/benchmarks.toml
```

---

## Provider & Chinese Model Support Matrix

Run `relay providers` to inspect active profiles (customizable via `~/.agent-relay/providers.toml`; see [configs/providers.example.toml](../configs/providers.example.toml)). Keep secrets in the environment. Relay saves role settings with the panel.

```sh
relay providers check --profile configs/codex-deepseek.example.toml
relay providers check --profile configs/multi-model-kimi.example.toml --json
relay weights check --force
```

The offline check shows CLI availability, key presence and transport per role. It cannot validate account access or model availability. Change the model in the profile to match your account. The weights check uses the local snapshot and normally reminds once per day when stale.

For blind R1, challenges and review, `deepseek`, `kimi` and `glm` use Claude Code when installed. If the default CLI is absent and the matching key is set, Relay switches to stateless HTTP and records `transport=openai_compat_http` and `fallback_from=claude`. A failed CLI invocation never triggers a second request. Execution requires a tool CLI. See the [Codex and DeepSeek profile](../configs/codex-deepseek.example.toml) for session delegation and the [Kimi profile](../configs/multi-model-kimi.example.toml) for a DeepSeek worker.

**Data sharing.** HTTP sends the role prompt (which can include the brief, evidence and review diff) and up to 8 KiB of redacted top-level workspace names to the selected endpoint. Use only with approved material. HTTP roles have no tools, session resume or fork. For source-dependent analysis include the necessary excerpts in the brief or use a local CLI.

| Explicit HTTP provider | API base | Key environment |
| --- | --- | --- |
| `deepseek_api` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |
| `kimi_api` | `https://api.moonshot.cn/v1` | `MOONSHOT_API_KEY` or `KIMI_API_KEY` |
| `glm_api` | `https://open.bigmodel.cn/api/paas/v4` | `ZHIPU_API_KEY` |
| `openai_compat` | `OPENAI_BASE_URL` including any version prefix | `OPENAI_API_KEY` |

The adapter posts to `/chat/completions`. For `openai_compat`, set a role model or `OPENAI_MODEL`. HTTPS is required outside loopback.

### CLI transports

| Provider | CLI / Protocol | Key Env Var | Resume | Fork | Status (2026-12-11) |
| --- | --- | --- | --- | --- | --- |
| `codex` | `codex exec --json` | Codex CLI auth | Yes | Yes (`exec fork`) | Verified |
| `claude` | `claude -p --setting-sources "" --output-format stream-json` | `ANTHROPIC_API_KEY` | Yes | Yes (`--fork-session`) | Verified |
| `deepseek` | Claude Code → `https://api.deepseek.com/anthropic` (`deepseek-chat`) | `DEEPSEEK_API_KEY` | Yes | Yes (`--fork-session`) | Verified (live edit + tool call + revise + redeliver) |
| `glm` | Claude Code → `https://open.bigmodel.cn/api/anthropic` (`glm-4.7`) | `ZHIPU_API_KEY` | Yes | Yes (`--fork-session`) | Example config (unverified on CI) |
| `kimi` | Claude Code → `https://api.moonshot.cn/anthropic` (`kimi-k2-thinking`) | `MOONSHOT_API_KEY` | Yes | Yes (`--fork-session`) | Example config (unverified on CI) |
| `gemini` | `gemini -p ... -o stream-json` | Gemini CLI auth | Yes | No (falls back to `new`) | Example config (unverified on CI) |
| `generic` | Any custom CLI (`--worker-cmd`, stateless context handoff) | Custom | No | No | Verified |

Providers with `Fork = No` (such as `gemini`, `generic`, or custom TOML profiles leaving `fork = false`) automatically fall back to `action="new"` (`reason="provider_no_fork_fallback"`) when `relay partner resolve` requests an isolated fork, while explicit `relay init --fork-session` fast-fails cleanly.

---

## Platform Capabilities & Security Boundary

| Capability | Linux (with user `systemd`) | Linux (no systemd) / macOS |
| --- | --- | --- |
| Board state, partner binding, worktree checkpoints, helpers, verify, `relay serve` | Full | Full (macOS skips `/proc/self/mountinfo` gracefully) |
| Hard-cancel (`relay cancel`) | Whole local process tree via `systemd-run --user --scope` | Best-effort `start_new_session` + `killpg` (honestly reported; detached grandchildren may survive) |
| Liveness detection | 3-state (`alive` / `exited` / `unknown`) | 3-state via `ps` / `os.kill(pid, 0)` |

- **Default sandbox**: `workspace-write` (never `danger-full-access` unless you explicitly pass `--sandbox danger`).
- **Landing after the target moves**. `relay land "$RUN"` retests the accepted patch on the current branch tip under `auto`. With `ask`, inspect the new tip and add `--approve-reverify`. Use `--verify-cmd "pytest -q"` to authorize a different command or enable testing under `off`. A failed check blocks landing. Find the attempt and log path in `state.json` under `candidate_verifications`. Emergency human overrides use `--skip-reverify --skip-reverify-reason "reason"`. Verified commits use a Git ref transaction and bypass commit hooks and ordinary signing. See [landing and recovery](../PROTOCOL.md#2-sha-locked-delivery-verification--landing).
- **`--verify-policy auto` caution**: Only use `auto` on trusted local repositories; for untrusted code, use `ask` (inspect diff first) or `off`.
- **`relay serve` security**: Loopback `127.0.0.1` only, strict `Host` & same-origin `Origin` checks, one-time bootstrap URL exchanged for an in-memory `X-Relay-Token`, `409 Conflict` on stale gate/SHA edits, and `request_id` idempotency.
- **Interactive session safety**: Never point `--worker-session` or provider `--resume` at an interactive IDE/terminal session the user is actively chatting in.

---

## Troubleshooting

- **Codex `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` on restricted Linux hosts (Docker, HPC clusters, AppArmor/userns restrictions)**:
  Codex's default `workspace-write` sandbox uses Bubblewrap (`bwrap`) network/user namespaces, which may be blocked inside unprivileged containers or hardened kernels. Pass `--sandbox danger` to `relay init` on those hosts:
  ```bash
  relay init --worker codex --sandbox danger --worktree --repo /path/to/your/repo --verify-policy ask ...
  ```
  Even with `--sandbox danger`, edits remain isolated inside the `--worktree`, deterministic tests stay gated behind `--verify-policy ask`, and `relay land` strictly applies only the reviewed, SHA-locked checkpoint.

---

## Documentation & Skills Navigation

- **Protocol specification**: [PROTOCOL.md](../PROTOCOL.md) — authoritative state machine, SHA-locking, session seeding/forking, and partner binding invariants.
- **Workflows & state machine guide**: [docs/workflows.md](../docs/workflows.md) — mode selection matrix, complete `relay partner` state machine, and 4 end-to-end CLI workflows.
- **Host & worker skills**:
  - [skills/bron/SKILL.md](../skills/bron/SKILL.md) — full Coordinator + Worker skill (`bron`, covering default routing, 1:1 partner binding, review gates, worktrees, verification, and landing).
  - [skills/cross-model-debate/SKILL.md](../skills/cross-model-debate/SKILL.md) — structured cross-model debate (R1 double-blind fork → `agent-relay` conflict convergence → backflow, plus optional 3-round symmetric and single-round critique modes).
  - [skills/CLAUDE.md](../skills/CLAUDE.md) — concise worker discipline guide for Claude Code and Anthropic-compatible providers.
- **Antigravity native side-pane integration**:
  - [integrations/antigravity/README.md](../integrations/antigravity/README.md) — setup, best-fit scenarios, plugin boundaries, env vars, and `--agy-reviewer` / `--notify-cmd` wiring.
  - [integrations/antigravity/skills/relay-panel/SKILL.md](../integrations/antigravity/skills/relay-panel/SKILL.md) — Antigravity host skill for opening the zero-token `relay-panel` side pane.
- **Configuration templates**:
  - [configs/providers.example.toml](../configs/providers.example.toml) — provider endpoints & secret env mapping.
  - [configs/roles.example.toml](../configs/roles.example.toml) — modular multi-agent roles (`separate_session` & `in_session_subagent` modes).
  - [configs/benchmarks.example.toml](../configs/benchmarks.example.toml) — date-stamped 6-category public model benchmark snapshot.
