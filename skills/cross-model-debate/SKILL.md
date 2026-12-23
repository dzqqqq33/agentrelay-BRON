---
name: cross-model-debate
description: Structured cross-model debate between a Host model and a Peer CLI model: defaults to double-blind R1 (isolated via `relay partner resolve --mode debate`), transitions substantive conflicts onto an `agent-relay` blackboard seeded with `--worker-session <r1_peer_sid>` for incremental evidence-driven convergence, and backflows conclusions to the primary partner. Also supports optional symmetric 3-round double-blind debates and single-round pre-dispatch critiques.
---

# Cross-Model Structured Debate

Use this skill to test code logic, architecture trade-offs, experimental designs, or root-cause hypotheses by having two heterogeneous models (**Host** and **Peer**, e.g., Claude vs Codex, Gemini vs DeepSeek, etc.) judge independently first and then challenge each other with verifiable evidence.

> **Neutrality Principle**: **Host is a debater, not the final judge.** Present agreements, disagreements, and evidence strength using the same standard for both sides; the human user makes the final ruling.

---

## 1. Default Configuration

| Setting | Default | Override |
| --- | --- | --- |
| Debate mode | **R1 Double-Blind → Conflict Convergence via `agent-relay`** | When explicitly requested by user: **Modular N≥2 Evidence-Weighted Panel (`relay panel`)**, **Full Symmetric 3-Round Double-Blind (`R1 → R2 → R3`)**, or **Single-Round Pre-Dispatch Critique** (Sections 5, 7, 9). |
| Pacing | **User-paced**: stop after R1 to present core conflicts and confirm entering `agent-relay` / next round | Only auto-advance if the user explicitly authorizes continuous execution for this debate. |
| Report author | Host writes `report.md` objectively (no verdict sentence) | If user asks for a neutral report, delegate `report_neutral.md` to a fresh subagent with zero debate history (Section 6). |
| Permissions | **Read-only** on target codebase/logs; small read-only verification scripts allowed if outputs stay inside the debate directory | Never edit production/repo code, never submit remote cluster/cloud jobs, never kill external processes. If a new experiment is required to settle a dispute, list it under "Decisive Evidence Needed". |
| Session safety | Always isolate Peer R1 via `relay partner resolve <owner_id> --mode debate` | **NEVER** `--resume` or `--worker-session` an interactive IDE/terminal session the user is actively typing in. |

---

## 2. Debate Workspace & `STATE.md`

Create one directory per debate, e.g. `/path/to/debates/debate_<topic>_<YYYYMMDD>/`:

```text
topic.md              Debate brief (exact prompt sent to Peer R1)
STATE.md              Mode, round, peer_provider, peer_session_id, fork_from, relay_run, milestones
host_r1.md            Host blind R1 statement (written BEFORE invoking Peer R1)
peer_r1.md            Verbatim Peer R1 output (never edited)
convergence_brief.md  Brief used to open the agent-relay board (default conflict path)
host_r2.md / peer_r2.md  (Optional: symmetric 3-round mode only)
host_r3.md / peer_r3.md  (Optional: symmetric 3-round mode only)
report.md             Final comparative report (ends with "Handoff to Primary Session")
```

Track three explicit milestones in `STATE.md` so generating a report is never confused with absorbing conclusions into the primary partner session:
- `report_generated`: `false | true (YYYY-MM-DD HH:MM)`
- `merged_to_session`: `unmerged | <primary_sid_prefix> (YYYY-MM-DD HH:MM)`
- `fork_cleanup_status`: `retained | archived | cleaned`

---

## 3. Debate Brief Template (`topic.md`)

Clarify ambiguous scope, definitions, or missing evidence locations with the user before starting.

```markdown
# Cross-Model Debate: <Topic>

## Question
<User's original question stated neutrally without Host bias>

## Propositions to Evaluate (respond point-by-point)
- P1: <Falsifiable claim, e.g. "module.py leaks file handles when timeout triggers">
- P2: ...

## Materials & Shared Facts
- Code / config / log paths: <exact paths and line ranges>
- Accepted facts (with evidence paths): ...

## Rules
- Your counterpart is another independent model. Do not sycophantically agree, and do not argue for argument's sake; let verifiable evidence decide.
- Read-only: inspect files and run small read-only checks (write scratch outputs only inside the debate directory). Do not modify repo files or launch external jobs.
- Back every claim with `file:line`, log excerpts, or reproducible read-only commands and outputs. Label inferences with confidence.
- State explicit falsification criteria: what concrete evidence would change your position.
```

---

## 4. Default Workflow: R1 Double-Blind → `agent-relay` Convergence → Backflow

### Step 1 — True Double-Blind R1

1. Write `topic.md` in the debate directory.
2. **Host MUST finish writing `host_r1.md` BEFORE launching Peer R1**, guaranteeing neither side sees the other's R1 position.
3. Resolve Peer session isolation via `relay partner` (always forks when supported so Peer keeps verified project context without polluting the primary partner thread):
   ```bash
   relay partner resolve "$OWNER_ID" --mode debate --provider "$PEER_PROVIDER" --json
   ```
   - `action="fork"` (`reason="debate_isolated_r1"`): launch Peer R1 using its native fork flag on `fork_from_session` (e.g., `codex exec fork ... <sid>` or `claude -p --resume <sid> --fork-session ...`), strictly in read-only sandbox (`read-only` / `plan`).
   - `action="new"` (`no_partner_session`, `provider_no_fork_fallback` e.g. `gemini`, or `provider_no_resume` e.g. `generic`): launch a fresh read-only Peer R1 session.
   - If the user explicitly names an external session snapshot to debate against, fork that snapshot (never resume it in place) and ensure Host reads the same source context so both sides have symmetric facts.
4. Capture Peer R1's verbatim output as `peer_r1.md` and its newly created session ID `<r1_peer_sid>`, record it in `STATE.md`, and register the fork launch:
   ```bash
   relay partner record-launch "$OWNER_ID" \
     --kind fork --provider "$PEER_PROVIDER" --session-id "$R1_PEER_SID"
   ```
5. In user-paced mode, present the propositions, Host R1 summary, and Peer R1 summary, then pause if confirmation is needed.

### Step 2 — Conflict Triage & `agent-relay` Convergence (Default)

Compare `host_r1.md` and `peer_r1.md` proposition by proposition:

- **All propositions agreed**: Short-circuit directly to Step 3 (`report.md`) and note early consensus.
- **Substantive conflicts remain (default path)**: Open a read-only `agent-relay` convergence board seeded with Peer's R1 session so Peer retains its R1 reasoning without re-reading the codebase:
  1. Write `convergence_brief.md` referencing `topic.md`, `host_r1.md`, `peer_r1.md`, and the numbered list of conflicting propositions.
  2. Initialize the board (omit `--worker-session` if the peer provider has `resume = false`):
     ```bash
     RUN=$(relay init \
       --worker "$PEER_PROVIDER" --reviewer manual \
       --worker-session "$R1_PEER_SID" \
       --sandbox safe \
       --worker-cwd /path/to/repo \
       --limit 3 \
       < convergence_brief.md)
     relay daemon "$RUN" &
     ```
  3. Record `relay_run: $RUN` in `STATE.md`.
  4. Converge incrementally over ordered revisions (`relay show "$RUN" --after <rev>` / `relay post "$RUN" --as reviewer --at <rev> REVISE|ANSWER|ESCALATE|ACCEPT`). Operators can monitor at zero token cost via `relay status "$RUN"`, `relay tail "$RUN" -f`, `relay serve "$RUN"`, or the Antigravity `relay-panel`, and inject focus adjustments via `relay steer "$RUN" "<note>"`.
  5. Stop once propositions converge or the feedback limit escalates remaining disputes to `user`.

### Step 3 — Report, Backflow & Deferred Fork Hygiene

1. Write `report.md` (template in Section 8), preserving all verbatim `*_rN.md` files. Set `report_generated: true` and `merged_to_session: unmerged` in `STATE.md`.
2. Present to the user: agreement count, disagreement count, one-line summary of each unresolved dispute, minimum decisive verification check, and the path to `report.md`.
3. **Backflow to the primary partner**: Once `report.md` is generated (and updated again after the user's ruling if needed), record a concise backflow note so the primary partner absorbs the outcome on its next idle `resume`:
   ```bash
   relay partner record-finish "$OWNER_ID" \
     --kind fork \
     --session-id "$R1_PEER_SID" \
     --relay-run "$RUN" \
     --backflow "Debate <topic>: <one-line consensus/ruling>; report: /path/to/debates/debate_<topic>/report.md"
   ```
4. **Deferred fork cleanup (never delete immediately on debate end)**:
   - Follow strict order: **write `report.md` → primary partner absorbs (`merged_to_session` updated) → confirm no other debate's `STATE.md` has `fork_from` pointing to this fork → archive or clean**.
   - Use `relay partner list-forks --json` to list safely disposable forks (`selected_forks - all_primaries` globally ensures no active primary session is ever flagged). Never edit provider internal SQLite databases manually.

---

## 5. Optional Mode A: Full Symmetric 3-Round Double-Blind Debate

Use ONLY when the user explicitly requests a full symmetric 3-round debate (`R1 → R2 → R3`):

- **R2 (Symmetric Rebuttal)**:
  1. Host reads `peer_r1.md` and writes `host_r2.md` (rebutting Peer R1 point-by-point).
  2. Resume Peer (`--resume <r1_peer_sid>`) sending **only `host_r1.md`** (never send `host_r2.md` early — strict symmetry!). Save verbatim reply to `peer_r2.md`.
- **R3 (Final Revised Position)**:
  1. Host reads `peer_r2.md` and writes `host_r3.md`.
  2. Resume Peer sending `host_r2.md`; save verbatim reply to `peer_r3.md`.
- Early exit if all propositions reach agreement after R2. If unresolved disputes remain after R3, you may still transition into `agent-relay` for targeted joint debugging, then complete Step 3 (report + `--backflow`).

---

## 6. Optional Neutral Report

When the user asks for a neutral report, launch a fresh subagent with NO prior debate history, providing only paths to `topic.md`, all `*_rN.md` files (or the `agent-relay` `board.md`), and the Section 8 template. Instruct it to synthesize strictly from recorded evidence without conducting new research, and write `report_neutral.md` alongside `report.md`.

---

## 7. Optional Mode B: Single-Round Pre-Dispatch Critique (~1/3 Cost)

Use when the user wants a fast adversarial review of a finalized plan or task spec (`plan.md`) before executing a heavy or high-risk task:

1. Create `/path/to/debates/debate_<topic>_<YYYYMMDD>/` containing `topic.md` and `plan.md`.
2. Frame `topic.md` as: *"Critique `plan.md` line by line for hidden assumptions, edge cases, data/state leakage, unfair controls, missing verification criteria, or constraint violations. Report only concrete, evidence-backed issues."*
3. Resolve via `relay partner resolve "$OWNER_ID" --mode debate --provider "$PEER_PROVIDER" --json` and run Peer once (read-only), saving output to `peer_critique.md`:
   ```markdown
   | ID | Critique Point | Severity (Blocking / Major / Suggestion) | Reason & Evidence | Suggested Fix |
   ```
4. Host writes `host_reply.md` addressing every item (accept & update plan, or refute with evidence), then writes `report.md` summarizing accepted revisions, remaining disagreements, and open user decisions. Do not run a second round; record `--kind fork --backflow` once finalized.

---

## 8. Standard Output & Report Templates

### R1 — Independent Position (Host & Peer)
```markdown
| Proposition | Stance (True / False / Uncertain) | Confidence | Core Rationale | Evidence (`file:line` / command) | Falsification Criterion |
```
Add a short closing paragraph: *"Least certain point in my analysis."*

### R2 — Rebuttal (Symmetric Mode)
```markdown
| Proposition | Counterpart Stance | Response (Accept / Partial / Refute) | Rationale & Evidence | Flaw in Counterpart Evidence |
```

### R3 — Final Position (Symmetric Mode)
```markdown
| Proposition | Final Stance | Confidence | Change vs R1 (Changed / Held) | Trigger for Change or Persistence |
```

### Final Report (`report.md`)
```markdown
# Debate Report: <Topic> (<YYYY-MM-DD>)

> Note: Written by Host (debater) / Neutral Subagent. Verbatim records in `host_rN.md`, `peer_rN.md`, and/or `board.md`.

## 1. Executive Overview
- Agreements: X | Unresolved Disagreements: Y | Position Shifts: Host Z1, Peer Z2

## 2. Agreements
| Proposition | Shared Stance | Key Evidence |

## 3. Disagreement Matrix
| Proposition | Host Final Stance + Evidence | Peer Final Stance + Evidence | Root Cause (Fact / Assumption / Inference / Scope) | Evidence Strength (Direct / Indirect / Inferred) |

## 4. Position Evolution
<Summary of how each proposition evolved from R1 to convergence / R3 and which evidence moved either side.>

## 5. Decisive Evidence Needed to Settle Disputes
| Disputed Proposition | Decisive Check | Cost (Read Code / Small Check / New Experiment) | Owner |

## 6. Shared Uncovered Risks
<Assumptions both sides accepted that could still fail.>

## 7. Handoff to Primary Session
> Consumed by the primary partner via `--backflow` / read-back; mark unsettled items "Pending user ruling".
- **Agreements**:
- **Open Disagreements**:
- **Key Evidence Paths**:
- **User Ruling**: <Pending / Decision>
- **Next Step**:
```

---

## 9. Optional Mode C: Modular N≥2 Capability-Weighted Panel (`relay weights` + `relay panel`)

When a design or engineering decision involves **2 or more models** (e.g., Host + Codex + Claude/Gemini/DeepSeek) and should lead directly into a SHA-256 locked specification and isolated execution pipeline:

1. **Ask 1 quick focus question before R1** (zero-click default is `overall`):
   - Focus options: `overall`, `coding`, `reasoning`, `long_context`, `writing`, `multimodal`, or comma combinations (e.g., `writing,long_context`).
   - Preview weights and dynamic Lead switching:
     ```bash
     relay weights recommend --profile configs/roles.example.toml --focus coding
     relay weights recommend --profile configs/roles.example.toml --focus writing
     ```
   - `relay weights` projects benchmark scores through temperature Softmax clamped to `[0.15, 0.80]` (`sum == 1.0`), marks missing models `unranked` honestly, and assigns `authority="lead"` dynamically to the highest scorer.
2. **Run blind R1 & tiered evidence-weighted arbitration**:
   For industry research, add `--mode research` to the example below. Set `CURRENT_MODEL` to the actual host model ID. Use unbound `relay serve` to inspect the live debate.
   ```bash
   PANEL=$(relay panel init --json \
     --brief brief.md --repo /path/to/repo --owner "$OWNER_ID" \
     --override "analysis.host=host:${CURRENT_MODEL:?set the actual host model}:none" \
     --profile configs/roles.example.toml --focus coding | \
     python3 -c "import json,sys; print(json.load(sys.stdin)['panel_id'])")
   relay panel submit-r1 "$PANEL" --role analysis.host --file host_r1.json
   relay panel run-r1 "$PANEL"
   relay panel arbitrate "$PANEL"
   ```
   - In `collecting_round`, submit the host position with `relay panel submit-round "$PANEL" --round "$N" --role analysis.host --file "$REPLY"`, then `relay panel run-round "$PANEL" --round "$N"`. Require R2 cross-examination of assumptions and R3 point-by-point answers with additional evidence, even on unanimous R1. Record unresolved objections. Run `relay panel arbitrate "$PANEL"` again. See [round payloads](../../docs/reference.md#research-rounds).
   - After the required rounds, subjective divergence resolves to the highest-weight camp / dynamic Lead while keeping minority dissent and risks in the locked spec watchlist.
   - Verified hard evidence (`code_line`, `test_output`, `math_proof`, `experiment_metric` with `verified: true` + `ref`) from a lower-weight analyst automatically triggers 1 targeted R2 challenge (`relay panel challenge-r2 "$PANEL"`), escalating to `relay panel resolve-escalation` only on deadlock.
3. **Lock spec & hand off to `relay pipeline`**:
   ```bash
   relay panel lock-spec "$PANEL"
   relay pipeline execute "$PANEL"
   relay pipeline review "$PANEL" --auto-approve-verify --auto-land
   ```
   Hot-swap execution between `separate_session` (cross-vendor executor + independent read-only CLI reviewer) and `in_session_subagent` (reusing the bound lead session with audited native subagent delegation via `relay pipeline audit-delegation "$PANEL"`).
