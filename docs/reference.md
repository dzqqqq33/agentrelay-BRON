# agent-relay reference

[Home](../README.md) · [CLI](#everyday-usage) · [Helpers](#helpers-and-verification) · [MCP tools](#tool-arguments) · [Inbox](#action-required-inbox) · [Partners](#partner-binding--session-seeding-quickstart) · [Profiles](#modular-roles-capability-weighting--panel-pipeline) · [Troubleshooting](#troubleshooting)

Run examples from the checkout root. Use `relay --help` to list commands and
`relay <command> [subcommand] --help` for flags, defaults and accepted values.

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

## Conversation and saved profiles

See [Skill installation](../README.md#install-as-a-skill-30s) and [conversation examples](../README.md#use-in-conversation).
The Codex + DeepSeek example uses Codex CLI for execution and review. With only Claude Code installed, select Claude Code for both roles.

Run `relay roles show` to see the active source and preferences. `relay roles save-default --no-ask-focus` reuses the current template and skips future weighting questions. `--ask-focus` restores the optional one-round question. Older profiles default to `ask_focus = true`. Say “直接默认” to skip it once. These preferences guide conversation. The CLI stays non-interactive.

Set `CURRENT_MODEL` to the actual model ID reported by your host before saving this template. Refresh the override when the host changes.

```bash
relay roles save-default --profile configs/codex-deepseek.example.toml \
  --override "analysis.lead=host:${CURRENT_MODEL:?set the actual host model}:none" --override analysis.lead.authority=lead \
  --override analysis.challenger.authority=challenger --override execution.worker=::medium \
  --focus overall --no-ask-focus
relay roles show
```

Use `--output PATH` for a separate TOML file, then `relay roles show --profile PATH` to inspect it. `--focus` applies weights and saves the selected `default_focus`. `--benchmarks PATH` saves the benchmark file location. Explicit question flags take precedence over `--override benchmarks.ask_focus=false`. Saving omits role environment mappings. The default path follows `RELAY_ROLES_FILE` or `RELAY_HOME` when configured. Use `--json` for the saved path and full profile.

---

## CLI installation

Use the [checkout launcher](../README.md#documentation--zero-key-demo) for a zero-install trial.

### Optional package install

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
[verification and landing](PROTOCOL.md#2-sha-locked-delivery-verification--landing)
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

Use the current gate and delivery SHA from `relay show "$RUN"`. Omit `--sha` for non-Git runs. See [the steering protocol](PROTOCOL.md#3-non-interrupting-soft-steering) for waivers, cancellations and reminders.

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

**Without restrictions the server grants operator access**, including verification, cancellation, panel writes and Git landing. Grant this only to a trusted client. A run binding limits scope but leaves the selected role's run permissions intact. See the [MCP contract](PROTOCOL.md#9-mcp-over-stdio) for roles, retries and trusted commands.

### Tool arguments

See the [23 MCP tools and argument tables](PROTOCOL.md#tool-arguments) and
[execution and retries](PROTOCOL.md#execution-and-retries) for request IDs,
pagination, timeouts and recovery.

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

For `deferred` or `dismissed`, supply `--reason`. To retry an unresolved delivery after inspecting an uncertain attempt, use `relay partner backflow requeue workspace-alpha bf-1 --batch "$BATCH" --actor reviewer --reason "Confirmed no worker started"`. A new delivery retains the note ID and gets a new batch. See [partner binding](PROTOCOL.md#6-11-partner-binding-invariants-relay-partner) for automatic failure recovery.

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
- **Landing after the target moves**. `relay land "$RUN"` retests the accepted patch on the current branch tip under `auto`. With `ask`, inspect the new tip and add `--approve-reverify`. Use `--verify-cmd "pytest -q"` to authorize a different command or enable testing under `off`. A failed check blocks landing. Find the attempt and log path in `state.json` under `candidate_verifications`. Emergency human overrides use `--skip-reverify --skip-reverify-reason "reason"`. Verified commits use a Git ref transaction and bypass commit hooks and ordinary signing. See [landing and recovery](PROTOCOL.md#2-sha-locked-delivery-verification--landing).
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

- **Protocol specification**: [PROTOCOL.md](PROTOCOL.md) — authoritative state machine, SHA-locking, session seeding/forking, and partner binding invariants.
- **Workflows & state machine guide**: [docs/workflows.md](../docs/workflows.md) — mode selection matrix, complete `relay partner` state machine, and 4 end-to-end CLI workflows.
- **Host & worker skills**:
  - [skills/bron/SKILL.md](../skills/bron/SKILL.md) — full Coordinator + Worker skill (`bron`, covering default routing, 1:1 partner binding, review gates, worktrees, verification, and landing).
  - [skills/cross-model-debate/SKILL.md](../skills/cross-model-debate/SKILL.md) — structured cross-model debate (R1 double-blind fork → `agent-relay` conflict convergence → backflow, plus optional 3-round symmetric and single-round critique modes).
- **Antigravity native side-pane integration**:
  - [integrations/antigravity/README.md](../integrations/antigravity/README.md) — setup, best-fit scenarios, plugin boundaries, env vars, and `--agy-reviewer` / `--notify-cmd` wiring.
  - [integrations/antigravity/skills/relay-panel/SKILL.md](../integrations/antigravity/skills/relay-panel/SKILL.md) — Antigravity host skill for opening the zero-token `relay-panel` side pane.
- **Configuration templates**:
  - [configs/providers.example.toml](../configs/providers.example.toml) — provider endpoints & secret env mapping.
  - [configs/roles.example.toml](../configs/roles.example.toml) — modular multi-agent roles (`separate_session` & `in_session_subagent` modes).
  - [configs/benchmarks.example.toml](../configs/benchmarks.example.toml) — date-stamped 6-category public model benchmark snapshot.

## Benchmark refresh

Run `relay weights sync --source aa --json` with `ARTIFICIAL_ANALYSIS_API_KEY` in the environment for the paginated [Artificial Analysis API](https://artificialanalysis.ai/data-api/docs). Use `--source url --url "$URL"` for a public JSON list or a `data` array. The custom endpoint receives no AA key. The default output is `~/.agent-relay/benchmarks.toml`. A failed download leaves the prior snapshot untouched.

Without a key, look up public scores in a browser. Replace the illustrative date, model and scores below with observed values and cite the exact source. Save the JSON outside the repository.

```json
{"meta":{"snapshot_date":"2025-01-01","sources":["https://artificialanalysis.ai/"]},"models":{"example-model":{"overall":55,"reasoning":48}}}
```

Run `relay weights update --from-json "$PATCH" --output ~/.agent-relay/benchmarks.toml` and repeat the recommendation. Intelligence, coding and math indices map to overall, coding and reasoning. Other dimensions require corresponding evaluations. Missing values preserve prior scores when present. A snapshot date records the refresh date, not the age of every retained metric.

Use an `[aliases]` table in the snapshot to map alternate names to model IDs. Provider prefixes, date suffixes, case and punctuation are ignored in matching. Built-ins include `ds`, `deepseek-r1`, `deepseek-v3` and `kimi`.

## Research rounds

Standard panels default to one round. Use `panel init --mode research` for three rounds or `--min-debate-rounds N` to override the count (1–5). Profiles can set `min_debate_rounds` under `[arbitration]`. After blind R1, run `relay panel arbitrate "$PANEL"` to open the next required round. Each analyst submits once per round. A changed R1 discards downstream rounds. Moderated panels reject replacing R1 after later submissions.

- R2 and R4 require cross-examination, for example `{"stance_summary":"Check coverage","challenges":["Does the sample exclude failed firms?"]}`.
- R3 and R5 require ordered responses to every other analyst's challenges, for example `{"stance_summary":"Revise estimate","responses":["Yes, widen the sample."],"unresolved":["Missing filings"],"recommended_plan":["Repeat with delisted firms"]}`. Attach supporting `evidence` using the R1 schema. Keep claims unverified until checked independently.

Use `relay panel submit-round "$PANEL" --round "$N" --role "$ROLE" --file "$REPLY"` for each manual or host role and `relay panel run-round "$PANEL" --round "$N"` for external analysts. When all replies arrive, the panel advances automatically. Repeat arbitration after the last round. The separate `challenge-r2` evidence gate still applies. Lock only at `ready_to_lock`.

Open `relay serve` and select a panel in the inbox or Debate menu to compare weights, challenges, evidence, outstanding objections and the locked plan. The read-only timeline refreshes every two seconds without model calls. A server scoped to a single run hides panels.

### Position history and live panel controls

Run `relay serve --panel-control --open` for the authenticated local overview. Select a debate to see each analyst's original and current position, intermediate summaries, objections paired with answers, and remaining disagreement. Legacy records retain their original text. A quoted opening word is a reading aid, never a vote. Later `approach_id` values govern subsequent arbitration. Provide `recommended_plan` when switching. Supply `dispositions` in response order, choosing `accepted`, `partial`, `rejected` or `open`. Explain the reason in each response.

The dashboard updates panel state and shows delivery receipts. The coordinator still runs the usual CLI round commands. No browser operation launches a provider, locks a spec or executes a pipeline. The default overview, `--readonly` and single-run dashboards do not permit these panel actions.

- Direct a question to one analyst or everyone. The UI shows the earliest eligible round after blind R1. If a recipient already submitted, the question moves to the following round. Later rounds see the completed exchange. Do not include secrets.
- Read `relay panel status "$PANEL" --json` before each submission. For each matching event in `interventions` return one answer in `user_answers`, for example `{"stance_summary":"Updated estimate","responses":["Use the measured rate."],"dispositions":["partial"],"user_answers":{"q1":"Measure marginal savings."}}`. The provider prompt includes eligible questions automatically.
- Pause blocks new submissions and invalidates in-flight provider results. Existing remote calls may still incur charges. Resume permits fresh dispatch. Stop ends the debate and retains its record under **Include closed**.
- Extend by one round up to five. New weights must total 100% and apply to this panel only. Re-arbitrate after reweighting. When ready to lock or awaiting escalation, choose a role and supply a rationale for a human decision. Review the selected plan before locking.
- On a locked panel with remaining rounds, a follow-up creates an independent panel with the original submissions and up to two additional rounds. Use its new ID for subsequent commands. The original spec stays locked.
