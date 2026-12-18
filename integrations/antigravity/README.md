# Antigravity Native Side-Pane Integration (`relay-panel`)

`integrations/antigravity/` packages the zero-token **Agent Relay** sidecar plugin for Antigravity. It shares the exact same unified HTML/CSS/JS dashboard (`src/agent_relay/web/`) as standalone `relay serve`, polling local `state.json` and incremental JSONL event streams at **zero LLM token cost**.

---

## Quick start with Gemini and Codex

In Antigravity (AGY IDE), use the current Gemini chat as the lead and a signed-in
Codex CLI as the independent challenger. The [example profile](../../configs/antigravity-codex.example.toml)
labels the host model for weighting. Match it to your session if needed.
Follow [installation and enablement](#3-installation--enablement-in-antigravity)
to link the plugin, enable **Agent Relay** and pin the native side pane.

From the checkout root, set `REPO` to the target Git checkout. Use the same
`RELAY_HOME` in the terminal and IDE. The following creates a panel without
changing your default profile.

```bash
PROFILE="$PWD/configs/antigravity-codex.example.toml"
./bin/relay providers check --profile "$PROFILE"
PANEL=$(./bin/relay panel init --json --profile "$PROFILE" --repo "$REPO" \
  --brief "Prevent duplicate submissions on retry and add a regression test" \
  --override analysis.lead.authority=lead --override analysis.challenger.authority=challenger \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["panel_id"])')
```

Have Gemini prepare its own [R1 JSON](../../skills/bron/SKILL.md#conversational-quick-start--default-profile)
in a temporary file and set `HOST_R1` to its path. Keep that answer out of the peer brief.

```bash
./bin/relay panel submit-r1 "$PANEL" --role analysis.lead --file "$HOST_R1"
./bin/relay panel run-r1 "$PANEL" --roles analysis.challenger
./bin/relay panel arbitrate "$PANEL"
```

Resolve challenges or escalations first. At `ready_to_lock`, proceed when
implementation is authorized.

```bash
./bin/relay panel lock-spec "$PANEL"
./bin/relay pipeline execute "$PANEL" --relay-bin "$PWD/bin/relay"
```

Select the new execution run in the side pane to follow events, review diffs
and see pending decisions. Monitoring uses no model tokens. Model calls still
use the selected providers. Uncheck **Include closed** for active runs and
sync failures.

The default `separate_session` starts an independent Codex worker.
For a bound Codex worker, supply `--owner "$OWNER_ID"` and
`--override execution.worker.dispatch_mode=in_session_subagent` at panel
creation. Codex can then delegate to a medium-effort helper inside its own
session. The interactive Gemini host keeps its separate identity.
Check delegation with `./bin/relay pipeline audit-delegation "$PANEL"`.

## 1. Five Best-Fit Scenarios

Paired with the default collaboration routing ([`skills/bron/SKILL.md`](../../skills/bron/SKILL.md)) and 1:1 long-lived partner binding (`relay partner`), `relay-panel` shines in five workflows:

1. **Long-running continuous troubleshooting**: Track multi-turn debugging runs bound to a persistent partner (`--partner <owner_id>`), inspecting `session_origin` (`partner_resume`, `partner_fork`, `relay_new`), partner metadata, tool/command streams, and token counts in a pinned side tab.
2. **R1 double-blind debate → `agent-relay` conflict convergence**: Once [cross-model-debate](../../skills/cross-model-debate/SKILL.md) finishes blind R1 and moves disputed propositions onto a read-only `agent-relay` board (`--worker-session <r1_peer_sid>`), follow incremental evidence exchanges and jump straight to the reviewer conversation (`--agy-reviewer`).
3. **High-risk code edits in `--worktree` with review & verification gates**: Inspect `incremental.patch`, `changes.patch`, and `REVIEW.md` on the exact locked delivery SHA, catch cross-worktree file overlap warnings early, monitor depth-1 `relay helper` statuses, and approve or waive `--verify-policy ask` gates directly in the pane.
4. **Zero-token monitoring + mid-run soft-steering & safe cancellation**: Watch live worker tool calls without polling via LLM turns, queue or clear non-interrupting soft-steering notes (`steer` / `steer --resume` / `steer --clear`), answer `user` decision gates (`ANSWER` / `ACCEPT` / `STOP`), and issue logical pause/stop immediately (dropping to CLI `relay cancel "$RUN"` when OS-level local process-tree hard-kill is required).
5. **Cross-session handoff continuations**: Observe the first run launched lazily under a new owner after `relay partner prepare-handoff`, confirming that `inherit_handoff` and `pending_backflow` context carried over cleanly.

---

## 2. Current Plugin Boundaries

Keep these explicit scope boundaries in mind:

- **Monitors `agent-relay` boards only**: Standalone one-shot CLI dispatches executed outside `agent-relay` do NOT appear in `relay-panel` (even if they coordinate via `relay partner`).
- **No UI buttons for `init` or `land`**: Initializing boards (`relay init`), starting the orchestrator loop (`relay daemon`), and landing accepted checkpoints onto the target Git branch (`relay land`) are intentionally CLI-only actions.
- **Cancellation scope**:
  - The panel's **Pause Dispatch** / **Stop Run** buttons call `relay cancel --logical-only` to stop further turns safely without killing an active OS process mid-write.
  - To hard-kill a live local worker and its depth-1 helpers, run `relay cancel "$RUN" --action PAUSE|STOP` in the terminal (uses Linux `systemd-run --user --scope` when available, or best-effort `killpg` elsewhere).
  - Hard-cancellation covers **only the local process tree**; any remote cluster, container, or cloud jobs launched by a worker must be cancelled separately.

---

## 3. Installation & Enablement in Antigravity

1. **Install `agent-relay`** (editable or standard install in the Python environment used by Antigravity):
   ```bash
   pip install -e /path/to/agent-relay
   ```
2. **Link or copy the plugin directory** into your Antigravity plugins folder:
   ```bash
   mkdir -p ~/.gemini/config/plugins
   ln -s /path/to/agent-relay/integrations/antigravity ~/.gemini/config/plugins/relay-panel
   ```
3. **Enable the plugin once in Antigravity**:
   - Open `[Agent Relay](customization://relay-panel)` or `[Open Sidecars Dashboard](sidecar://dashboard)` and toggle **Agent Relay** on (takes effect live without restarting Antigravity).
4. **Open and pin the side-pane panel**:
   - Click `[Agent Relay](sidecar://relay-panel/relay_panel/)` (or open from the side-pane `+` menu / `Cmd+T`), then **Right-click tab -> Pin Tab** for persistent zero-token monitoring.
5. **Verify sidecar health** (read-only):
   - Check `~/.gemini/antigravity/sidecar_data/relay-panel/relay_panel/logs/sidecar.log` if the pane shows `disconnected`.

---

## 4. Environment Variables

Both the Node.js sidecar (`sidecars/relay_panel/main.mjs`) and the Python CLI (`agent_relay.config`) read the following optional overrides:

| Variable | Consumed by | Default | Purpose |
| --- | --- | --- | --- |
| `RELAY_HOME` | Sidecar + CLI | `~/.agent-relay` | Base directory for runs, partners, worktrees, and `providers.toml`. |
| `RELAY_ROOT` | Sidecar + CLI | `$RELAY_HOME/runs` | Directory containing per-run board directories (`<uuid>/state.json`). |
| `RELAY_PARTNER_ROOT` | CLI | `$RELAY_HOME` (or parent of `RELAY_ROOT` if it ends in `runs`) | Base directory for 1:1 partner records (`<root>/partners/*.json`). |
| `RELAY_PYTHON` | Sidecar | `python3` | Python executable used by the sidecar to invoke `-m agent_relay.cli` (point this to your virtualenv's `python3` if `agent-relay` is not installed globally). |
| `RELAY_WEB_DIR` | Sidecar | `<repo>/src/agent_relay/web` | Override path to unified frontend assets (`index.html`, `styles.css`, `app.js`). |
| `RELAY_WORKTREE_ROOT` | CLI | `$RELAY_HOME/worktrees` | Local-filesystem root for isolated Git worktrees (must not be NFS/SMB). |
| `RELAY_PROVIDERS_FILE` | CLI | `$RELAY_HOME/providers.toml` | Custom provider profile configuration file. |
| `RELAY_AGENTAPI` | CLI | `agentapi` on `PATH` | Path to the `agentapi` executable used when `--agy-reviewer` is set. |
| `RELAY_TMPDIR` | CLI | `$TMPDIR` / system temp | Temporary directory for detached verify worktrees and worker subprocesses. |
| `RELAY_NO_SYSTEMD_SCOPE` | CLI | unset (`0`) | Set to `1` to disable Linux `systemd-run --user --scope` wrapping. |

> **Tip**: Ensure `RELAY_HOME` / `RELAY_ROOT` match between the shell where you run `relay init` and the Antigravity environment so the panel sees every board immediately.

---

## 5. Reviewer Notification Configuration (`--agy-reviewer` vs `--notify-cmd`)

When `relay daemon "$RUN"` reaches a `reviewer` gate (`READY_FOR_REVIEW` or `NEED_DECISION`), it can optionally notify an active reviewer session:

### Option A — Antigravity Reviewer (`--agy-reviewer`)

Pass the reviewer's Antigravity conversation UUID at `relay init`:

```bash
RUN=$(relay init \
  --worker codex --reviewer antigravity \
  --agy-reviewer "$ANTIGRAVITY_CONVERSATION_ID" \
  --partner "$ANTIGRAVITY_CONVERSATION_ID" \
  --worktree --repo /path/to/your/repo \
  --verify-policy ask --verify-cmd "pytest -q" \
  <<< "Fix race condition in worker queue and add regression tests.")
relay daemon "$RUN" &
```

- Uses `agentapi send-message <uuid> <message>` (located via `RELAY_AGENTAPI` or `PATH`) to wake the reviewer conversation once per gate revision.
- Enables the **"Jump to Reviewer"** button inside `relay-panel` (`window.sidecar.ui.toggleConversation`).

### Option B — Generic Shell / Webhook Notifier (`--notify-cmd`)

For non-Antigravity hosts, desktop notifications, Slack/webhook bridges, or custom wrappers, pass `--notify-cmd` instead (receives the gate summary in `RELAY_NOTIFY_MESSAGE`):

```bash
RUN=$(relay init \
  --worker deepseek --reviewer manual \
  --partner workspace-alpha \
  --notify-cmd "/path/to/notify_hook.sh" \
  --worktree --repo /path/to/your/repo \
  <<< "Refactor config loader and preserve backward compatibility.")
relay daemon "$RUN" &
```

If neither `--agy-reviewer` nor `--notify-cmd` is passed, notifications default to `manual` (zero external side effects; check status via `relay-panel`, `relay serve`, or `relay status`).
