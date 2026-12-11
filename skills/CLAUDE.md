# Using `agent-relay` from Claude Code

See `PROTOCOL.md` for full rules. When launched inside an `agent-relay` run:
- Read `$RELAY_RUN_DIR/state.json` and act only on the assigned gate.
- Submit exactly one `relay post "$RELAY_RUN_DIR" --as worker --at <seq> READY_FOR_REVIEW|NEED_DECISION|BLOCKED` then exit.
- When helpers are enabled, use `relay helper add/wait/diff/land` to parallelize work across heterogeneous models without conflicting worktrees.
