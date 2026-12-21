"""Single-source-of-truth file-backed state machine for agent-relay."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
from copy import deepcopy
from pathlib import Path
import shutil
import sys
import tempfile
from uuid import uuid4

SCHEMA_VERSION = 2
REQUESTS = ("NEED_DECISION", "READY_FOR_REVIEW", "BLOCKED")
REPLIES = ("ANSWER", "REVISE", "ACCEPT", "ESCALATE")
ACTIONS = REQUESTS + REPLIES + ("PAUSE", "STOP")
VERIFY_POLICIES = ("off", "ask", "auto")
HELPER_POLICIES = ("off", "readonly", "worktree")
MAX_IDEMPOTENCY = 100


class ConflictError(ValueError):
    """Raised on optimistic-lock / stale revision / stale SHA conflicts (maps to HTTP 409)."""


    def __init__(self, message, *, code="CONFLICT", field=None):
        self.code, self.field = code, field
        super().__init__(message)


def bounded_text(value: str, limit: int = 12000) -> str:
    value = str(value).strip()
    if not 1 <= len(value) <= limit:
        raise ValueError(f"Expected 1–{limit} characters. Reference longer evidence by path.")
    return value


def read_body() -> str:
    raw = sys.stdin.read(12001)
    if len(raw) > 12000:
        raise ValueError("Input too long. Reference evidence by path.")
    return bounded_text(raw)


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def _normalize_steering_status(status: str | None) -> str:
    if not status or status == "pending":
        return "queued"
    if status == "delivered":
        return "injected"
    return status


def _steering_number(notes: list[dict]) -> int:
    ids = (str(item.get("id")) for item in notes)
    return max((int(sid[3:]) for sid in ids if sid.startswith("st-") and sid[3:].isdecimal()), default=0)


def _normalize_steering(state: dict) -> None:
    notes = state.get("steering", [])
    number = _steering_number(notes)
    for item in notes:
        if not item.get("id"):
            number += 1
            item["id"] = f"st-{number}"
        item["status"] = _normalize_steering_status(item.get("status"))


def inject_steering(state: dict, notes: list[dict], attempt_id: str, gate_seq: int) -> list[str]:
    """Record prompt delivery under the caller's board lock."""
    ids = []
    now = timestamp()
    for item in notes:
        if item["status"] != "queued":
            raise ConflictError("Only queued steering can be injected")
        item.update(status="injected", delivered_in_attempt=attempt_id, delivered_at=now,
                    delivered_gate_seq=gate_seq)
        ids.append(item["id"])
    audit(state, "steer_injected", attempt_id=attempt_id, ids=ids)
    return ids


def _bound_to(record: dict, delivery: dict) -> bool:
    return (record.get("delivery_seq") == delivery["seq"]
            and record.get("checkpoint_sha") == delivery.get("checkpoint_sha"))


def _has_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _resolved(item: dict, delivery: dict) -> bool:
    if item.get("status") not in ("injected", "addressed") or not _bound_to(item, delivery):
        return False
    decision = item.get("disposition")
    actor = item.get("disposed_by")
    if decision == "adopted":
        return actor == "worker" and _has_text(item.get("evidence"))
    if not _has_text(item.get("reason")):
        return False
    if decision == "waived":
        return actor in ("reviewer", "user")
    confirmation = item.get("confirmation")
    return (decision in ("rejected", "deferred") and actor == "worker"
            and isinstance(confirmation, dict) and _bound_to(confirmation, delivery)
            and confirmation.get("disposed_by") in ("reviewer", "user")
            and confirmation.get("disposition") == "confirmed"
            and _has_text(confirmation.get("reason")))


def unresolved_steering(state: dict, delivery: dict | None = None) -> list[dict]:
    """Include queued notes. After a revision, require evidence again for the next delivery."""
    if state.get("next") == "closed":
        return []
    if delivery is None and state.get("events") and state["events"][-1]["kind"] == "READY_FOR_REVIEW":
        delivery = state["events"][-1]
    return [item for item in state.get("steering", []) if item.get("status") != "cancelled"
            and (delivery is None or not _resolved(item, delivery))]


def _validate_dispositions(state: dict, actor: str, kind: str, entries: list[dict]) -> list[dict]:
    if not isinstance(entries, list):
        raise ValueError("Steering dispositions require a list")
    if not entries:
        return []
    if kind not in ("READY_FOR_REVIEW", "ACCEPT"):
        raise ValueError("Steering dispositions require READY_FOR_REVIEW or ACCEPT")
    last = state["events"][-1]
    notes = {item["id"]: item for item in state.get("steering", [])}
    allowed = ("adopted", "rejected", "deferred") if actor == "worker" else ("confirmed", "waived")
    seen = set()
    records = []
    for entry in entries:
        if not isinstance(entry, dict) or not _has_text(entry.get("id")):
            raise ValueError("Expected a steering JSON object with an id")
        sid = entry["id"]
        item = notes.get(sid)
        if (not item or item["status"] not in ("injected", "addressed")
                or (item.get("delivered_gate_seq") or 0) > last["seq"]):
            raise ConflictError(f"Steering {sid} must be injected before disposition")
        if sid in seen:
            raise ValueError(f"Duplicate steering disposition for {sid}")
        seen.add(sid)
        decision = entry.get("disposition")
        if decision not in allowed:
            raise ValueError(f"{actor} steering disposition must be one of {allowed}")
        field = "evidence" if decision == "adopted" else "reason"
        if set(entry) != {"id", "disposition", field} or not _has_text(entry.get(field)):
            raise ValueError(f"Expected only id, disposition and non-empty {field} for {sid}")
        if decision == "confirmed" and (
            item.get("disposition") not in ("rejected", "deferred") or not _bound_to(item, last)
        ):
            raise ConflictError(f"Only a current rejection or deferral can be confirmed for {sid}")
        records.append({**entry, field: bounded_text(entry[field]), "disposed_by": actor})
    return records


def _bind_dispositions(state: dict, records: list[dict], delivery: dict) -> None:
    notes = {item["id"]: item for item in state.get("steering", [])}
    for record in records:
        record.update(delivery_seq=delivery["seq"], checkpoint_sha=delivery.get("checkpoint_sha"))
        item = notes[record["id"]]
        if record["disposition"] == "confirmed":
            item["confirmation"] = record
        else:
            for field in ("confirmation", "reason", "evidence"):
                item.pop(field, None)
            item.update(record)


def pending_steering(state: dict) -> list[dict]:
    return [s for s in state.get("steering", []) if _normalize_steering_status(s.get("status", "")) == "queued"]


def latest_delivery_event(state: dict) -> dict | None:
    for ev in reversed(state.get("events", [])):
        if ev.get("kind") == "READY_FOR_REVIEW":
            return ev
    return None


def verify_digest(cmd: str, policy: str, timeout_sec: int) -> str:
    payload = json.dumps({"cmd": cmd, "policy": policy, "timeout_sec": timeout_sec}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def verification_for_sha(state: dict, sha: str | None) -> dict | None:
    if not sha:
        return None
    for item in reversed(state.get("verifications", [])):
        if item.get("checkpoint_sha") == sha and current_verification(state, item):
            return item
    return None


def board(state: dict) -> str:
    latest = state["events"][-1]
    parts = [
        f"# {state['id']}",
        f"NEXT_TURN: {state['next']} · #{latest['seq']} {latest['kind']}",
        f"Feedback {state['used']}/{state['limit']} · Worker: {state['worker']} · Reviewer: {state['reviewer']}",
    ]
    if state.get("issue"):
        parts.append(f"ISSUE: {state['issue']}")
    wpart = (state.get("participants") or {}).get("worker") or {}
    sess_bits = []
    if wpart.get("session_origin"):
        sess_bits.append(f"origin={wpart['session_origin']}")
    if wpart.get("session_id"):
        sess_bits.append(f"sid={wpart['session_id']}")
    if wpart.get("fork_from_session"):
        sess_bits.append(f"fork_from={wpart['fork_from_session']}")
    if wpart.get("forked_from_session"):
        sess_bits.append(f"forked_from={wpart['forked_from_session']}")
    if isinstance(state.get("partner"), dict):
        pm = state["partner"]
        sess_bits.append(f"partner={pm.get('owner_id', '-')}({pm.get('kind', 'main')})")
    if sess_bits:
        parts.append("Session: " + " · ".join(sess_bits))
    queued = pending_steering(state)
    unresolved = unresolved_steering(state)
    if state.get("steering"):
        lines = [f"Steering ({len(queued)} queued, {len(unresolved)} unresolved):"]
        for s in unresolved:
            lines.append(f"- [{s['id']} {s['status']}] {s['body']}")
        parts.append("\n".join(lines))
    for attempt in state.get("attempts", []):
        if attempt["status"] == "running":
            parts.append(f"Active attempt {attempt['attempt_id']} PID {attempt.get('pid')}")
    helpers = state.get("helpers", {})
    if helpers:
        hlines = [f"Helpers ({len(helpers)}):"]
        for name, h in helpers.items():
            hlines.append(f"- {name} [{h['provider']}/{h['workspace_mode']}] status={h['status']} landed={h.get('landed', False)}")
        parts.append("\n".join(hlines))
    verifs = state.get("verifications", [])
    if verifs:
        v = verifs[-1]
        parts.append(
            f"Verification {v['verify_id']} · sha={str(v.get('checkpoint_sha') or '')[:8]} · "
            f"policy={v['policy']} · status={v['status']}"
        )
    if ws := state.get("workspace"):
        extra = f" · accepted={ws['accepted_sha'][:8]}" if ws.get("accepted_sha") else ""
        parts.append(f"Workspace {ws['lifecycle']}{extra} · {ws.get('worktree_path', ws.get('root'))}")
        for cp in state.get("checkpoints", []):
            sha_s = f" ({cp['commit'][:8]})" if cp.get("commit") else ""
            parts.append(f"Checkpoint {cp['rev']}{sha_s} · {cp['review']}")
    for ev in state["events"]:
        sha_tag = f" · sha={ev['checkpoint_sha'][:8]}" if ev.get("checkpoint_sha") else ""
        parts.extend([
            f"## {ev['seq']} · {ev['actor']} · {ev['kind']}{sha_tag} · {ev['time']}",
            ev["body"],
        ])
    return "\n\n".join(parts) + "\n"


def commit(run: Path, state: dict) -> None:
    _normalize_steering(state)
    atomic_write(run / "state.json", json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    atomic_write(run / "board.md", board(state))


def load(run: Path) -> dict:
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    _normalize_steering(state)
    return state


@contextmanager
def locked(run: Path, name: str = ".lock", nonblocking: bool = False):
    run = Path(run)
    run.mkdir(parents=True, exist_ok=True)
    with (run / name).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield


def event(seq: int, actor: str, kind: str, body: str, **extra) -> dict:
    ev = dict(seq=seq, time=timestamp(), actor=actor, kind=kind, body=bounded_text(body))
    ev.update({k: v for k, v in extra.items() if v is not None})
    return ev


def audit(state: dict, kind: str, **details) -> None:
    log = state.setdefault("runtime_log", [])
    log.append(dict(seq=len(log) + 1, time=timestamp(), kind=kind, **details))


def _check_idempotency(state, request_id, operation, **params):
    if request_id is None:
        return None
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 512:
        raise ValueError("Invalid request_id")
    raw = json.dumps([operation, params], sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    cache = state.setdefault("idempotency", {})
    if request_id in cache:
        receipt = cache[request_id]
        if receipt.get("sha256") != digest:
            raise ConflictError("Request parameters changed", code="IDEMPOTENCY_CONFLICT", field="request_id")
        if "result" not in receipt:
            raise ConflictError("Inspect the pending operation", code="REQUEST_IN_PROGRESS", field="request_id")
        return receipt["result"]
    completed = [k for k,v in cache.items() if "result" in v or "sha256" not in v]
    for old in completed[:1-MAX_IDEMPOTENCY]:
        del cache[old]
    cache[request_id] = dict(sha256=digest, started_at=timestamp())
    return None


def _record_idempotency(state, request_id, result):
    if request_id:
        state["idempotency"][request_id]["result"] = deepcopy(result)


def active_attempts(state):
    return [a for a in state.get("attempts", []) if a["status"] in ("running", "claimed")]


def current_verification(state, v):
    last = state["events"][-1]
    return (last["kind"] == "READY_FOR_REVIEW" and v.get("delivery_seq") == last["seq"]
            and v.get("checkpoint_sha") == last.get("checkpoint_sha"))


def reconcile_verifications(run, state):
    """Called with the board locked. A lost owner cannot publish a reliable result."""
    from .runtime import pid_identity
    changed = False
    for record in state.get("verifications", []):
        if record.get("status") != "running":
            continue
        attempt = (record.get("attempts") or [{}])[-1]
        pid = attempt.get("owner_pid")
        if pid and attempt.get("owner_start") and pid_identity(pid) == attempt["owner_start"]:
            continue
        record.update(status="unknown", outcome="unknown", finished_at=timestamp(), exit_code=None)
        attempt.update(status="unknown", outcome="unknown", finished_at=record["finished_at"])
        key = attempt.get("request_id")
        receipt = state.get("idempotency", {}).get(key)
        if receipt is not None and "result" not in receipt:
            receipt["result"] = dict(deepcopy(record), executed=False)
        audit(state, "verify_unknown", verify_id=record["verify_id"],
              reason="Owner lost. Inspect verifier and logs before explicitly approving a rerun.")
        changed = True
    if changed:
        commit(run, state)


def _sync_partner_on_close(run: Path, state: dict) -> None:
    pmeta = state.get("partner")
    if not isinstance(pmeta, dict) or not pmeta.get("owner_id"):
        return
    from . import config, partner as partner_mod

    p_root = Path(pmeta["partner_root"]) if pmeta.get("partner_root") else config.partner_root()
    wpart = (state.get("participants") or {}).get("worker") or {}
    sid = wpart.get("session_id") or state.get("session_id")
    if not isinstance(sid, str) or not sid.strip() or sid.startswith("-"):
        sid = None
    kind = pmeta.get("kind") or ("fork" if wpart.get("session_origin") == "partner_fork" else "main")
    slot = str(pmeta.get("slot") or partner_mod.DEFAULT_SLOT)
    try:
        partner_mod.record_finish(
            p_root,
            str(pmeta["owner_id"]),
            kind=kind,
            session_id=sid,
            relay_run=str(Path(run).resolve()),
            slot=slot,
        )
    except (OSError, ValueError):
        pass


def init_run(
    *,
    root: Path,
    wt_root: Path,
    brief: str,
    worker: str,
    reviewer: str,
    participants: dict,
    runtime_config: dict | None,
    limit: int = 3,
    agy_reviewer: str | None = None,
    verify_policy: str = "off",
    verify_cmd: str | None = None,
    verify_timeout: int = 300,
    helper_policy: str = "off",
    max_helpers_concurrent: int = 3,
    max_helpers_total: int = 6,
    helper_timeout: int = 600,
    repo: Path | None = None,
    worker_cwd: Path | None = None,
    worktree: bool = False,
    from_head: bool = False,
    min_free_gib: float = 1.0,
    scope_files: list[str] | None = None,
    partner: dict | None = None,
) -> Path:
    from . import checkpoint

    if limit < 0:
        raise ValueError("--limit must be nonnegative")
    if verify_policy not in VERIFY_POLICIES:
        raise ValueError(f"Invalid --verify-policy: {verify_policy}")
    if verify_policy != "off" and not (verify_cmd and verify_cmd.strip()):
        raise ValueError("--verify-cmd is required when --verify-policy is ask or auto")
    if helper_policy not in HELPER_POLICIES:
        raise ValueError(f"Invalid --helper-policy: {helper_policy}")

    brief = bounded_text(brief)
    parts_copy = json.loads(json.dumps(participants)) if isinstance(participants, dict) else {}
    wpart = parts_copy.get("worker")
    if isinstance(wpart, dict):
        wpart.setdefault("session_id", None)
        wpart.setdefault("fork_from_session", None)
        wpart.setdefault("forked_from_session", None)
        wpart.setdefault("session_origin", None)
    # Use a stable spelling for absolute checkpoint and attempt references
    # even when a caller enters through a temporary-directory alias.
    run = root.parent.resolve() / root.name / str(uuid4())
    run.mkdir(parents=True, mode=0o700)
    state = dict(
        schema_version=SCHEMA_VERSION,
        id=run.name,
        worker=worker,
        reviewer=reviewer,
        agy_reviewer=agy_reviewer,
        participants=parts_copy,
        limit=limit,
        used=0,
        next="worker",
        events=[event(1, "user", "BRIEF", brief)],
        steering=[],
        verifications=[],
        helpers={},
        verify_config=dict(
            policy=verify_policy,
            cmd=verify_cmd.strip() if verify_cmd else None,
            timeout_sec=int(verify_timeout),
            config_digest=verify_digest(verify_cmd.strip(), verify_policy, int(verify_timeout))
            if verify_cmd and verify_policy != "off"
            else None,
        ),
        helper_policy=dict(
            mode=helper_policy,
            max_concurrent=max(1, int(max_helpers_concurrent)),
            max_total=max(1, int(max_helpers_total)),
            timeout_sec=max(10, int(helper_timeout)),
        ),
        runtime_log=[],
        idempotency={},
    )
    if isinstance(wpart, dict) and wpart.get("session_id"):
        state["session_id"] = wpart["session_id"]
    if partner is not None:
        state["partner"] = partner
    if runtime_config:
        state.update(config=runtime_config, attempts=[])
    else:
        state["attempts"] = []
    state["scope_root"] = str((repo or worker_cwd or Path.cwd()).resolve())
    try:
        with locked(run):
            if worktree or scope_files:
                checkpoint.initialize(
                    repo=repo,
                    worker_cwd=worker_cwd,
                    worktree=worktree,
                    from_head=from_head,
                    min_free_gib=min_free_gib,
                    scope_files=scope_files or [],
                    state=state,
                    worktree_root=wt_root,
                )
            commit(run, state)
    except Exception:
        if not (run / "state.json").exists():
            ws = state.get("workspace", {})
            if ws.get("mode") == "git" and ws.get("worktree_path"):
                try:
                    checkpoint.git(ws["repo"], "worktree", "remove", "--force", ws["worktree_path"])
                except Exception:
                    pass
            shutil.rmtree(run, ignore_errors=True)
        raise
    return run


def post_event(
    run: Path,
    *,
    actor: str,
    at: int,
    kind: str,
    body: str,
    red: bool = False,
    unbaselined: list[str] | None = None,
    kill: bool = False,
    grace: float = 5.0,
    expected_sha: str | None = None,
    steer_dispositions: list[dict] | None = None,
    request_id: str | None = None,
) -> dict:
    body = bounded_text(body)
    if kill and kind not in ("PAUSE", "STOP"):
        raise ValueError("--kill applies only to PAUSE or STOP")
    to_kill_attempts = []
    to_kill_helpers = []
    closed_state = None
    with locked(run):
        state = load(run)
        cached = _check_idempotency(state, request_id, "post",
                                    actor=actor, at=at, kind=kind, body=body, red=red,
                                    unbaselined=unbaselined, kill=kill, grace=grace,
                                    expected_sha=expected_sha, steer_dispositions=steer_dispositions)
        if cached is not None:
            return cached
        last = state["events"][-1]
        if at != last["seq"] or state["next"] == "closed":
            raise ConflictError("Stale or closed handoff", code="STALE_REVISION", field="at")
        if expected_sha is not None:
            cur_sha = last.get("checkpoint_sha") or (state.get("workspace") or {}).get("current")
            if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", expected_sha) or cur_sha != expected_sha:
                raise ConflictError("Checkpoint SHA changed", code="SHA_MISMATCH", field="expected_sha")
        records = []
        if steer_dispositions is not None:
            records = _validate_dispositions(state, actor, kind, steer_dispositions)
        if red and kind not in REQUESTS:
            raise ValueError("--red applies to worker requests")
        if actor == "user" and kind in ("PAUSE", "STOP"):
            target = "user" if kind == "PAUSE" else "closed"
        elif actor != state["next"]:
            raise ConflictError(f"Next turn belongs to {state['next']}")
        elif actor == "worker" and kind in REQUESTS:
            target = "user" if red or kind == "BLOCKED" else "reviewer"
        elif actor in ("reviewer", "user") and kind in REPLIES:
            if actor == "reviewer":
                if kind == "ACCEPT" and last["kind"] != "READY_FOR_REVIEW":
                    raise ValueError("Acceptance requires a delivery for review")
                if kind == "ANSWER" and last["kind"] != "NEED_DECISION":
                    raise ValueError("Use REVISE or ACCEPT for a review")
                if kind in ("ANSWER", "REVISE"):
                    if state["used"] >= state["limit"]:
                        kind = "ESCALATE"
                        body = ("Feedback limit reached; escalating recommendation to user.\n" + body)[:12000]
                    else:
                        state["used"] += 1
            if actor == "user" and kind == "ACCEPT" and last["kind"] != "READY_FOR_REVIEW":
                raise ValueError("Use STOP to close without an accepted delivery")
            if kind == "ACCEPT":
                if records:
                    _bind_dispositions(state, records, last)
                unresolved = unresolved_steering(state, last)
                if unresolved:
                    ids = ", ".join(item["id"] for item in unresolved)
                    raise ConflictError(
                        f"Unresolved steering: {ids}. Send REVISE, clear obsolete queued notes, "
                        "or use --steer-disposition to confirm or waive delivered notes."
                    )
                vcfg = state.get("verify_config") or {}
                delivery_sha = last.get("checkpoint_sha")
                if vcfg.get("policy") in ("ask", "auto") and delivery_sha:
                    vrec = verification_for_sha(state, delivery_sha)
                    if not vrec or vrec.get("status") not in ("pass", "waived"):
                        st_label = vrec["status"] if vrec else "missing"
                        raise ConflictError(
                            f"Verification gate ({vcfg['policy']}) not satisfied for checkpoint "
                            f"{delivery_sha[:8]} (status={st_label}). Approve/pass or waive first."
                        )
            target = {"ACCEPT": "closed", "ESCALATE": "user"}.get(kind, "worker")
        else:
            raise ValueError("Invalid event for this role and turn")

        extra = {}
        if unbaselined and (kind != "READY_FOR_REVIEW" or state.get("workspace", {}).get("mode") != "files"):
            raise ValueError("--unbaselined requires a registered file delivery")
        ws = state.get("workspace")
        if ws:
            if kind == "READY_FOR_REVIEW":
                from . import checkpoint

                _, meta = checkpoint.capture(run, state, last["seq"] + 1, body, unbaselined or [])
                extra["checkpoint_rev"] = meta["rev"]
                if meta.get("commit"):
                    extra["checkpoint_sha"] = meta["commit"]
            elif kind == "ACCEPT":
                accepted_sha = last.get("checkpoint_sha")
                accepted_rev = last.get("checkpoint_rev")
                if accepted_sha:
                    extra["accepted_sha"] = accepted_sha
                    ws["accepted_sha"] = accepted_sha
                if accepted_rev is not None:
                    ws["accepted_rev"] = accepted_rev
                if ws["lifecycle"] == "active":
                    ws.update(lifecycle="accepted", updated=timestamp())
            elif kind == "STOP" and ws["lifecycle"] == "active":
                ws.update(lifecycle="stopped", updated=timestamp())

        entry = event(last["seq"] + 1, actor, kind, body, **extra)
        if records:
            if kind == "READY_FOR_REVIEW":
                _bind_dispositions(state, records, entry)
            entry["steer_dispositions"] = records
        state["events"].append(entry)
        state.pop("issue", None)
        state["next"] = target

        # Legacy receipt marker only. Acceptance checks delivery-bound dispositions.
        if kind == "READY_FOR_REVIEW":
            for item in state.get("steering", []):
                if _normalize_steering_status(item.get("status", "")) == "injected":
                    if (item.get("delivered_gate_seq") or 0) <= at:
                        item["status"] = "addressed"
                        item["addressed_at_seq"] = entry["seq"]

        # Create out-of-lock verification request on READY_FOR_REVIEW if verify policy enabled
        vcfg = state.get("verify_config") or {}
        if kind == "READY_FOR_REVIEW" and vcfg.get("policy") in ("ask", "auto") and extra.get("checkpoint_sha"):
            verifs = state.setdefault("verifications", [])
            vid = f"v-{len(verifs) + 1}"
            verifs.append(
                dict(
                    verify_id=vid,
                    delivery_seq=entry["seq"],
                    checkpoint_sha=extra["checkpoint_sha"],
                    cmd=vcfg["cmd"],
                    timeout_sec=vcfg["timeout_sec"],
                    policy=vcfg["policy"],
                    config_digest=vcfg["config_digest"],
                    status="pending_approval" if vcfg["policy"] == "ask" else "queued",
                    created_at=timestamp(),
                    approved_by="preauthorized" if vcfg["policy"] == "auto" else None,
                    approved_at=timestamp() if vcfg["policy"] == "auto" else None,
                    attempts=[],
                    outcome=None,
                    exit_code=None,
                    log_path=None,
                    finished_at=None,
                    waived_reason=None,
                )
            )
            audit(state, "verify_requested", verify_id=vid, sha=extra["checkpoint_sha"][:8], policy=vcfg["policy"])

        if kind in ("STOP", "PAUSE"):
            audit(state, kind, gate_seq=at)
            for attempt in state.get("attempts", []):
                if attempt["status"] == "claimed":
                    attempt["status"] = "aborted_before_start"
                elif attempt["status"] == "running" and kill:
                    to_kill_attempts.append(dict(attempt))
            if kill:
                for h in state.get("helpers", {}).values():
                    if h.get("status") == "running":
                        to_kill_helpers.append(dict(h))

        result = dict(next=target, event=entry)
        if state.get("config"):
            result["running"] = [a["pid"] for a in state.get("attempts", []) if a["status"] == "running"]
        if not (to_kill_attempts or to_kill_helpers):
            _record_idempotency(state, request_id, result)
        if target == "closed" and state.get("partner"):
            closed_state = json.loads(json.dumps(state))
        commit(run, state)

    if to_kill_attempts or to_kill_helpers:
        from . import runtime

        cancelled = [runtime.terminate_process(a, grace=grace) for a in to_kill_attempts]
        cancelled_helpers = [runtime.terminate_process(h, grace=grace) for h in to_kill_helpers]
        with locked(run):
            state = load(run)
            term_ids = {c["id"] for c in cancelled if c["terminated"]}
            for attempt in state.get("attempts", []):
                if attempt["attempt_id"] in term_ids:
                    attempt["cancelled"] = True
            term_h = {c["id"] for c in cancelled_helpers if c["terminated"]}
            for h in state.get("helpers", {}).values():
                if h["helper_id"] in term_h:
                    h["status"] = "cancelled"
                    h["finished_at"] = timestamp()
            audit(state, "hard_cancel", attempts=cancelled, helpers=cancelled_helpers)
            result.update(cancelled=cancelled, cancelled_helpers=cancelled_helpers)
            _record_idempotency(state, request_id, result)
            commit(run, state)
    if closed_state is not None:
        _sync_partner_on_close(run, closed_state)
    return result


def cancel_run(
    run: Path,
    *,
    action: str = "PAUSE",
    grace: float = 5.0,
    body: str = "Cancelled by user",
    expected_attempt_id: str | None = None,
    hard_kill: bool = True,
    require_attempt: bool = False,
    expected_revision: int | None = None,
    request_id: str | None = None,
) -> dict:
    from . import runtime

    to_kill_attempts = []
    to_kill_helpers = []
    closed_state = None
    with locked(run):
        state = load(run)
        cached = _check_idempotency(state, request_id, "cancel",
                                    action=action, grace=grace, body=body, expected_attempt_id=expected_attempt_id, hard_kill=hard_kill,
                                    require_attempt=require_attempt,
                                    **({"expected_revision": expected_revision} if expected_revision is not None else {}))
        if cached is not None:
            return cached
        last = state["events"][-1]
        if expected_revision is not None and last["seq"] != expected_revision:
            raise ConflictError("Gate changed before cancellation", code="STALE_REVISION", field="expected_revision")
        ids = [a["attempt_id"] for a in active_attempts(state)]
        if ((expected_attempt_id is not None and ids != [expected_attempt_id])
                or (require_attempt and ids and not expected_attempt_id)):
            raise ConflictError("Active attempt changed", code="ATTEMPT_MISMATCH", field="expected_attempt_id")
        transitioned = False
        if state["next"] != "closed" and (action == "STOP" or state["next"] != "user"):
            target = "closed" if action == "STOP" else "user"
            entry = event(last["seq"] + 1, "user", action, body)
            if ws := state.get("workspace"):
                if action == "STOP" and ws["lifecycle"] == "active":
                    ws.update(lifecycle="stopped", updated=timestamp())
            state["events"].append(entry)
            state.pop("issue", None)
            state["next"] = target
            transitioned = True
            audit(state, action, gate_seq=last["seq"])
        for attempt in state.get("attempts", []):
            if attempt["status"] == "claimed":
                attempt["status"] = "aborted_before_start"
            elif attempt["status"] == "running" and hard_kill:
                to_kill_attempts.append(dict(attempt))
        if hard_kill:
            for h in state.get("helpers", {}).values():
                if h.get("status") == "running":
                    to_kill_helpers.append(dict(h))
        rev = state["events"][-1]["seq"]
        nxt = state["next"]
        if transitioned and nxt == "closed" and state.get("partner"):
            closed_state = json.loads(json.dumps(state))
        commit(run, state)

    cancelled = [runtime.terminate_process(a, grace=grace) for a in to_kill_attempts] if hard_kill else []
    cancelled_helpers = [runtime.terminate_process(h, grace=grace) for h in to_kill_helpers] if hard_kill else []
    result = dict(
        run=str(run),
        action=action,
        hard_kill=hard_kill,
        transitioned=transitioned,
        next=nxt,
        revision=rev,
        cancelled=cancelled,
        cancelled_helpers=cancelled_helpers,
        note="Dispatch stopped. Local process tree signals recorded above; remote jobs if any must be cancelled separately.",
    )
    with locked(run):
        state = load(run)
        if cancelled or cancelled_helpers:
            term_ids = {c["id"] for c in cancelled if c["terminated"]}
            for attempt in state.get("attempts", []):
                if attempt["attempt_id"] in term_ids:
                    attempt["cancelled"] = True
            term_h = {c["id"] for c in cancelled_helpers if c["terminated"]}
            for h in state.get("helpers", {}).values():
                if h["helper_id"] in term_h:
                    h["status"] = "cancelled"
                    h["finished_at"] = timestamp()
            audit(state, "hard_cancel", attempts=cancelled, helpers=cancelled_helpers)
        _record_idempotency(state, request_id, result)
        commit(run, state)
    if closed_state is not None:
        _sync_partner_on_close(run, closed_state)
    return result


def steer_add(
    run: Path,
    body: str,
    *,
    actor: str = "user",
    resume: bool = False,
    expected_revision: int | None = None,
    request_id: str | None = None,
) -> dict:
    text = bounded_text(body)
    with locked(run):
        state = load(run)
        cached = _check_idempotency(state, request_id, "steer",
                                    actor=actor, resume=resume, expected_revision=expected_revision, body=body)
        if cached is not None:
            return cached
        if state["next"] == "closed":
            raise ConflictError("Cannot steer a closed run")
        last = state["events"][-1]
        if expected_revision is not None and last["seq"] != expected_revision:
            raise ConflictError("Gate changed before steering", code="STALE_REVISION", field="expected_revision")
        queue = state.setdefault("steering", [])
        sid = f"st-{_steering_number(queue) + 1}"
        entry = dict(
            id=sid,
            time=timestamp(),
            actor=actor,
            body=text,
            status="queued",
            delivered_in_attempt=None,
            delivered_at=None,
            delivered_gate_seq=None,
            addressed_at_seq=None,
        )
        queue.append(entry)
        audit(state, "steer", steer_id=sid, preview=text[:120])
        resumed = False
        if resume:
            if state["next"] != "user":
                raise ConflictError(f"Cannot resume when next={state['next']} (expected user).")
            ev = event(last["seq"] + 1, "user", "ANSWER", f"Resume and incorporate queued steering [{sid}]:\n{text}")
            state["events"].append(ev)
            state.pop("issue", None)
            state["next"] = "worker"
            resumed = True
        result = dict(
            run=str(run),
            steering=entry,
            pending_count=len(pending_steering(state)),
            next=state["next"],
            revision=state["events"][-1]["seq"],
            resumed=resumed,
        )
        _record_idempotency(state, request_id, result)
        commit(run, state)
        return result


def steer_clear(run: Path, target: str, *, request_id: str | None = None) -> dict:
    with locked(run):
        state = load(run)
        cached = _check_idempotency(state, request_id, "steer_clear",
                                    target=target)
        if cached is not None:
            return cached
        queue = state.setdefault("steering", [])
        cleared = []
        for item in queue:
            if _normalize_steering_status(item.get("status", "")) != "queued":
                continue
            if target == "all" or item.get("id") == target:
                item["status"] = "cancelled"
                item["cancelled_at"] = timestamp()
                item["cancelled_by"] = "user"
                cleared.append(item["id"])
        if not cleared:
            raise ConflictError(f"No queued steering note matching {target!r}")
        audit(state, "steer_clear", cleared=cleared)
        result = dict(run=str(run), cleared=cleared, pending_count=len(pending_steering(state)))
        _record_idempotency(state, request_id, result)
        commit(run, state)
        return result


def verify_approve(
    run: Path,
    verify_id: str,
    *,
    expected_sha: str,
    approver: str = "user",
    request_id: str | None = None,
) -> dict:
    with locked(run):
        state = load(run)
        reconcile_verifications(run, state)
        cached = _check_idempotency(state, request_id, "verify_approve",
                                    verify_id=verify_id, expected_sha=expected_sha, approver=approver)
        if cached is not None:
            return cached
        if state["next"] == "closed":
            raise ConflictError("Cannot approve verification on a closed run")
        v = next((x for x in state.get("verifications", []) if x["verify_id"] == verify_id), None)
        if not v:
            raise ValueError(f"Unknown verification ID: {verify_id}")
        if not current_verification(state, v):
            raise ConflictError("Verification belongs to a stale checkpoint SHA")
        if v["checkpoint_sha"] != expected_sha:
            raise ConflictError(f"Verification SHA mismatch (expected {expected_sha}, actual {v['checkpoint_sha']})")
        latest_del = latest_delivery_event(state)
        if not latest_del or latest_del.get("checkpoint_sha") != expected_sha:
            raise ConflictError("Verification belongs to a stale checkpoint SHA")
        if v["status"] in ("queued", "running", "pass"):
            result = dict(run=str(run), verification=dict(v), changed=False)
            _record_idempotency(state, request_id, result)
            commit(run, state)
            return result
        if v["status"] not in ("pending_approval", "unknown", "env_error", "timeout", "test_failed"):
            raise ConflictError(f"Cannot approve verification in status={v['status']}")
        if v["status"] == "unknown":
            from .runtime import pid_identity
            att = (v.get("attempts") or [{}])[-1]
            if approver.startswith("mcp:") or (att.get("pid_start") and pid_identity(att.get("pid")) == att["pid_start"]):
                raise ConflictError("Inspect the interrupted verifier before manual approval")
        v["status"] = "queued"
        v["approved_by"] = approver
        v["approved_at"] = timestamp()
        audit(state, "verify_approved", verify_id=verify_id, sha=expected_sha[:8], approver=approver)
        result = dict(run=str(run), verification=dict(v), changed=True)
        _record_idempotency(state, request_id, result)
        commit(run, state)
        return result


def verify_waive(
    run: Path,
    verify_id: str,
    *,
    expected_sha: str,
    reason: str,
    approver: str = "user",
    request_id: str | None = None,
) -> dict:
    reason = bounded_text(reason, limit=2000)
    with locked(run):
        state = load(run)
        reconcile_verifications(run, state)
        cached = _check_idempotency(state, request_id, "verify_waive",
                                    verify_id=verify_id, expected_sha=expected_sha, approver=approver, reason=reason)
        if cached is not None:
            return cached
        if state["next"] == "closed":
            raise ConflictError("Cannot waive verification on a closed run")
        v = next((x for x in state.get("verifications", []) if x["verify_id"] == verify_id), None)
        if not v:
            raise ValueError(f"Unknown verification ID: {verify_id}")
        if not current_verification(state, v):
            raise ConflictError("Verification belongs to a stale checkpoint SHA")
        if v["checkpoint_sha"] != expected_sha:
            raise ConflictError(f"Verification SHA mismatch (expected {expected_sha}, actual {v['checkpoint_sha']})")
        if v["status"] in ("running", "pass"):
            raise ConflictError("Cannot waive a running or passed verification")
        v["status"] = "waived"
        v["waived_reason"] = reason
        v["approved_by"] = approver
        v["approved_at"] = timestamp()
        audit(state, "verify_waived", verify_id=verify_id, sha=expected_sha[:8], reason=reason[:120])
        result = dict(run=str(run), verification=dict(v))
        _record_idempotency(state, request_id, result)
        commit(run, state)
        return result


def snapshot(state: dict, after: int = 0) -> dict:
    return {
        **state,
        "events": [e for e in state["events"] if e["seq"] > after],
        "revision": state["events"][-1]["seq"],
    }
