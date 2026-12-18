# `agent-relay` Workflows & Partner Binding Guide

This guide explains how to choose the right multi-agent collaboration mode, how the 1:1 long-lived partner binding state machine (`relay partner`) prevents session collisions, and how to run the four most common end-to-end workflows from the CLI.

---

## 1. Mode Selection Matrix

| Dimension | `agent-relay` (Default) | Cross-Model Debate → `agent-relay` | Direct One-Shot CLI Dispatch | Host-Native Subagents / `relay helper` |
| --- | --- | --- | --- | --- |
| **Best for** | Collaborative analysis, joint debugging, iterative implementation + review, automated test/lint verification | High-stakes logic, design, or methodology disagreements requiring unbiased initial takes | Simple, deterministic, fire-and-forget tasks with no back-and-forth review | Fan-out read-only exploration or parallel independent subtasks |
| **Default trigger** | Default whenever two heterogeneous agents need shared state, review gates, or worktree isolation | Default when two models should judge independently first (`R1` double-blind), then converge on conflicts | Only when no review loop, steering, or checkpointing is needed | Same-platform parallel tasks (host subagent), or cross-vendor / worktree-isolated depth-1 delegation inside a relay (`relay helper`) |
| **State & locking** | Ordered file board (`state.json`) with `--at <rev>` optimistic lock | Debate directory (`topic.md`, `STATE.md`, `*_r1.md`, `report.md`) + `agent-relay` board on conflict | External task directory + `status_file` / PID | Host memory (native) or `state.json` `helpers` map (`relay helper`, depth ≤ 1) |
| **1:1 Partner integration** | Built-in via `relay init --partner <owner_id>` (auto resolve, backfill, unlock) | `relay partner resolve <owner_id> --mode debate` (always forks for blind R1) + `record-finish --kind fork --backflow` | Manual `relay partner resolve --mode dispatch` + `record-launch` + `record-finish` | N/A (ephemeral workers) |
| **Code isolation & verification** | Optional `--worktree`, SHA-locked checkpoints, `--verify-policy ask\|auto`, crash-safe `relay land` | Read-only during debate; implementation after ruling moves to normal `agent-relay --worktree` | Provider sandbox only | `relay helper --workspace inherit\|worktree` (lead worker integrates via `helper diff/land`) |
| **Zero-token observability** | `relay status`, `relay tail -f`, `relay serve`, Antigravity `relay-panel` | Same once conflict convergence opens an `agent-relay` board | Task logs / `STATUS` file only | Host UI or `relay helper status` / `relay serve` |
| **Mid-run steering** | `relay steer "$RUN" "<note>"` (non-interrupting; blocks premature `ACCEPT`) | Supported during `agent-relay` convergence phase | None (must cancel and re-dispatch) | Host-specific or `relay helper kill` |

---

## 2. 1:1 Partner Binding State Machine (`relay partner`)

Each host session or workspace (`<owner_id>`) binds 1:1 to a single long-lived primary worker session (`partner_session_id`) stored at `<partner_root>/partners/<safe_owner_id>.json`.

### Resolution State Machine (`relay partner resolve <owner_id>`)

| Current Partner State | `--mode` | Provider Capabilities | Resolved `action` | `reason` | `busy` | `steer_hint` | `pending_backflow` | `inherit_handoff` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| No `partner_session_id`, no handoff | any | any | `new` | `no_partner_session` | `false` | `null` | `[]` | `null` |
| No `partner_session_id`, pending `inherit_handoff` | any | any | `new_with_handoff` | `lazy_handoff_pending` | `false` | `null` | `[]` | populated |
| Has `partner_session_id` | any | `resume=false` (e.g. `generic`) | `new` | `provider_no_resume` | live state | if busy | `[]` | `null` |
| Has `partner_session_id` | `debate` | `resume=true, fork=true` | `fork` | `debate_isolated_r1` | live state | if busy | `[]` | `null` |
| Has `partner_session_id` | `debate` | `resume=true, fork=false` (e.g. `gemini`) | `new` | `provider_no_fork_fallback` | live state | if busy | `[]` | `null` |
| Busy: active worker attempt or `next=="worker"` | `relay` / `dispatch` / `handoff` | `resume=true, fork=true` | `fork` | `relay_worker_active` | `true` | `relay steer <run> '...'` | `[]` | `null` |
| Busy: open board at `reviewer` or `user` gate | `relay` / `dispatch` / `handoff` | `resume=true, fork=true` | `fork` | `relay_open_gate` | `true` | `relay post` / `relay steer` / fork | `[]` | `null` |
| Busy: live external task (`active_task`) | `relay` / `dispatch` / `handoff` | `resume=true, fork=true` | `fork` | `active_task` | `true` | use a forked session | `[]` | `null` |
| Busy (any of the 3 causes above) | `relay` / `dispatch` / `handoff` | `resume=true, fork=false` (e.g. `gemini`) | `new` | `provider_no_fork_fallback` | `true` | populated | `[]` | `null` |
| Idle (`active_relay_run` closed/none, `active_task` done/none) | `relay` / `dispatch` / `handoff` | `resume=true` | `resume` | `partner_idle` | `false` | `null` | **populated** | `null` |

### Core Design Invariants

1. **`relay_open_gate` anti-interleaving**: A primary partner stays `busy=True` even when the worker process has exited and the board is waiting at the `reviewer` or `user` gate. This prevents a second unrelated task from resuming the primary session mid-review and interleaving conflicting context. The lock releases automatically when the board closes (`ACCEPT` or `STOP`).
2. **Actionable `steer_hint`**: Whenever `busy=True`, inspect `steer_hint` before spawning anything:
   - Adding requirements or corrections to the **same task** → use `relay steer "$RUN" "<note>"` (or advance the open gate via `relay post`).
   - Starting an **independent side-track** → follow `action="fork"` (or `new` fallback) so the primary stays untouched.
3. **`pending_backflow` surfaces ONLY on `resume`**: Fork summaries (`record-finish --kind fork --backflow "..."`, capped at 50 notes × 2,000 chars) are deliberately suppressed during `fork`, `debate`, `new`, and `new_with_handoff` resolutions. Only when the primary partner next becomes idle and resolves `action="resume"` are they exposed (and cleared via `--consume-backflow`, or automatically injected into Turn 1 `## Partner Context` by `relay init --partner`).
4. **Global `forks - all_primaries` safety**: `relay partner list-forks [--owner OWNER]` ALWAYS subtracts the set of `partner_session_id` across **every** owner record in the store. Even if a fork session was later promoted to become another owner's primary session, it can never be flagged as disposable.
5. **Lazy cross-session handoff (`prepare-handoff`)**: When rolling over from an old host conversation (`--old-owner`) to a new one (`--new-owner`), summarize the old partner's state in ≤4,000 characters (preferably using a fast/lightweight model) and attach it via `prepare-handoff`. No new worker process is spawned up front; `new_owner` stays idle with `partner_session_id=null` until a real task arrives and triggers `action="new_with_handoff"`.
6. **Provider capability fallback**: Providers without native fork support (such as `gemini`, `generic`, or custom TOML profiles with `fork = false`) degrade gracefully to `action="new"` (`provider_no_fork_fallback`) rather than crashing the workflow.
7. **Hard safety red line**: NEVER pass `--worker-session` or provider `--resume` pointing at an interactive IDE or terminal session that the user is actively typing in.

---

## 3. Four Core End-to-End CLI Workflows

### Workflow 1: Long-Lived Collaborative Debugging & Verified Landing (`--partner` + `--worktree`)

Best for everyday bug fixing, feature work, or iterative refactoring where the worker preserves verified context across consecutive tasks.

```bash
OWNER="chat-session-01"
REPO="/path/to/your/repo"

# 1. Initialize board with automatic 1:1 partner binding, isolated Git worktree,
#    and ask-gated verification on each delivery SHA
RUN=$(relay init \
  --worker codex --reviewer manual \
  --partner "$OWNER" \
  --worktree --repo "$REPO" \
  --verify-policy ask --verify-cmd "pytest -q" \
  --limit 3 \
  <<< "Diagnose flaky retry timeout in client.py, fix root cause, and add regression test.")

# 2. Run the daemon in the background and observe at zero token cost
relay daemon "$RUN" &
relay tail "$RUN" -f

# 3. Inspect delivery incrementally when next == reviewer
# Read the summary first. Use --full to expand bodies or --json for scripts.
relay show "$RUN" --after 1
relay status "$RUN"

# 4. Run out-of-lock SHA-bound verification after inspecting the diff
SHA=$(relay status "$RUN" --json | python3 -c "import json,sys; print(json.load(sys.stdin)['locked_sha'])")
relay verify approve "$RUN" v-1 --sha "$SHA"

# 5. Request rework if needed, or ACCEPT (which locks accepted_sha and unlocks the partner)
printf '%s\n' 'Tests pass on locked SHA; edge cases verified.' | \
  relay post "$RUN" --as reviewer --at 2 --sha "$SHA" ACCEPT

# 6. Preview and land ONLY the accepted SHA back onto the target branch, then clean up
relay land "$RUN" --dry-run
relay land "$RUN" --commit-msg "fix: resolve retry timeout race" \
  --sync-cmd "./scripts/sync.sh" --clean
```

If `--sync-cmd` fails after the Git commit already succeeded, recover without re-applying the patch:

```bash
relay land "$RUN" --retry-sync --clean
```

---

### Workflow 2: Busy Partner — Same-Topic Soft-Steering vs Independent Parallel Fork + Backflow

Suppose `RUN` from Workflow 1 is still active (either the worker is running or waiting at the `reviewer` gate).

```bash
# Check partner state first
relay partner resolve "$OWNER" --mode relay --provider codex --json
# -> {"busy": true, "busy_reason": "relay_worker_active" | "relay_open_gate",
#     "action": "fork", "fork_from_session": "<primary_sid>", "steer_hint": "..."}
```

- **Case A — Follow-up on the SAME task** (follow `steer_hint`, do NOT fork):

```bash
relay steer "$RUN" "Also cover HTTP 429 exponential backoff and preserve existing log format."
# Delivered automatically on the worker's next turn; blocks reviewer ACCEPT until addressed.
```

- **Case B — Independent side-track** (fork automatically via `--partner`, then backflow conclusions):

```bash
SIDE_RUN=$(relay init \
  --worker codex --reviewer manual \
  --partner "$OWNER" \
  --worktree --repo "$REPO" \
  <<< "Audit whether cache.py leaks file descriptors under concurrent reload (read-only analysis + patch).")
relay daemon "$SIDE_RUN"

# After SIDE_RUN closes (ACCEPT/STOP), read its child session ID and record a concise backflow note:
FORK_SID=$(relay status "$SIDE_RUN" --json | python3 -c "import json,sys; print(json.load(sys.stdin)['session_id'])")
relay partner record-finish "$OWNER" \
  --kind fork \
  --session-id "$FORK_SID" \
  --relay-run "$SIDE_RUN" \
  --backflow "Confirmed FD leak in cache.py:142; fixed via context manager in side run."

# Later, once the original main RUN is closed, the next `relay init --partner "$OWNER"`
# automatically resumes the primary session and injects the backflow summary into Turn 1!
```

---

### Workflow 3: Cross-Model Structured Debate (R1 Double-Blind → `agent-relay` Convergence → Backflow)

Best when two models (e.g., Host = Claude/Antigravity, Peer = Codex/DeepSeek) need unbiased initial positions before debating concrete evidence. See [skills/cross-model-debate/SKILL.md](../skills/cross-model-debate/SKILL.md) for full templates.

```bash
OWNER="chat-session-01"
DEBATE_DIR="/path/to/debates/debate_cache_design_20261211"
mkdir -p "$DEBATE_DIR"

# 1. Host writes topic.md AND finishes host_r1.md BEFORE invoking Peer R1 (true double-blind).

# 2. Resolve isolated Peer R1 mode (ALWAYS forks if supported, never dirties primary partner)
relay partner resolve "$OWNER" --mode debate --provider codex --json
# -> action="fork", fork_from_session="<primary_sid>"  (or action="new" if no primary / no fork)

# 3. Run Peer R1 read-only in the isolated fork (example with Codex CLI) and capture <r1_peer_sid>:
#    codex exec fork -c 'sandbox_mode="read-only"' --json -o "$DEBATE_DIR/peer_r1.md" \
#      "<primary_sid>" "$(cat "$DEBATE_DIR/topic.md")" > "$DEBATE_DIR/peer_r1.jsonl"
#    Record <r1_peer_sid> in $DEBATE_DIR/STATE.md and register the fork:
relay partner record-launch "$OWNER" --kind fork --provider codex --session-id "<r1_peer_sid>"

# 4. If host_r1.md and peer_r1.md disagree on key propositions, open a read-only
#    agent-relay convergence board seeded directly with <r1_peer_sid>:
CONV_RUN=$(relay init \
  --worker codex --reviewer manual \
  --worker-session "<r1_peer_sid>" \
  --sandbox safe \
  --worker-cwd "/path/to/your/repo" \
  --limit 3 \
  < "$DEBATE_DIR/convergence_brief.md")
relay daemon "$CONV_RUN" &

# 5. Exchange incremental evidence via `relay show "$CONV_RUN" --after <rev>` and `relay post`.
#    After report.md is written and the board closes, backflow the ruling to the primary partner:
relay partner record-finish "$OWNER" \
  --kind fork \
  --session-id "<r1_peer_sid>" \
  --relay-run "$CONV_RUN" \
  --backflow "Debate cache_design: agreed on P1 (atomic rename); P2 deferred pending benchmark. Report: $DEBATE_DIR/report.md"
```

---

### Workflow 4: Lazy Cross-Session Handoff + Multi-Vendor Helpers + Fork Hygiene

Best when moving from an older long-running conversation to a fresh host conversation and parallelizing implementation across multiple providers.

```bash
# 1. Prepare lazy handoff (summarize old partner in <=4k chars with a fast model; no eager spawn)
relay partner prepare-handoff \
  --old-owner "chat-session-01" \
  --new-owner "chat-session-02" \
  --provider codex \
  --handoff-file "/path/to/handoffs/session_01_to_02.md" \
  --summary "Verified invariants: atomic lock protocol, schema v2. Next: add CLI export command."

# 2. When chat-session-02 actually starts work, enable cross-vendor depth-1 helpers
RUN=$(relay init \
  --worker codex --reviewer manual \
  --partner "chat-session-02" \
  --worktree --repo "/path/to/your/repo" \
  --helper-policy worktree --max-helpers-concurrent 3 --max-helpers-total 6 \
  --verify-policy ask --verify-cmd "pytest -q" \
  <<< "Implement CLI export subcommand; delegate schema review and unit test authoring to helpers.")
relay daemon "$RUN" &

# Inside the Turn 1 worker (depth=0), the lead worker can delegate to heterogeneous helpers:
#   relay helper add "$RUN" --name audit --provider claude --workspace inherit --brief "Review edge cases..."
#   relay helper add "$RUN" --name tests --provider deepseek --workspace worktree --brief "Write pytest suite..."
#   relay helper wait "$RUN"
#   relay helper diff "$RUN" tests
#   relay helper land "$RUN" tests
#   # Then run local checks and post ONE unified READY_FOR_REVIEW.

# 3. Periodic fork hygiene (strictly excludes every owner's active primary session across all slots):
relay partner list-forks --json
```

---

### Workflow 5: Modular Roles, Capability-Weighted Panel & Dual-Mode Pipeline (`roles` / `weights` / `panel` / `pipeline`)

Best for complex architecture or multi-file tasks where N≥2 models should analyze blind first, dynamically shift authority by task capability focus, lock an immutable SHA-256 specification, and execute with either cross-vendor review or audited in-session subagent delegation.

```bash
OWNER="chat-session-03"
REPO="/path/to/your/repo"

# 1. Inspect available capability focus categories & preview dynamic Lead switching
relay weights categories
relay weights recommend --profile configs/roles.example.toml --focus coding
relay weights recommend --profile configs/roles.example.toml --focus writing,long_context

# Optional: preview hot-swapped roles with dynamic focus weights
relay roles show --profile configs/roles.example.toml \
  --override analysis.challenger=gemini:gemini-2.5-pro:high \
  --focus long_context

# 2. Initialize panel with automatic benchmark weighting (recorded in panel.json)
PANEL=$(relay panel init --json \
  --brief "Design and implement incremental cache compaction with rollback safety." \
  --repo "$REPO" --owner "$OWNER" \
  --profile configs/roles.example.toml --focus coding \
  --verify-cmd "pytest -q" | python3 -c "import json,sys; print(json.load(sys.stdin)['panel_id'])")

# 3. Blind R1: submit Host stance + run CLI analysts in parallel isolated partner slots
relay panel submit-r1 "$PANEL" --role analysis.host --file host_r1.json
relay panel run-r1 "$PANEL"

# 4. Tiered evidence-weighted arbitration
#    - Subjective divergence -> weighted Lead wins immediately (minority dissent preserved).
#    - Verified hard evidence from minority -> triggers 1 targeted R2 challenge (`challenge-r2`).
relay panel arbitrate "$PANEL"
# If status == "r2_challenge_required":
#   relay panel challenge-r2 "$PANEL"
# If status == "escalate_to_user":
#   relay panel resolve-escalation "$PANEL" --choice lead --note "Keep atomic rename invariant"

# 5. Lock immutable spec.json / spec.md (SHA-256 spec_digest) and backflow to analyst slots
relay panel lock-spec "$PANEL"

# 6A. Execute in `separate_session` mode (default) + automated read-only CLI Reviewer
relay pipeline execute "$PANEL"
relay pipeline review "$PANEL" --auto-approve-verify --auto-land

# 6B. OR hot-swap to `in_session_subagent` mode (reuse bound lead session + audit native subagents)
relay pipeline execute "$PANEL" \
  --override execution.worker.dispatch_mode=in_session_subagent \
  --override execution.worker.delegate_model=gpt-5-codex \
  --override execution.worker.delegate_effort=xhigh \
  --override execution.worker.delegate_fork_context=false \
  --override execution.worker.partner_slot=analysis.lead
relay pipeline audit-delegation "$PANEL"

# Reattach after timeout without recreating the run, or hand off all partner slots lazily:
relay pipeline attach "$PANEL" --timeout 1200
relay partner prepare-handoff --old-owner "$OWNER" --new-owner "chat-session-04" --all-slots \
  --summary "Compaction spec locked and landed."
```
