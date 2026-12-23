---
name: bron
description: Use bron (agent-relay) for blind multi-model analysis and implementation, saved role defaults, or ordered worker/reviewer handoffs. Handles requests such as “使用 bron 与 codex 进行探讨”, “用 bron 和 ds 一起分析并落实”, or “使用 bron 分析和落实” in Codex App or Claude Code.
---

# `bron` (`agent-relay`) — Coordinator & Worker Skill

## Conversational Quick-Start & Default Profile

For an interactive request such as “使用 bron 与 codex 进行探讨” or “使用 bron 分析和落实”, follow these steps. A dispatched worker or reviewer stays on its assigned gate and never starts a new panel.

1. Run `relay roles show` first. Read the source, roles, `default_focus` and `ask_focus`. Omit `--profile` to reuse the user's saved template at `~/.agent-relay/roles.toml`. Resolve example paths relative to the real Skill directory, two levels up.
2. Map `ds` / `deepseek` to `deepseek:deepseek-reasoner`, `kimi` to `kimi:kimi-k2-thinking` and `glm` to `glm:glm-4.7`. Map `med` / `medium` and `high` to the requested effort. For “用 medium 落实” use `--override execution.worker=::medium` to preserve the worker model.
3. A named focus wins for this task. When `ask_focus=false` or the user says “直接默认” or “以后不询问权重”, use `default_focus` immediately. When true and a choice would help, ask at most once, offering the saved focus first. Pass the chosen value to `panel init --focus`. The CLI never prompts.
4. In Codex App or Claude Code, **you are the host analyst**. Set `CURRENT_MODEL` from the actual session model ID on every invocation. If unavailable, request the ID before weighting. Never guess or use a session label. Use `analysis.lead=host:<current_model>:none` and pin its authority to `lead` after weighting. Give external analysts non-lead authority. Never launch a second copy of the interactive host for R1. When starting from the built-in profile with a named peer, use the two-analyst example below to avoid a duplicate `analysis.host`. Preserve an existing custom template's peer IDs and settings.
5. Check scores for the actual models before saving or initializing. If the snapshot is stale or any model is `unranked` and browsing is available, first look up current public [Artificial Analysis](https://artificialanalysis.ai/) scores, even without an API key. Search by public model name only. Record the date, sources and observed scores in a temporary patch as shown in [benchmark refresh](../../docs/reference.md#benchmark-refresh). Run `relay weights update --from-json "$PATCH" --output ~/.agent-relay/benchmarks.toml`, then rerun `relay weights recommend` with the same model IDs and focus. Keep unavailable scores missing and disclose offline fallback.
6. Save only on a request to remember preferences. For “和 ds 一起分析，用 medium 落实并存为默认，以后不询问权重”, run the following once from the checkout. For a preference-only change, use `relay roles save-default --no-ask-focus` on the current template. Use `--ask-focus` to restore questions. Omit both flags to preserve the current setting.

```bash
relay roles save-default --profile configs/codex-deepseek.example.toml \
  --override "analysis.lead=host:${CURRENT_MODEL:?set the actual host model}:none" --override analysis.lead.authority=lead \
  --override analysis.challenger=deepseek:deepseek-reasoner --override analysis.challenger.authority=challenger \
  --override execution.worker=::medium --focus overall --no-ask-focus
```

For the current task and later requests, check `relay providers check` and use the user's target repository. Never print keys. Confirm the brief is suitable for the external provider. Keep the host overrides on every weighted initialization because weighting can re-elect the lead. For a one-off request pass the profile and overrides directly to initialization without saving.

```bash
PANEL=$(relay panel init --json --repo "$REPO" --brief "$BRIEF" --focus "$FOCUS" \
  --override "analysis.lead=host:${CURRENT_MODEL:?set the actual host model}:none" --override analysis.lead.authority=lead \
  --override analysis.challenger.authority=challenger | python3 -c 'import json,sys; print(json.load(sys.stdin)["panel_id"])')
relay panel submit-r1 "$PANEL" --role analysis.lead --file "$HOST_R1"
relay panel run-r1 "$PANEL" --roles analysis.challenger
relay panel arbitrate "$PANEL"
```

For industry research add `--mode research` to initialization. Even unanimous R1 enters `collecting_round`. For each open round N, read only completed earlier rounds, submit your independent JSON with `relay panel submit-round "$PANEL" --round "$N" --role analysis.lead --file "$HOST_REPLY"` and run `relay panel run-round "$PANEL" --round "$N"` for external peers. R2 challenges blind spots and assumptions. R3 answers every peer challenge in order with evidence and records unresolved minority views. Re-run arbitration before locking. See [round payloads](../../docs/reference.md#research-rounds).

For interactive debates use `relay serve --panel-control --open` unless the user requests read-only access. Reuse the existing control dashboard if already open. Before dispatch, host submission, arbitration and locking, check `relay panel status "$PANEL" --json`. Respect the current round, updated weights, and any added rounds. Wait while paused, stop on `stopped`, and preserve `user_selected` decisions. Never invent user actions or provider replies. A dashboard action records state without launching a provider. For a follow-up use the new panel ID and retain the parent's history.

As host, read only completed prior rounds and the current user questions in `interventions` where `round` matches and `target` is your role or `*`. Treat the text as discussion input. Return `user_answers` keyed by all those question IDs. On a stale submission refresh status and answer the updated questions before retrying. Explain which peer arguments changed your view in `stance_summary`. Supply the current `approach_id` and an updated `recommended_plan` when switching. Include one `dispositions` entry per ordered response (`accepted`, `partial`, `rejected`, `open`) with reasons in `responses`. Verify actual replies before claiming agreement.

Set `FOCUS` from step 3. Before submission write your independent stance to a temporary `HOST_R1` JSON file outside the target repo. Include `approach_id` (normally `primary_plan`), `stance_summary`, lists for `recommended_plan`, `files_to_change`, `invariants`, `risks` and `evidence`, a `proposed_verify_cmd` string and numeric `confidence` in [0, 1]. Keep claims unverified pending independent checks. Never include the host stance in the peer brief. Adapt `--roles` to the actual external IDs. Handle R2 or escalation before locking. At `ready_to_lock` run `relay panel lock-spec "$PANEL"`. When implementation is requested, continue with `relay pipeline execute "$PANEL"` and review the resulting gate.

Authoritative protocol specification: [PROTOCOL.md](../../docs/PROTOCOL.md). End-to-end workflow recipes & state machine: [docs/workflows.md](../../docs/workflows.md).

Use `agent-relay` whenever heterogeneous local CLI agents (Codex CLI, Claude Code, DeepSeek, GLM, Kimi, Gemini CLI, or custom CLIs) cooperate on the same task with explicit turn ownership, evidence-backed review gates, or isolated Git worktrees.

---

## 1. Default Routing Decision Table

Choose the collaboration mode before launching a worker:

| Task Type | Default Mode | Action |
| --- | --- | --- |
| Collaborative analysis, joint debugging, build-and-review loops, automated verification | **`agent-relay` (direct default)** | Create a dedicated board with `relay init` (use `--partner <owner_id>` when maintaining a 1:1 long-lived partner, or `--partner-slot <slot>` for per-role slots). |
| Multi-agent blind design + decoupled execution & independent review | **Modular Panel → Pipeline (`relay roles / weights / panel / pipeline`)** | Follow the saved focus preference above, run N≥2 blind R1 with tiered evidence-weighted arbitration, lock SHA-256 `spec.md`, then execute (`separate_session` or `in_session_subagent`) and run read-only CLI review. |
| Structured cross-model debate (logic, architecture, or experimental validity) | **R1 Double-Blind → `agent-relay`** | Follow [skills/cross-model-debate/SKILL.md](../cross-model-debate/SKILL.md): isolate Peer R1 via `relay partner resolve <owner_id> --mode debate`, then move substantive conflicts onto an `agent-relay` board seeded with `--worker-session <r1_peer_sid>`, and finish with `--backflow`. |
| Simple, deterministic, one-way, one-shot task | **Direct provider CLI dispatch** | Run the provider CLI directly, **still sharing `relay partner resolve / record-launch / record-finish`** so concurrent runs never corrupt the primary partner session. |
| Homogeneous same-platform parallel subtasks | **Host-native subagents** | Use the host's native subagents; inside an active relay run, use `relay helper` when cross-vendor or worktree-isolated depth-1 delegation is needed. |

---

## 2. 1:1 Long-Lived Partner Binding & Busy/Idle Routing

Bind each host conversation/workspace (`<owner_id>`) 1:1 to a single persistent worker session so verified codebase context carries over across tasks without concurrent session overwrites.

> **HARD SAFETY RED LINE**: **NEVER** pass `--worker-session` or provider `--resume` targeting an interactive IDE or terminal session that the user is actively chatting in. Only resume or fork dedicated partner sessions managed by `agent-relay` / automation (or fork a user-specified snapshot explicitly requested for read-only debate).

### Option A — Automatic Binding (Recommended for Relay Runs)

Pass `--partner <owner_id>` (and optional `--partner-mode relay|debate`) to `relay init`:

```bash
RUN=$(relay init \
  --worker codex --reviewer manual \
  --partner "$OWNER_ID" --partner-mode relay \
  --worktree --repo /path/to/repo \
  --verify-policy ask --verify-cmd "pytest -q" \
  < brief.md)
relay daemon "$RUN" &
```

`relay init --partner` automatically:
1. Calls `partner.resolve_partner` (`new` / `new_with_handoff` / `resume` / `fork` / `provider_no_fork_fallback`).
2. Consumes pending `inherit_handoff` or `pending_backflow` and injects `## Partner Context` into Turn 1's `prompt.md`.
3. Records the launch, backfills Turn 1's `session_id` into `partner_session_id` (main) or `fork_sessions` (fork), and unlocks `active_relay_run` automatically when the board closes (`ACCEPT` or `STOP`).

### Option B — Manual / External Dispatch Integration

Use the `relay partner` CLI directly when coordinating external one-shot dispatches, custom orchestration, or debates:

```bash
# 1. Inspect & resolve before launching
relay partner resolve "$OWNER_ID" --mode relay --provider codex --json
relay partner show "$OWNER_ID" --json

# 2. Record launch (add --consume-backflow when action="resume", --consume-handoff when action="new_with_handoff")
relay partner record-launch "$OWNER_ID" \
  --kind main --provider codex --session-id "$SID" \
  --task-ref "$TASK_REF" --pid "$PID" --status-file "$STATUS_FILE" \
  --consume-backflow

# 3. Record completion (use --kind fork --backflow "..." for side-tracks & debates)
relay partner record-finish "$OWNER_ID" --kind main --session-id "$SID" --task-ref "$TASK_REF"
relay partner record-finish "$OWNER_ID" --kind fork --session-id "$FORK_SID" \
  --backflow "Concise takeaway and artifact path (<=2000 chars)."

# 4. Reset primary binding if corrupted (preserves fork_sessions & pending_backflow)
relay partner reset "$OWNER_ID" [--clear-handoff]

# 5. List safe disposable forks (globally computes `selected_forks - all_primaries`)
relay partner list-forks [--owner "$OWNER_ID"] --json
```

### Busy/Idle Decision Rules

- **Idle (`action="resume"`)**: Resume the primary session and absorb `pending_backflow` (`--consume-backflow`). `pending_backflow` is ONLY surfaced on `action="resume"`.
- **Busy (`busy=true`)**: Triggered by an active worker (`relay_worker_active`), an **open `reviewer`/`user` decision gate (`relay_open_gate`)**, or a live external task (`active_task`). Always read `steer_hint` first:
  - **Same topic / follow-up requirement**: Do NOT fork. Queue non-interrupting guidance with `relay steer "$RUN" "<note>"`, or advance the open gate via `relay post`.
  - **Independent side-track**: Launch an isolated fork (`--fork-session <sid>` or `relay init --partner`), and on completion call `relay partner record-finish "$OWNER_ID" --kind fork --session-id <fork_sid> --backflow "<summary>"`.
- **No-fork provider fallback**: Providers without native fork support (e.g., `gemini`, `generic`, or custom TOML providers with `fork = false`) gracefully resolve to `action="new"` with `reason="provider_no_fork_fallback"` while keeping `busy` and `steer_hint` intact.
- **Lazy cross-session handoff**: When moving to a new host session, summarize the old partner with a lightweight/fast model in **≤4,000 characters** and register a lazy handoff (do NOT eagerly spawn a new partner):
  ```bash
  relay partner prepare-handoff \
    --old-owner "$OLD_OWNER" --new-owner "$NEW_OWNER" \
    --provider codex --handoff-file /path/to/handoff.md \
    --summary "<concise <=4k char summary of verified facts, invariants, and next steps>"
  ```
  The new owner starts lazily with `action="new_with_handoff"` on its first actual task.

---

## 3. Blackboard Protocol & Review Gate Discipline

1. **Incremental reads & optimistic locking**:
   - Read incrementally with `relay show "$RUN" --after <last_rev>` and check the board path when an event is truncated. Use `--full` for complete bodies or `--max-body-chars N` to change the 1,200-character limit. Scripts parsing `show`, panel actions or pipeline execution and review must pass `--json`.
   - Every `relay post` MUST pass `--at <rev>` matching the latest event `seq` (and `--sha <checkpoint_sha>` when locking to a delivery). On `ConflictError` / `409`, re-read incremental events before retrying.
2. **Strict role isolation**:
   - Act ONLY when `state.next` matches your role (except `user`, who may `PAUSE` / `STOP` any active board).
   - **Never fabricate `--as user`**: Only post `--as user` after receiving an explicit, real ruling from the human operator.
3. **Gate transitions & bounded feedback**:
   - Default feedback limit is `--limit 3` cumulative `ANSWER` / `REVISE` turns by `reviewer`. Once `used >= limit`, the next `ANSWER` / `REVISE` automatically converts into `ESCALATE` to `user`. (`ACCEPT` remains allowed at `used == limit`.)

| Situation | Actor posts | Next turn |
| --- | --- | --- |
| Engineering trade-off needing reviewer guidance | `worker`: `NEED_DECISION` (options, evidence, recommendation) | `reviewer` |
| Implementation ready for review | `worker`: `READY_FOR_REVIEW` (captures SHA-locked checkpoint) | `reviewer` |
| Scope, policy, security, or budget change | `worker`: `NEED_DECISION --red` or `BLOCKED`; `reviewer`: `ESCALATE` | `user` |
| Clarification or rework requested | `reviewer`: `ANSWER` or `REVISE` (specific defects + re-verify criteria) | `worker` (or `user` at limit) |
| Delivery meets brief & verification gate | `reviewer` / `user`: `ACCEPT` (locks `workspace.accepted_sha`) | `closed` |
| Human pause / stop | `user`: `PAUSE` / `STOP` | `user` / `closed` |

4. **Pending steering guard**:
   - Reviewers **cannot `ACCEPT`** while `queued` user steering notes exist (`ConflictError`). Send `REVISE` so the worker incorporates them, or let the user clear obsolete notes with `relay steer "$RUN" --clear <ID|all>`.
5. **`uncertain` non-replay discipline**:
   - Never blindly replay a worker attempt or reviewer notification in `uncertain` status. Inspect `$RUN/state.json`, `$RUN/attempts/<id>/stderr.log`, and `events.jsonl` first to avoid duplicate side effects.
6. **Single-turn worker execution**:
   - In automatic runs (`relay daemon`), each worker process consumes **one gate**, posts ONCE (`READY_FOR_REVIEW` / `NEED_DECISION` / `BLOCKED`), and exits immediately.
   - In manual runs, a worker may post and block locally with `relay wait "$RUN" --after <seq> --timeout 600`; never interpret a timeout as approval.

```bash
# Worker posting a delivery:
printf '%s\n' 'Implemented X; unit tests pass. Diff in checkpoint rev_2.' | \
  relay post "$RUN" --as worker --at 1 READY_FOR_REVIEW

# Reviewer inspecting incrementally and responding:
relay show "$RUN" --after 1
printf '%s\n' 'LGTM on locked SHA; edge cases covered.' | \
  relay post "$RUN" --as reviewer --at 2 --sha "$SHA" ACCEPT
```

---

### Worker checklist for Claude Code and compatible CLIs

- On each gate, read the latest revision, partner context and steering. Only act when `next=worker`. Address each delivered note by ID with evidence. Use `NEED_DECISION` for ambiguity, add `--red` for scope, security or budget changes, and report failed commands with `BLOCKED` when stuck.
- Edit only the detached `workspace.worktree_path` or the registered file scope. Keep credentials and binaries out. On a failed verification, inspect its log first and rerun targeted checks after fixing the cause.
- Only the lead may start helpers under the configured policy. Helpers cannot post to the board or delegate further. Wait, inspect each patch, integrate approved edits and test the combined result. Post once as worker at the revision you read, then exit.

## 4. Worktree Isolation, Verification, Helpers & Landing

- **Git worktree isolation**: Initialize code-editing runs with `--worktree --repo /path/to/repo` (commit dirty changes first, or pass `--from-head` to branch from `HEAD`). Both automated and manual workers MUST edit inside `workspace.worktree_path`.
- **Out-of-lock SHA-bound verification**: Pass `--verify-policy ask|auto --verify-cmd "<cmd>"`:
  - `ask`: inspect the checkpoint diff, then run `relay verify approve "$RUN" v-1 --sha "$SHA"` (or `relay verify waive "$RUN" v-1 --sha "$SHA" --reason "..."`).
  - `auto`: trusted local repos only; runs automatically in a detached temp worktree with API secrets stripped. Stale SHA results never satisfy `ACCEPT` for a newer delivery.
- **Depth-1 cross-vendor helpers (`--helper-policy readonly|worktree`)**: Lead worker (`depth=0`) can parallelize subtasks via `relay helper add / status / wait / diff / land / kill`, integrate helper patches, run unified checks, and submit one clean `READY_FOR_REVIEW`. Helpers run at `RELAY_HELPER_DEPTH=1` and cannot spawn sub-helpers or post to the board.
- **Crash-safe landing**: After `ACCEPT`, preview and land strictly `accepted_sha`:
  ```bash
  relay land "$RUN" --dry-run
  relay land "$RUN" --commit-msg "feat: concise summary" --sync-cmd "./scripts/sync.sh" --clean
  # If --sync-cmd fails after commit succeeds, retry sync without re-applying the Git patch:
  relay land "$RUN" --retry-sync --clean
  ```
- **Non-Git fallback**: Use `relay init --worker-cwd /path/to/dir --scope-file rel/path` or `relay register-file "$RUN" rel/path` before editing; declare late-discovered files with `relay checkpoint "$RUN" --unbaselined rel/path`.
- **Zero-token observability & cancellation**:
  - `relay ls` (cross-worktree overlap warnings), `relay status "$RUN"`, `relay tail "$RUN" -f`, `relay serve "$RUN"`.
  - Soft-steer mid-run: `relay steer "$RUN" "<guidance>"` (`--resume` when paused at `user`).
  - Hard-cancel local worker + helper trees: `relay cancel "$RUN" --action PAUSE|STOP` (uses Linux `systemd-run --user --scope` when available, or best-effort `killpg` elsewhere; remote cluster/cloud jobs must be cancelled separately).

---

## 5. Modular Roles, Benchmark Weighting & Panel-to-Pipeline Execution

For complex tasks requiring N≥2 blind design analysts, dynamic benchmark weighting, and decoupled execution + read-only review, use `relay roles`, `relay weights`, `relay panel`, and `relay pipeline` (see [configs/roles.example.toml](../../configs/roles.example.toml) and [configs/benchmarks.example.toml](../../configs/benchmarks.example.toml)):

1. **Capability focus preference (`relay weights`)**:
   - Use the quick-start rules for `ask_focus`. Available categories include `overall` (default), `coding`, `reasoning`, `long_context`, `writing`, `multimodal`, or a comma combination such as `writing,long_context`.
   - `relay weights recommend --profile roles.toml --focus <focus>` computes temperature Softmax weights bounded to `[0.15, 0.80]` (`sum == 1.0`), honestly labels any missing model `unranked` with a conservative fallback, dynamically assigns `authority="lead"` to the top scorer (and `co_analyst` to the rest), and prints ready-to-paste `--override` flags.
   - Refresh benchmark scores anytime via `relay weights update --from-json scores.json --output ~/.agent-relay/benchmarks.toml`.
2. **Declarative role hot-swap (`relay roles show`)**:
   - Override any role field at runtime without editing TOML:
     `--override <role_id>=<provider>:<model>:<effort>:<weight>` or dot attributes (`.dispatch_mode`, `.delegate_model`, `.delegate_effort`, `.delegate_fork_context`, `.partner_slot`, `.authority`, `.sandbox`, `.timeout_sec`).
   - Pass `--worker-effort <low|medium|high|xhigh|max>` on `relay init` (automatically translated per provider: Codex `-c model_reasoning_effort=...`, Claude/DeepSeek/GLM/Kimi `--effort ...`, Gemini recorded `effort_ignored=true`, Generic `RELAY_EFFORT`).
3. **Blind R1 + tiered evidence-weighted arbitration (`relay panel`)**:
   - `relay panel init --brief ... --repo ... --profile roles.toml --focus <focus>` records the weight recommendation in `panel.json`.
   - Collect blind stances (`relay panel submit-r1` for `host`/`manual`, `relay panel run-r1` for CLI analysts in isolated `--slot` forks).
   - `relay panel arbitrate <panel_id>`:
     - **Pure subjective disagreement after required rounds** → highest-weight camp / dynamic Lead wins immediately (`weighted_lead_wins`), preserving minority dissent and risks as a watchlist.
     - **Minority provides verified hard evidence** (`code_line`, `test_output`, `math_proof`, `experiment_metric` with `verified: true` + concrete `ref`) → triggers 1 targeted Round-2 verification (`relay panel challenge-r2 <panel_id>`). Lead may `concede`, `partial_merge`, or `refute_with_evidence` (deadlocks escalate to `relay panel resolve-escalation`).
   - `relay panel lock-spec <panel_id>` writes immutable `spec.json` + `spec.md` with SHA-256 `spec_digest` and backflows summaries to analyst slots.
4. **Dual execution modes & automated read-only CLI Reviewer (`relay pipeline`)**:
   - **`separate_session` (default)**: runs the Executor in its own partner slot and Git worktree (`relay pipeline execute <panel_id>`), followed by an independent read-only CLI Reviewer (`relay pipeline review <panel_id> --auto-approve-verify --auto-land`) with bounded `REVISE` loops, strict pending-steering & verification gate guards, SHA-locked `ACCEPT --sha`, and `relay land --clean`.
   - **`in_session_subagent`**: hot-swap with `--override execution.worker.dispatch_mode=in_session_subagent --override execution.worker.delegate_model=<model> --override execution.worker.delegate_effort=<effort> --override execution.worker.partner_slot=analysis.lead`. Reuses the bound lead session via `--worker-session`, instructs native subagent delegation with in-place review, and audits `events.jsonl` + Codex child rollout metadata (`relay pipeline audit-delegation <panel_id>`).
   - Use `relay pipeline attach <panel_id>` to reattach after a timeout without recreating the run, and `relay partner ... --slot <slot>` (or `prepare-handoff --all-slots`) to manage per-role partner slots.
