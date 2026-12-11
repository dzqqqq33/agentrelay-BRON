---
name: agent-relay
description: Standard Coordinator + Worker skill for heterogeneous local CLI coding agents sharing an ordered file-backed blackboard, 1:1 long-lived partner bindings, Git-worktree checkpoints, depth-1 helpers, verification gates, and soft-steering.
---

# `agent-relay` — Coordinator & Worker Skill

Authoritative protocol specification: [PROTOCOL.md](../../PROTOCOL.md). End-to-end workflow recipes & state machine: [docs/workflows.md](../../docs/workflows.md).

Use `agent-relay` whenever heterogeneous local CLI agents (Codex CLI, Claude Code, DeepSeek, GLM, Kimi, Gemini CLI, or custom CLIs) cooperate on the same task with explicit turn ownership, evidence-backed review gates, or isolated Git worktrees.

---

## 1. Default Routing Decision Table

Choose the collaboration mode before launching a worker:

| Task Type | Default Mode | Action |
| --- | --- | --- |
| Collaborative analysis, joint debugging, build-and-review loops, automated verification | **`agent-relay` (direct default)** | Create a dedicated board with `relay init` (use `--partner <owner_id>` when maintaining a 1:1 long-lived partner). |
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
   - Read incrementally with `relay show "$RUN" --after <last_rev>` (or inspect `$RUN/state.json` / `$RUN/board.md`).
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
