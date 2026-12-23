"""Authenticated, revision-checked human actions for the local debate dashboard."""
import hashlib
import json
from uuid import uuid4

from . import panel, roles, store


def revision(st):
    return hashlib.sha256(json.dumps(st, sort_keys=True).encode()).hexdigest()


def _follow_up(ctx, st, directory, event):
    """Copy only the evidence trail, never execution state or partner sessions."""
    from . import mcp_server as m

    n = st["profile"]["arbitration"]["min_debate_rounds"]
    if n >= 5 or not event.get("text"):
        raise ValueError("Follow-up needs a question and room for another round")
    panel.verify_locked_spec(ctx.root, st["panel_id"], reader=lambda p: m.read_text(directory, p))
    brief = m.read_text(directory, directory / "brief.md")
    pid = "followup-" + uuid4().hex[:12]
    dest = directory.parent / pid
    dest.mkdir(mode=0o700)
    (dest / "r1").mkdir()
    (dest / "r2").mkdir()
    store.atomic_write(dest / "brief.md", brief)
    for rid, meta in st["r1_submissions"].items():
        src = m._r1_path(ctx, directory, rid)
        out = dest / "r1" / src.name
        store.atomic_write(out, m.read_text(directory, src))
        meta.update(path=str(out), session_id=None, allow_verify_proposal=False)
    st["profile"]["arbitration"]["min_debate_rounds"] = min(5, n + 2)
    st.update(parent_panel=st["panel_id"], panel_id=pid, panel_dir=str(dest),
              created_at=store.timestamp(), spec=None, execution=None, review_rounds=[],
              owner_id=None, arbitration=None, r2_challenges=[], status="collecting_round",
              current_round=n + 1, debate_id=uuid4().hex, mode="research")
    event["round"] = n + 1
    return pid


def _decide(ctx, directory, st, target, reason):
    from . import mcp_server as m

    prof = roles.WorkflowProfile.from_dict(st["profile"])
    proposals = panel._load_all_r1(ctx.root, st["panel_id"], st, prof)
    panel._apply_debate(st, prof, proposals)
    chosen = proposals[target]
    arb = json.loads(m.read_text(directory, directory / "arbitration.json"))
    camp = next(c for c in arb["camps"] if target in c["roles"])
    dissent = []
    for rid, item in proposals.items():
        if rid in camp["roles"]:
            continue
        hard = [e for e in item["evidence"]
                if panel.is_verified_hard_evidence(e, prof.arbitration.hard_evidence_types)]
        dissent.append(dict(role_id=rid, approach_id=item["approach_id"],
                            stance_summary=item["stance_summary"], risks=item["risks"],
                            normalized_weight=prof.normalized_weights()[rid],
                            evidence=item["evidence"], hard_evidence=hard))
    arb.update(status="ready_to_lock", decision="user_selected", target_role_id=target,
               adopted_approach=chosen["approach_id"], adopted_plan=chosen["recommended_plan"],
               minority_dissent=dissent, escalation_note=reason, rationale=reason)
    for field in ("invariants", "files_to_change"):
        arb[field] = panel._dedup_str_list(v for r in camp["roles"] for v in proposals[r][field])
    # Never let a web selection install a different verification command.
    panel._write_arbitration(ctx.root, st["panel_id"], st, arb)


def control(root, data):
    from . import mcp_server as m

    ctx = m.Context(root, "operator", None)
    pid = panel._validate_panel_id(data.get("id"))
    directory = m._panel_dir(ctx, pid)
    m.safe(root, directory / ".lock")
    if not directory.is_dir():
        raise ValueError("Unknown panel")
    with store.locked(directory):
        st = m._read_panel(ctx, pid)
        if data.get("revision") != revision(st):
            raise store.ConflictError("面板已更新，请确认轮次后重试。")
        action = data.get("action")
        target = data.get("target", "*")
        text = data.get("text", "")
        if not isinstance(text, str) or len(text) > 3000 or "\x00" in text:
            raise ValueError("请输入不超过 3000 字的内容。")
        text = text.strip()
        if text and m.redact(text) != text:
            raise ValueError("检测到可能的凭据，请先删除敏感信息。")
        prof = roles.WorkflowProfile.from_dict(st["profile"])
        ids = [a.role_id for a in prof.analysts]
        if target not in ["*", *ids]:
            raise ValueError("Unknown target")
        status = st["status"]
        log = st.setdefault("interventions", [])
        if len(log) >= 200:
            raise ValueError("Intervention history full")
        event = dict(id="q" + str(len(log) + 1), action=action, time=store.timestamp())
        if text:
            event.update(text=text, target=target)
        if action == "followup" and status == "spec_locked":
            pid = _follow_up(ctx, st, directory, event)
        elif st.get("spec") or status not in (*panel._R1_PHASES, "paused"):
            raise ValueError("此面板已关闭。")
        elif action == "stop":
            st.update(status="stopped", debate_id=uuid4().hex)
        elif action == "resume" and status == "paused":
            st["status"] = st.pop("paused_from")
        elif action == "decide" and status in ("ready_to_lock", "escalate_to_user"):
            if target not in ids or not text:
                raise ValueError("请选择模型并填写裁决理由。")
            log.append(event)
            _decide(ctx, directory, st, target, text)
            return pid
        elif action in ("ask", "pause", "extend", "weights"):
            phase = st.get("paused_from", status)
            n = prof.arbitration.min_debate_rounds
            if action == "extend":
                if n >= 5:
                    raise ValueError("最多五轮。")
                n += 1
                st["profile"]["arbitration"]["min_debate_rounds"] = n
                if text:
                    event["round"] = n
            elif action == "weights":
                values = data.get("weights")
                if (not isinstance(values, dict) or set(values) != set(ids)
                        or any(type(v) not in (float, int) or not 0 < v <= 100 for v in values.values())
                        or abs(sum(values.values()) - 100) > .0001):
                    raise ValueError("每项权重须大于零，合计须为 100%。")
                event["weights"] = values
                for row in st["profile"]["analysts"]:
                    row["weight"] = values[row["role_id"]] / 100
            if action in ("weights", "extend"):
                if phase not in ("collecting_r1", "collecting_round"):
                    if phase == "r2_challenge_required" or st.get("r2_challenges"):
                        raise ValueError("请先完成证据核验，保留已有裁决。")
                    st.update(arbitration=None, current_round=n if action == "extend" else None,
                              debate_id=uuid4().hex)
                    st["paused_from" if status == "paused" else "status"] = "collecting_round"
                elif phase == "collecting_round" and not st["current_round"] and action == "extend":
                    st["current_round"] = n
            if action == "ask" or (action == "pause" and text):
                if not text:
                    raise ValueError("请填写问题。")
                number = 2 if phase == "collecting_r1" else st.get("current_round")
                if number:
                    submitted = st["rounds"].get(str(number), {})
                    if (target == "*" and submitted) or target in submitted:
                        number += 1
                if not number or number > n:
                    raise ValueError("没有可投递的轮次，请使用「追加一轮」。")
                event["round"] = number
            if action == "pause":
                if status == "paused":
                    raise ValueError("Already paused")
                st.update(paused_from=status, status="paused", debate_id=uuid4().hex)
        else:
            raise ValueError("当前阶段不支持该操作。")
        log.append(event)
        panel.save_panel(root, pid, st)
        return pid
