"""Human CLI views. Keep operation receipts and persisted artifacts unchanged."""
import json
from shlex import quote

from . import panel, roles
from .config import redact_secrets

PROGRAM = "relay"


def _clip(text, limit=300, budget=480):
    text = " ".join(redact_secrets(str(text)).split())
    if len(text) <= limit and len(text.encode()) <= budget:
        return text
    return text[:limit - 1].encode()[:budget - 3].decode(errors="ignore") + "…"


def _next_panel(st, missing):
    status = st["status"]
    pid = st["panel_id"]
    if status in ("paused", "stopped"):
        return f"panel status {pid}"
    if status == "collecting_round":
        n = st["current_round"]
        if not n:
            return f"panel arbitrate {pid}"
        submitted = st["rounds"].get(str(n), {})
        todo = [a for a in st["profile"]["analysts"] if a["role_id"] not in submitted]
        if any(a["provider"] not in ("host", "manual") for a in todo):
            return f"panel run-round {pid} --round {n}"
        return f"panel submit-round {pid} --round {n} --role {quote(todo[0]['role_id'])} --file FILE"
    if status == "collecting_r1":
        if not missing:
            return f"panel arbitrate {pid}"
        auto = [a.role_id for a in missing if a.provider not in ("host", "manual")]
        if auto:
            return f"panel run-r1 {pid} --roles {quote(','.join(auto))}"
        return f"panel submit-r1 {pid} --role {quote(missing[0].role_id)} --file FILE"
    if status == "r2_challenge_required":
        return f"panel challenge-r2 {pid}"
    if status == "escalate_to_user":
        return f"panel resolve-escalation {pid} --choice CHOICE"
    if status == "ready_to_lock":
        return f"panel lock-spec {pid}"
    if status == "spec_locked":
        return f"pipeline execute {pid}"
    return f"pipeline status {pid}"


def _stance(directory, rid):
    path = directory / "r1" / (panel._safe_role_filename(rid) + ".json")
    try:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _finish(lines, command, state_root):
    if state_root:
        command += " --state-root " + quote(str(state_root))
    footer = f"Next: {PROGRAM} {command}"
    # Keep routing information even for oversized or unusually large panels.
    text = "\n".join(lines)
    available = max(128, 2046 - len(footer.encode()))
    if len(text.encode()) > available:
        suffix = "… (more in artifacts)"
        text = text.encode()[:available - len(suffix.encode())].decode(errors="ignore") + suffix
    return text + "\n" + footer


def panel_summary(root, operation, result, state_root=None):
    pid = result["panel_id"]
    directory = panel.panel_dir(root, pid)
    st = result if operation == "init" else panel.load_panel(root, pid)
    prof = roles.WorkflowProfile.from_dict(st["profile"])
    submissions = st["r1_submissions"]
    missing = [a for a in prof.analysts if a.role_id not in submissions]
    lines = [f"panel_id: {pid}  status: {st['status']}  R1: {len(submissions)}/{len(prof.analysts)}",
             f"panel_dir: {directory}"]
    for event in st.get("interventions", []):
        if event.get("round") == st.get("current_round") and event.get("round"):
            lines.append(f"User question {event['id']} -> {event['target']} (user_answers): {_clip(event['text'], 220)}")
    for number, entries in st.get("rounds", {}).items():
        for rid, row in entries.items():
            lines.append(f"R{number} {rid}: {_clip(row['stance_summary'], budget=140)}")
    if operation == "init":
        weights = prof.normalized_weights()
        lines.append(f"Lead: {prof.lead_analyst.role_id}")
        for a in prof.analysts:
            lines.append(f"  {a.role_id}  {weights[a.role_id]:.2%}  {a.provider}/{a.model or 'default'}")
    else:
        arb = st.get("arbitration") or {}
        if arb:
            lines.append(f"Decision: {arb['decision']}  Adopted: {_clip(arb.get('adopted_approach') or '-', 64)}")
        if st["status"] == "escalate_to_user":
            lines.append("Human decision required. Replace CHOICE with lead or challenger.")
        risks = []
        approaches = set()
        budget = max(48, 960 // max(1, len(submissions)))
        for a in prof.analysts:
            rid = a.role_id
            if rid not in submissions:
                lines.append(f"Missing R1: {rid}")
                continue
            record = _stance(directory, rid)
            approach = submissions[rid].get("approach_id") or "-"
            approaches.add(approach)
            stance = _clip(record.get("stance_summary") or "[summary unavailable]", budget=budget)
            lines.append(f"{rid} [{_clip(approach, 48, 80)}] {stance}")
            if record.get("risks"):
                risks.append(_clip(record["risks"][0], 100, 140))
        if len(approaches) > 1:
            lines.append(f"Divergence: {len(approaches)} approaches")
        if risks:
            lines.append("Risks: " + " / ".join(list(dict.fromkeys(risks))[:2]))
        if result.get("r2_summary"):
            lines.append("R2: " + _clip(result["r2_summary"].get("rationale"), 120, 180))
        files = ["r1/*.json"]
        if arb:
            files.append("arbitration.md")
        if st.get("spec"):
            files.append("spec.md")
        lines.append("Artifacts: " + ", ".join(files))
    return _finish(lines, _next_panel(st, missing), state_root)


def pipeline_summary(result, state_root=None):
    pid = result["panel_id"]
    package = result.get("review_package") or {}
    last = (result.get("rounds") or [{}])[-1]
    turn = result.get("next") or last.get("next_after_post")
    sha = result.get("checkpoint_sha") or package.get("checkpoint_sha") or last.get("checkpoint_sha")
    revision = result.get("revision") or package.get("revision") or last.get("revision")
    verification = package.get("verification") or {}
    for check in result.get("verifications", []):
        if sha and check.get("checkpoint_sha") == sha and check.get("delivery_seq") == revision:
            verification = check
    gate = verification.get("status") or last.get("verification_status") or "-"
    verdict = result.get("verdict") or last.get("effective_verdict") or "-"
    lines = [f"panel_id: {pid}  status: {result['status']}", f"Run: {result['run_path']}",
             f"Next turn: {turn or '-'}  Revision: {revision or '-'}  Verdict: {verdict}",
             f"SHA: {sha or '-'}  Verification: {gate}"]
    for key, value in (("Guard", result.get("guard_note") or last.get("guard_note") or package.get("coverage_gap")),
                       ("Reason", result.get("reason")), ("Summary", last.get("summary")),
                       ("Review", package.get("review_md")), ("Patch", package.get("changes_patch"))):
        if value:
            lines.append(f"{key}: {_clip(value, budget=320)}")
    action = "review" if turn == "reviewer" and not package else "status"
    return _finish(lines, f"pipeline {action} {pid}", state_root)
