---
name: relay-panel
description: Open the zero-token native Antigravity side-pane panel for agent-relay to monitor live turns, subagent helpers, verification gates, incremental diffs, and soft-steering notes.
---

# Agent Relay Panel (`relay-panel`)

Open or guide the user to enable the zero-token **Agent Relay** side-pane panel (`relay-panel/relay_panel`). Full setup, environment variables, and notifier wiring: [../../README.md](../../README.md).

## Instructions

1. Check read-only whether the `relay-panel` plugin is active (e.g., via `GetAllPlugins` or `~/.gemini/antigravity/sidecar_data/relay-panel/relay_panel/logs/sidecar.log`).
2. **If active**, emit the one-click pill on its own line:
   `[Agent Relay](sidecar://relay-panel/relay_panel/)`
   Remind the user they can also open it from the side-pane `+` menu (`Cmd+T`) and pin it (**Right-click tab -> Pin Tab**) to monitor active runs continuously at zero LLM token cost.
3. **If not yet enabled**, emit:
   - `[Agent Relay](customization://relay-panel)`
   - `[Open Sidecars Dashboard](sidecar://dashboard)`
   Ask the user to enable **Agent Relay** once (takes effect live without restarting Antigravity).

## Five Best-Fit Scenarios (with Default Routing & 1:1 Partner Binding)

1. **Long-running continuous troubleshooting**: Multi-turn debugging bound to a persistent 1:1 partner (`relay init --partner <owner_id>`) where `session_origin` (`partner_resume` / `partner_fork` / `relay_new`) and turn progress stay visible in one pinned tab.
2. **R1 double-blind debate → `agent-relay` conflict convergence**: After `cross-model-debate` isolates Peer R1 and transitions disputed propositions onto a shared board (`--worker-session <r1_peer_sid>`), watch evidence turns and `board.md` updates without burning host tokens.
3. **High-risk code changes in `--worktree` with review & verify gates**: Inspect incremental/full checkpoint diffs (`REVIEW.md`, `incremental.patch`, `changes.patch`), cross-worktree file overlap banners, and approve/waive `--verify-policy ask` gates directly on the locked SHA.
4. **Zero-token monitoring + mid-run soft-steering & safe cancellation**: Watch tool/command streams live, queue non-interrupting `relay steer` notes (or resume paused runs), reply at `user` decision gates, and trigger logical pause/stop (using CLI `relay cancel "$RUN"` when OS-level local process-tree hard-kill is needed).
5. **Cross-session handoff continuations**: Track runs launched lazily after `relay partner prepare-handoff`, verifying the new partner picked up `inherit_handoff` / `pending_backflow` context cleanly.

## Current Boundaries

- **Monitors `agent-relay` boards only**: Does NOT list or track standalone one-shot CLI dispatches launched outside `agent-relay`.
- **No UI board creation or landing**: Creating runs (`relay init`), launching daemons (`relay daemon`), and merging accepted checkpoints onto the target branch (`relay land`) remain CLI actions.
- **Cancellation scope**: Panel Pause/Stop buttons perform logical dispatch stops (`--logical-only`); local OS process-tree hard-cancellation requires CLI `relay cancel "$RUN"`, and hard-cancellation covers **only the local process tree** (never remote cluster or cloud jobs).
