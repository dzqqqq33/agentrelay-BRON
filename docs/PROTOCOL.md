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

### State and locking

| State | Writer and lock | What readers see |
| --- | --- | --- |
| Run | `store.py` holds the run's board lock during a transition and replaces files atomically. | `state.json` determines the gate. `board.md` renders it for humans. |
| Panel | `panel.py` serializes submissions, arbitration, moderator actions and spec locking with the panel lock. | `panel_io.py` checks paths and bounds artifact reads. Execution verifies the locked spec digest. |
| Partner | `partner.py` locks an owner and slot for each transaction. Handoff takes both slot locks in owner order. | The main session, forks, pending notes and delivery receipts stay together in the slot record. |
| Landing | `checkpoint.py` holds an exclusive lock on the target repository directory. | Candidate tests can release the board lock while the repository lock remains held. A second landing on that target fails immediately. |

`observe.py` reads one board version for each run snapshot. The CLI and `server.py` use that snapshot for run lists and status. The Antigravity side pane calls the CLI and consumes the same JSON. Recent stream events, stderr, patches and log previews have separate limits. The detail view retains the full board events. Use the artifact paths for complete logs and patches.

`runtime.py` records a launch under the board lock, waits outside it and reconciles the receipt. Before signaling a process group it checks the recorded process identity. `verification.py` runs trusted commands in a separate session and bounds and redacts the output.

### Write retries and cancellation

For post, steering, cancellation and verification operations, the run stores a SHA-256 digest of the operation and parameters serialized as sorted, compact UTF-8 JSON. While the receipt is retained, the same `request_id` and arguments replay the result before gate checks. Changed arguments return `IDEMPOTENCY_CONFLICT`. A pending receipt returns `REQUEST_IN_PROGRESS`. Inspect state before retrying. Completed receipts are bounded to 100 per run.

The dashboard sends `expected_revision`, `expected_attempt_id` and a stable request ID to `/api/pause`. A changed gate or mismatched active attempt gives HTTP 409 before any transition. Web pause and stop control dispatch only. For process cancellation, scope queries distinguish `active`, `inactive` and `unknown`. A failed systemd query leaves termination unconfirmed. Inspect the reason and process identity before further action.

## 2. SHA-Locked Delivery, Verification & Landing

1. `READY_FOR_REVIEW` creates an immutable Git checkpoint (`checkpoint_sha`) and records it on the delivery event.
2. When `--verify-policy` is `ask` or `auto`, an out-of-lock verification request (`verify_id`) is bound to that exact `checkpoint_sha`.
   - `ask`: requires explicit operator approval (`relay verify approve` or web UI) before running.
   - `auto`: runs pre-authorized `--verify-cmd` automatically in an isolated detached worktree with model API keys stripped. Clear `test_failed` outcomes on the current delivery trigger bounded automatic `REVISE`; `env_error`, `timeout`, or `unknown` escalate to `user`.
   - Stale SHA results are archived and can NEVER satisfy `ACCEPT` for a newer delivery.
3. `ACCEPT` locks `workspace.accepted_sha` to the reviewed `READY_FOR_REVIEW` SHA (ignoring any manual checkpoints created later).
4. `relay land` applies only the binary diff from `base_commit` to `accepted_sha`. A clean target branch at the base, or policy `off` without a command override, uses the fast path. All Git landings take a nonblocking exclusive lock on the target worktree. The fast path records the expected parent and tree in `land_intent` before applying changes. It checks the staged tree or the actual HEAD, parent and tree after commit. Mismatches preserve the intent for manual inspection. `--dry-run` checks applicability without testing or landing.
5. On a moved target, `auto` runs the configured command. For `ask`, review the target changes and explicitly pass `--approve-reverify`. Delivery approval or waiver grants no candidate permission, including during pipeline auto-land. `land --verify-cmd CMD` authorizes and overrides the candidate command under any policy. A human can explicitly waive with `--skip-reverify` and optionally `--skip-reverify-reason TEXT`. The waiver is recorded as `candidate_waived` in the runtime log.
6. The CLI stages the patch in a temporary detached worktree at `target_head` and records the index tree before running the command outside the board lock. Commands use shell-style argument splitting without a shell, with model credentials and Git overrides stripped. Use trusted code and keep secrets out of commands and output. A worktree shares the Git repository and provides no process sandbox. The legacy Python API with caller-supplied state leaves lock ownership with the caller.
7. Each `candidate_verifications` attempt records its ID, branch, target head, base and accepted commits, `candidate_tree_sha`, command, configuration digest, timeout, outcome, exit code and log path. Only a pass with unchanged tracked files, index and candidate HEAD qualifies. Generated untracked files are discarded. Failure leaves delivery verification and acceptance intact. Retry `land` for a fresh attempt after correcting the problem.
8. Landing rechecks acceptance, workspace, target branch, HEAD and cleanliness. Verified commits use `git commit-tree` with the operator's identity and a prepared `git update-ref --stdin` transaction conditional on the expected HEAD. This path bypasses Git hooks and ordinary commit signing. Include required checks in the verification command. Git must support transaction commands. The index must match the candidate tree before publication. Without `--commit-msg`, changes stay staged.
9. `workspace.land_intent` precedes target writes. Verified landings bind it to the parent, candidate attempt and tree, plus the expected commit when applicable. Only after checking the final commit's parent and tree (or staged tree) does the workspace become `merged`. A retry can recognize that exact commit after interruption. Legacy intents use parent and patch comparison. Inspect unexpected changes or an interrupted staged patch manually. Relay never resets the target to recover. `--retry-sync` requires a committed workspace with `sync_status=failed`. Check the remote side before retrying a timeout. The default `--sync-timeout` is 300 seconds.

## 3. Non-Interrupting Soft-Steering

Each `relay steer <RUN> "<guidance>"` creates a required note with a stable ID such as `st-1`. A worker launch puts queued notes in `prompt.md` and records `injected`. Subsequent prompts repeat unresolved notes. `NEED_DECISION` and `BLOCKED` preserve receipt status. Only `READY_FOR_REVIEW` may set the legacy receipt fields `addressed` and `addressed_at_seq`. Receipt alone never satisfies acceptance.

Use one `--steer-disposition` JSON object per ID on `relay post`, or pass the same objects as `steer_dispositions=[...]` to `store.post_event`. Each object has exactly `id`, `disposition` and the indicated nonempty text field.

| Event and actor | Disposition | Text field | Effect |
| --- | --- | --- | --- |
| Worker `READY_FOR_REVIEW` | `adopted` | `evidence` | Cite a change or test for this delivery. |
| Worker `READY_FOR_REVIEW` | `rejected` or `deferred` | `reason` | Propose an exception for explicit confirmation. |
| Reviewer/user `ACCEPT` | `confirmed` | `reason` | Approve a rejection or deferral on this delivery. |
| Reviewer/user `ACCEPT` | `waived` | `reason` | Explicitly release a delivered requirement, including legacy receipts lacking evidence. |

The board validates IDs, duplicates, roles and text before checkpoint capture. It records decisions on the event and note with `disposed_by`, `delivery_seq` and the actual `checkpoint_sha` (null outside Git). Confirmations preserve the original decision. Every new delivery requires fresh evidence even for an unchanged SHA. The board checks the current turn, `--at`, optional `--sha`, dispositions and verification under one lock. A failed `ACCEPT` saves no partial confirmations. Evidence quality remains the reviewer's responsibility.

Queued notes count toward the unresolved total and cannot be waived. Send `REVISE` for delivery or let the user cancel obsolete queued notes via `relay steer <RUN> --clear <ID|all>`, which records the cancellation. Any unresolved note blocks reviewer and user acceptance (`ConflictError`, HTTP 409). The automated reviewer escalates a blocked acceptance. Legacy missing statuses and `pending` map to `queued`, `delivered` maps to `injected`, and missing IDs are allocated in order on load and persisted on the next write. Closed runs stay closed.

## 4. Depth-1 Subagent Helpers (`relay helper`)

- Governed by `--helper-policy off | readonly | worktree`, `--max-helpers-concurrent`, `--max-helpers-total`, and `--helper-timeout`.
- Only the main board worker (`depth=0`) may spawn helpers; helpers run at `RELAY_HELPER_DEPTH=1` and cannot spawn sub-helpers or post directly to the main board.
- Helpers support `--workspace inherit` (read-only shared workspace) or `--workspace worktree` (isolated child worktree snapshotted from the parent worktree's current state).
- The parent worker waits (`relay helper wait`), inspects diffs (`relay helper diff`), lands approved helper patches (`relay helper land`), runs integrated checks, and remains the single accountable author of `READY_FOR_REVIEW`.
- Hard cancellation signals running helpers too. A logical pause blocks late helper landings without signalling processes.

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

- **Safe storage, multi-slot & locking**:
  - Default-slot records live under `<partner_root>/partners/<safe_owner_id>.json` (`<sanitized_prefix>_<sha256[:12]>` to prevent path traversal and punctuation collisions); named slots (`--slot <slot>`) live under `<safe_owner_id>__<safe_slot_id>.json`. Every record is serialized with per-slot `flock` and atomic writes.
  - `prepare-handoff --all-slots` propagates lazy handoffs across all persisted slots for an owner.
  - `list-forks` scans all default and slotted records globally to enforce `selected_forks - all_primaries`.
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
  - `relay init --partner <owner_id>` automatically resolves, records launch (consuming handoff and reserving selected backflow when used), backfills Turn 1's `session_id` into `partner_session_id` (main) or `fork_sessions` (fork), and unlocks `active_relay_run` outside the board lock when the run closes (`ACCEPT` or `STOP`).
  - `record-finish --kind main` clears `active_relay_run` or `active_task` only when the supplied ref matches (or `--clear-active` is passed).
  - `record-finish --kind fork --backflow "<text>"` appends a summary (up to 2,000 characters) to `pending_backflow`. Per owner and slot, `backflow_seq` assigns increasing IDs such as `bf-1`. The first locked read persists missing IDs in original order. Malformed ledgers block updates. History and pending notes have no eviction limit.
  - Only an idle main resume automatically receives backflow. Both `init` and panel execution show IDs and claim exactly the prompt snapshot under the slot lock. Later arrivals remain pending. A rejected brief claims nothing. Busy, fork, debate and panel R1 resolutions suppress these summaries.
  - `record-launch --backflow-id bf-1` (repeatable) moves selected notes to `delivered_backflow`. Legacy `--consume-backflow` without IDs moves all pending notes. Delivery reserves a batch and preserves source session, run, summary and timestamp. Each receipt has a unique batch reference (`batch_id`, shared by that launch), `delivered_at`, optional `delivered_run` and `attempt`. Manual deliveries without a run can still be recovered by batch.
  - The next locked partner access reconciles the active batch against an atomic board snapshot without acquiring the board lock. It binds the first worker attempt and requeues unresolved notes on confirmed launch failure, aborted start, cancellation or STOP. The pipeline also reports backend attempt results. A failed attempt can leave the board at the user gate until closed. Inspect uncertain launches and missing receipts before explicitly using `partner backflow requeue`. Requeue archives the prior receipt, actor and reason in `history` and preserves the ID. Stale batch, run or attempt references cannot recall newer deliveries.
  - `partner backflow list OWNER` includes pending, delivered and terminal notes. `resolve` requires the delivery batch and an actor. `adopted` requires evidence, while `deferred` and `dismissed` require reasons. The recorded `resolved_run` defaults to the delivery run. The actor and optional `resolved_sha` are operator attestations. Repeating an identical receipt is safe. Conflicting resolutions fail. These receipts are independent of the board acceptance gate.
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

## 8. Modular Panel and Pipeline Invariants

- **Unified reasoning effort & stream error resilience**:
  - `translate_effort(provider, effort)` maps `low|medium|high|xhigh|max` cleanly (`codex`: `-c model_reasoning_effort=...` with `max -> xhigh`; Anthropic-compatible CLIs: `--effort ...` with `xhigh -> max`; `gemini`: recorded `effort_ignored=true`; `generic`: `RELAY_EFFORT`).
  - `inspect_stream` separates fatal errors (`turn.failed`, Claude `result.is_error == true`) from transient transport errors (e.g., Codex `Reconnecting... 3/5`): transient `error` events followed by `turn.completed` are recorded in `warnings` with `is_error = false`.
- Relay normalizes the analyst weights in the profile. The highest-weight explicit lead takes priority. Without a designated lead, the highest-weight analyst leads. Ties follow profile order.
- **Read-only HTTP transport (`openai_compat_http`)**:
  - For analysis (R1/R2) and review, `deepseek`, `kimi` and `glm` select HTTP when the default Claude CLI is absent and a matching environment key is present. The result records `fallback_from=claude`. An explicit CLI override disables fallback. A started CLI failure never triggers an HTTP retry.
  - Explicit `deepseek_api`, `kimi_api`, `glm_api` and `openai_compat` use stateless chat completions. Execution requires a tool CLI. HTTP sends the prompt, schema when supplied and at most 8 KiB of redacted workspace names. Redirects are disabled. The adapter uses the role timeout and a 2 MiB response cap. It extracts a JSON answer from `content`, then tries `reasoning_content`. Raw reasoning and authentication headers stay out of HTTP event records. HTTP R1 suggestions cannot supply a verification command.
- **Tiered evidence-weighted arbitration & SHA-256 spec locking (`relay panel`)**:
  - Blind R1 uses separate read-only CLI sessions or stateless HTTP requests and validates structured answers.
  - Pure subjective disagreement adopts the highest-weight camp / configured lead immediately while preserving minority dissent and risks.
  - Verified hard evidence (`code_line`, `test_output`, `math_proof`, `experiment_metric` with `verified: true` and non-empty `ref`, independently attested via `--checked-by` on the submitted file) from a dissenting camp triggers at most `max_challenge_rounds` (default `1`) targeted R2 verification; unresolved deadlocks escalate to `user`.
  - `lock-spec` embeds a canonical SHA-256 `spec_digest` into both `spec.json` and `spec.md`; `pipeline` verifies the digest before execution and review.
- **Dual execution modes & automated read-only CLI review (`relay pipeline`)**:
  - `separate_session`: executes in an isolated worktree & partner slot, then runs a read-only CLI Reviewer (`ACCEPT` / `REVISE` / `ESCALATE`) that cannot bypass unresolved user steering or unsatisfied mandatory verification gates.
  - `in_session_subagent`: reuses the bound lead session via `--worker-session`, delegates implementation to a native in-session subagent, reviews in-place, and records `subagent_audit` from `events.jsonl` plus bounded 40-line read-only Codex child rollout backfill (`model`, `reasoning_effort`, `agent_path`).
