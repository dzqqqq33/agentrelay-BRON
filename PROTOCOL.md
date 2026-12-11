# `agent-relay` Authoritative Protocol

Single-host, single-account, file-backed relay protocol for cooperating local CLI coding agents (`state.json` is the single source of truth; `board.md` is a human-readable projection).

## 1. Roles & Turn Ownership

- A board has two primary responsibilities (`worker` and `reviewer`), plus `user` (the human operator).
- Each role carries its own provider, model, optional session ID, and capabilities under `participants[role]`.
- Only the role named in `next` may advance the board (except `user`, who may `PAUSE` or `STOP` any active board).
- Every `post` MUST include `--at <revision>` matching the latest event sequence number; stale writes are rejected (`ConflictError` / HTTP `409`).
- Only record `--as user` when an actual human ruling has been received; agents MUST NOT fabricate user approval or post under another participant's role.
- Never blindly replay an attempt or reviewer notification in `uncertain` status; inspect `state.json`, `attempts/<id>/`, `stderr.log`, and `events.jsonl` before deciding whether to resume or escalate.

| Situation | Actor posts | Next turn |
| --- | --- | --- |
| Engineering ambiguity needing feedback | `worker`: `NEED_DECISION` | `reviewer` |
| Delivery ready for review | `worker`: `READY_FOR_REVIEW` (captures SHA-locked checkpoint) | `reviewer` |
| Scope, policy, or budget escalation | `worker`: `NEED_DECISION --red` or `BLOCKED` | `user` |
| Clarification or rework requested | `reviewer`: `ANSWER` or `REVISE` (bounded by `limit`, default `3`) | `worker` (or `user` via automatic `ESCALATE` if `used >= limit`) |
| Delivery accepted | `reviewer` / `user`: `ACCEPT` (locks `accepted_sha` to reviewed delivery) | `closed` |
| Human pause / terminate | `user`: `PAUSE` / `STOP` | `user` / `closed` |

## 2. SHA-Locked Delivery, Verification & Landing

1. `READY_FOR_REVIEW` creates an immutable Git checkpoint (`checkpoint_sha`) and records it on the delivery event.
2. When `--verify-policy` is `ask` or `auto`, an out-of-lock verification request (`verify_id`) is bound to that exact `checkpoint_sha`.
   - `ask`: requires explicit operator approval (`relay verify approve` or web UI) before running.
   - `auto`: runs pre-authorized `--verify-cmd` automatically in an isolated detached worktree with model API keys stripped. Clear `test_failed` outcomes on the current delivery trigger bounded automatic `REVISE`; `env_error`, `timeout`, or `unknown` escalate to `user`.
   - Stale SHA results are archived and can NEVER satisfy `ACCEPT` for a newer delivery.
3. `ACCEPT` locks `workspace.accepted_sha` to the reviewed `READY_FOR_REVIEW` SHA (ignoring any manual checkpoints created later).
4. `relay land` applies ONLY `accepted_sha` back to the target branch, persists `land_intent` before committing, marks `merged` immediately after `git commit`, and tracks optional `--sync-cmd` separately (`--retry-sync`).

## 3. Non-Interrupting Soft-Steering

- `relay steer <RUN> "<guidance>"` queues a note (`status: queued`) without killing the active worker.
- On the next worker launch, queued notes are injected into `prompt.md` (`status: injected`); once the worker posts its next request, they transition to `addressed`.
- A reviewer cannot `ACCEPT` while unaddressed `queued` steering notes remain (`ConflictError` / HTTP `409`); the reviewer must send `REVISE` so the worker incorporates them, or the user must clear obsolete notes via `relay steer <RUN> --clear <ID|all>`.

## 4. Depth-1 Subagent Helpers (`relay helper`)

- Governed by `--helper-policy off | readonly | worktree`, `--max-helpers-concurrent`, `--max-helpers-total`, and `--helper-timeout`.
- Only the main board worker (`depth=0`) may spawn helpers; helpers run at `RELAY_HELPER_DEPTH=1` and cannot spawn sub-helpers or post directly to the main board.
- Helpers support `--workspace inherit` (read-only shared workspace) or `--workspace worktree` (isolated child worktree snapshotted from the parent worktree's current state).
- The parent worker waits (`relay helper wait`), inspects diffs (`relay helper diff`), lands approved helper patches (`relay helper land`), runs integrated checks, and remains the single accountable author of `READY_FOR_REVIEW`.
- Pausing/cancelling the parent run cascades to running helpers and blocks late helper landings.

## 5. Session Seeding & Native Forking Invariants

`agent-relay` supports seeding Turn 1 of a run from an existing provider session (`--worker-session <SID>`) or an isolated child fork (`--fork-session <SID>`), either explicitly or automatically via `--partner <OWNER_ID>`.

- **CLI validation & mutual exclusion**:
  - `--worker-session` and `--fork-session` are mutually exclusive.
  - Session IDs MUST be non-empty strings containing no whitespace or control characters and MUST NOT start with `-`.
  - `relay init` fast-fails if the chosen worker provider lacks `capabilities.resume` (for `--worker-session`) or `capabilities.fork` (for `--fork-session`).
  - Managed provider session flags (`--resume`, `--fork`, `--fork-session`, `--ephemeral`, `--last`, `--all`) are rejected in `--worker-arg`.
- **Participant session state (`participants.worker`)**:
  - `session_id`: active provider session ID for Turn 2+ resume (mirrored to top-level `state.session_id` when set).
  - `fork_from_session`: pending parent session ID to fork on Turn 1 only (`None` after Turn 1 completes or fails).
  - `forked_from_session`: immutable provenance recording which parent session a forked run branched from.
  - `session_origin`: provenance tag (`relay_new` | `partner_resume` | `partner_fork`).
  - `last_failed_fork_from`: recorded if Turn 1 fork fails, for post-mortem audit.
- **Turn 1 fork promotion & parent-pollution guard**:
  - Turn 1 runs in `session_mode="fork"` (e.g., `codex exec fork ... <parent_sid>` or `claude ... --resume <parent_sid> --fork-session`).
  - During reconciliation, the runtime verifies that the provider emitted a valid child `session_id` AND that **`new_sid != fork_from`** (rejecting in-place parent session reuse).
  - On success, the runtime sets `session_id = new_sid`, moves `fork_from_session` into `forked_from_session`, clears `fork_from_session = None`, sets `session_origin = "partner_fork"`, and runs Turn 2+ strictly in `session_mode="resume"` on `new_sid` (never re-forking).
- **Turn 1 fork failure cleanup**:
  - If a fork attempt fails to start, exits non-zero, returns a provider stream error, fails the `new_sid != fork_from` check, is cancelled, or reconciles as `uncertain`, the runtime records `last_failed_fork_from = fork_from`, clears `fork_from_session = None` and `session_id = None` (including top-level `state.session_id`), and escalates to `user`. This prevents silent fork loops and parent session pollution.
- **Resume identity guard**:
  - In `session_mode="resume"`, if the provider returns a missing or conflicting `session_id != expected`, the runtime clears `session_id` and escalates to `user`.
- **Turn 1 partner context injection**:
  - When initialized with `--partner`, Turn 1's `prompt.md` includes a `## Partner Context` block carrying any pending `inherit_handoff` summary and/or `backflow_notes` resolved for that launch.

## 6. 1:1 Partner Binding Invariants (`relay partner`)

`relay partner` provides a provider-agnostic, file-backed 1:1 binding registry linking an `owner_id` (e.g., a host chat/conversation or workspace thread) to one long-lived primary worker session, while preventing concurrent overwrites and isolating debates or side-tracks into forks.

- **Safe storage & locking**:
  - Records live under `<partner_root>/partners/<safe_owner_id>.json` (`<sanitized_prefix>_<sha256[:12]>` to prevent path traversal and punctuation collisions), serialized with per-owner `flock` and atomic writes.
  - Root resolves from `--root`, `RELAY_PARTNER_ROOT`, `RELAY_HOME`, or the parent of `RELAY_ROOT` (default `~/.agent-relay`).
- **Live busy detection & anti-interleaving**:
  - Every `show` and `resolve` refreshes liveness before deciding:
    - `active_relay_run` keeps the owner `busy=True` until the board reaches `next == "closed"` — distinguishing `relay_worker_active` (worker attempt claimed/running or `next == "worker"`) from `relay_open_gate` (board waiting at `reviewer` or `user` gate). Holding `busy=True` across open gates prevents unrelated runs from interleaving into a primary session mid-review.
    - `active_task` (for external CLI dispatches) stays `busy=True` while its `status_file` is non-terminal and its `pid` is alive (or within a 30s startup grace period when no `pid` is given). A terminal `status_file` automatically unlocks `active_task` and backfills `partner_session_id` if unset.
  - Every busy response provides a `steer_hint` directing same-topic updates to `relay steer` or `relay post`, while independent side-tracks branch via fork.
- **Deterministic resolution order (`relay partner resolve`)**:
  1. No `partner_session_id`: `new_with_handoff` (if `inherit_handoff` is pending) else `new` (`no_partner_session`).
  2. Provider lacks `capabilities.resume`: `new` (`provider_no_resume`).
  3. `--mode debate`: `fork` (`debate_isolated_r1`) if `capabilities.fork`, else graceful fallback `new` (`provider_no_fork_fallback`).
  4. `busy == True`: `fork` (`relay_worker_active` | `relay_open_gate` | `active_task`) if `capabilities.fork`, else graceful fallback `new` (`provider_no_fork_fallback`).
  5. Idle: `resume` (`partner_idle`) — the **only** action that surfaces `pending_backflow`.
- **Lifecycle sync, backflow & lazy handoff**:
  - `relay init --partner <owner_id>` automatically resolves, records launch (consuming `inherit_handoff` / `pending_backflow` when used), backfills Turn 1's `session_id` into `partner_session_id` (main) or `fork_sessions` (fork), and unlocks `active_relay_run` outside the board lock when the run closes (`ACCEPT` or `STOP`).
  - `record-finish --kind main` clears `active_relay_run` or `active_task` only when the supplied ref matches (or `--clear-active` is passed).
  - `record-finish --kind fork --backflow "<text>"` appends bounded summaries (≤2,000 chars, capped at 50 notes) to `pending_backflow`, absorbed on the next idle `resume`.
  - `prepare-handoff --old-owner <old> --new-owner <new>` stores `inherit_handoff` (summary ≤4,000 chars) on `<new>` with `partner_session_id = None` so the new partner starts lazily on demand.
  - `reset` clears `partner_session_id` (preserving it in `previous_partner_session_id`) and active locks, while preserving `fork_sessions` and `pending_backflow`.
- **Global disposable-fork protection**:
  - `partner_session_id` is never inserted into `fork_sessions` (and is removed from `fork_sessions` if promoted to primary).
  - `relay partner list-forks [--owner OWNER]` ALWAYS computes `selected_forks - all_primaries` across **every** owner record in the store, so a session serving as any owner's primary can never be returned as disposable.
- **Interactive session safety rule**:
  - Automation MUST NEVER target a user's actively interactive IDE/terminal session with `--worker-session` or provider `--resume`.

## 7. Trust & Security Boundary

- Designed for a single trusted local machine / local user account.
- Model API secrets are injected ONLY into the target provider subprocess environment and never persisted in `state.json`, `argv`, or logs.
- Verification commands run in a sanitized environment with all `*_API_KEY` / `*_TOKEN` / `*_SECRET` variables stripped.
- `relay serve` binds strictly to `127.0.0.1`, enforces `Host` + same-origin `Origin` + one-time bootstrap token exchange, and returns `409 Conflict` on stale gate/SHA writes.
