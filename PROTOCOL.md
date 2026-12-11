# `agent-relay` Authoritative Protocol

Single-host, single-account, file-backed relay protocol for cooperating local CLI coding agents (`state.json` is the single source of truth; `board.md` is a human-readable projection).

## 1. Roles & Turn Ownership

- A board has two primary responsibilities (`worker` and `reviewer`), plus `user` (the human operator).
- Each role carries its own provider, model, optional session ID, and capabilities under `participants[role]`.
- Only the role named in `next` may advance the board (except `user`, who may `PAUSE` or `STOP` any active board).
- Every `post` MUST include `--at <revision>` matching the latest event sequence number; stale writes are rejected (`ConflictError` / HTTP `409`).

| Situation | Actor posts | Next turn |
| --- | --- | --- |
| Engineering ambiguity needing feedback | `worker`: `NEED_DECISION` | `reviewer` |
| Delivery ready for review | `worker`: `READY_FOR_REVIEW` (captures SHA-locked checkpoint) | `reviewer` |
| Scope, policy, or budget escalation | `worker`: `NEED_DECISION --red` or `BLOCKED` | `user` |
| Clarification or rework requested | `reviewer`: `ANSWER` or `REVISE` (bounded by `limit`) | `worker` (or `user` if `used >= limit`) |
| Delivery accepted | `reviewer` / `user`: `ACCEPT` (locks `accepted_sha` to reviewed delivery) | `closed` |
| Human pause / terminate | `user`: `PAUSE` / `STOP` | `user` / `closed` |

## 2. SHA-Locked Delivery, Verification & Landing

1. `READY_FOR_REVIEW` creates an immutable Git checkpoint (`checkpoint_sha`) and records it on the delivery event.
2. When `--verify-policy` is `ask` or `auto`, an out-of-lock verification request (`verify_id`) is bound to that exact `checkpoint_sha`.
   - `ask`: requires explicit operator approval (`relay verify approve` or web UI) before running.
   - `auto`: runs pre-authorized `--verify-cmd` automatically in an isolated detached worktree with model API keys stripped.
   - Stale SHA results are archived and can NEVER satisfy `ACCEPT` for a newer delivery.
3. `ACCEPT` locks `workspace.accepted_sha` to the reviewed `READY_FOR_REVIEW` SHA (ignoring any manual checkpoints created later).
4. `relay land` applies ONLY `accepted_sha` back to the target branch, persists `land_intent` before committing, marks `merged` immediately after `git commit`, and tracks optional `--sync-cmd` separately (`--retry-sync`).

## 3. Non-Interrupting Soft-Steering

- `relay steer <RUN> "<guidance>"` queues a note (`status: queued`) without killing the active worker.
- On the next worker launch, queued notes are injected into `prompt.md` (`status: injected`); once the worker posts its next request, they transition to `addressed`.
- A reviewer cannot `ACCEPT` while unaddressed `queued` steering notes remain.

## 4. Depth-1 Subagent Helpers (`relay helper`)

- Governed by `--helper-policy off | readonly | worktree`, `--max-helpers-concurrent`, `--max-helpers-total`, and `--helper-timeout`.
- Only the main board worker (`depth=0`) may spawn helpers; helpers run at `RELAY_HELPER_DEPTH=1` and cannot spawn sub-helpers or post directly to the main board.
- Helpers support `--workspace inherit` (read-only shared workspace) or `--workspace worktree` (isolated child worktree snapshotted from the parent worktree's current state).
- The parent worker waits (`relay helper wait`), inspects diffs (`relay helper diff`), lands approved helper patches (`relay helper land`), runs integrated checks, and remains the single accountable author of `READY_FOR_REVIEW`.
- Pausing/cancelling the parent run cascades to running helpers and blocks late helper landings.

## 5. Trust & Security Boundary

- Designed for a single trusted local machine / local user account.
- Model API secrets are injected ONLY into the target provider subprocess environment and never persisted in `state.json`, `argv`, or logs.
- Verification commands run in a sanitized environment with all `*_API_KEY` / `*_TOKEN` / `*_SECRET` variables stripped.
- `relay serve` binds strictly to `127.0.0.1`, enforces `Host` + same-origin `Origin` + one-time bootstrap token exchange, and returns `409 Conflict` on stale gate/SHA writes.
