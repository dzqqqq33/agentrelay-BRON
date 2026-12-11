---
name: agent-relay
description: Cooperate across heterogeneous local CLI coding agents via ordered decision gates, Git worktree checkpoints, depth-1 helpers, verification gates, and soft-steering.
---

# Agent Relay (Short Host Entrypoint)

Authoritative specification: see [PROTOCOL.md](../../PROTOCOL.md).

1. Read `$RUN/state.json` (or `relay show "$RUN"`) before acting; check `next`, latest `seq`, and any queued `steering` notes.
2. Act ONLY when `next` matches your role, then post ONCE with `--at <seq>` and exit:
   ```bash
   printf '%s\n' '<concise summary & evidence paths>' | relay post "$RUN" --as worker --at <seq> READY_FOR_REVIEW
   ```
3. Escalate scope/policy/resource decisions to the human with `--red`.
4. If `--helper-policy` is enabled, delegate parallel subtasks via `relay helper add / wait / diff / land`, then integrate and deliver one clean checkpoint.
