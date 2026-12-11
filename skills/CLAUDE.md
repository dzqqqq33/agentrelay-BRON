# Worker Collaboration Rules for `agent-relay` (Claude Code & Compatible CLIs)

Authoritative protocol specification: [PROTOCOL.md](../PROTOCOL.md). Full Coordinator + Worker guide: [skills/agent-relay/SKILL.md](agent-relay/SKILL.md).

When launched as the `worker` inside an `agent-relay` run (Claude Code, DeepSeek, GLM, Kimi, or any Anthropic-compatible CLI), follow these rules strictly:

## 1. Single-Turn Gate & Incremental Reading Discipline

- Read `$RELAY_RUN_DIR/state.json` (or run `relay show "$RELAY_RUN_DIR" --after <last_seen_seq>`) and inspect the brief, latest reviewer feedback, and any `## Partner Context` injected on Turn 1.
- Act **ONLY** when `next == "worker"`. Never post under `--as reviewer` or `--as user`, and never edit `state.json` or partner registry files manually.
- Post **exactly ONCE** with `--at <seq>` matching the exact latest event sequence number you read, then **exit immediately**:
  ```bash
  printf '%s\n' '<concise summary, changed files, and verification evidence>' | \
    relay post "$RELAY_RUN_DIR" --as worker --at <seq> READY_FOR_REVIEW
  ```
- Choose the right event kind:
  - `READY_FOR_REVIEW`: delivery is complete, locally verified, and ready for checkpoint capture & review.
  - `NEED_DECISION`: genuine engineering ambiguity (list options, evidence paths, and your recommendation). Add `--red` if the decision changes scope, security, policy, or budget (routes directly to `user`).
  - `BLOCKED`: cannot recover within granted permissions (include exact failing commands and attempted paths).

## 2. Soft-Steering Compliance (`steering` / `## User Steering Notes`)

- Check your Turn prompt (`## User Steering Notes`) and `state.json["steering"]` for any `injected` or `queued` notes.
- You **MUST** address every injected steering note before posting `READY_FOR_REVIEW` and explicitly confirm how each note was incorporated in your delivery body. (Reviewers are blocked by protocol from `ACCEPT`ing while unaddressed queued steering remains.)

## 3. Worktree & Verification Discipline (`--worktree` / `--verify-cmd`)

- When `workspace.mode == "git"`, do all edits strictly inside `workspace.worktree_path`. Never switch the worktree off detached `HEAD`, never touch the source repo directly, and never leave stray secrets (`.env`, credentials) or large binary artifacts behind.
- When `workspace.mode == "files"` (non-Git fallback), edit only registered scope files or declare newly touched paths cleanly as instructed by the coordinator.
- Run fast local checks (syntax, linter, targeted tests) before posting `READY_FOR_REVIEW` so the SHA-locked checkpoint is clean.
- If a `REVISE` turn returns with a failed `--verify-cmd` log path, read that verification log first, fix the root cause in the worktree, re-verify locally, and deliver a clean updated checkpoint.

## 4. Depth-1 Subagent Helpers (`relay helper`)

When `helper_policy.mode` is `readonly` or `worktree`, you (as the `depth=0` lead worker) may fan out parallel subtasks across any configured provider/model without burning extra board rounds:

```bash
# 1. Spawn read-only (`inherit`) or write-isolated (`worktree`) helpers
relay helper add "$RELAY_RUN_DIR" --name audit --provider claude --workspace inherit \
  --brief "Inspect edge cases in parser.py and write findings."
relay helper add "$RELAY_RUN_DIR" --name tests --provider deepseek --workspace worktree \
  --brief "Add unit tests covering malformed inputs."

# 2. Block cheaply until helpers finish (respects max_concurrent, max_total, timeout_sec)
relay helper wait "$RELAY_RUN_DIR"

# 3. Inspect every helper's report and patch BEFORE landing
relay helper diff "$RELAY_RUN_DIR" tests
relay helper land "$RELAY_RUN_DIR" tests
```

Strict helper invariants:
- **Depth-1 hard limit**: Helpers execute with `RELAY_HELPER_DEPTH=1`; they cannot spawn sub-helpers and cannot post to the main relay board.
- **Single accountability**: After landing approved helper patches into your worktree, run integrated verification yourself and deliver ONE unified `READY_FOR_REVIEW`. Do not leave uninspected or running helpers behind when posting.
