"""Bounded-I/O read-only observability for agent-relay runs, helpers, verifications, and multi-CLI streams."""
from datetime import datetime, timezone
import json
import re
from .verification import redact
from pathlib import Path
import subprocess
import time

from . import checkpoint, providers, runtime
from .store import active_attempts, latest_delivery_event, load, pending_steering, unresolved_steering

_STREAM_CACHE: dict[str, dict] = {}


def _safe_output(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_safe_output(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_output(item) for key, item in value.items()}
    return value


def _parse_iso(ts: str | None):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _elapsed_sec(start_ts: str | None, end_ts: str | None = None) -> int | None:
    start = _parse_iso(start_ts)
    if not start:
        return None
    end = _parse_iso(end_ts) if end_ts else datetime.now(timezone.utc)
    if not end:
        return None
    return max(0, int((end - start).total_seconds()))


def _fmt_duration(sec: int | None) -> str:
    if sec is None:
        return "-"
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _clip(text, limit: int = 100) -> str:
    text = " ".join(redact(str(text or "")).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _read_bounded(path: Path, max_bytes: int = 200000) -> dict | None:
    """Strictly bounded disk read: never reads more than max_bytes + 1 bytes."""
    p = Path(path)
    if not p.exists():
        return None
    try:
        total_size = p.stat().st_size
        with p.open("rb") as f:
            raw = f.read(max_bytes + 1)
        truncated = len(raw) > max_bytes or total_size > max_bytes
        text = raw[:max_bytes].decode("utf-8", errors="replace")
        return dict(path=str(p), size=total_size, truncated=truncated, text=redact(text))
    except OSError:
        return None


def _stderr_tail(path: Path, lines: int = 10, max_bytes: int = 16384) -> list[str]:
    """Read only the last max_bytes of stderr.log to guarantee bounded I/O."""
    p = Path(path)
    if not p.exists():
        return []
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read(max_bytes).decode("utf-8", errors="replace")
        if size > max_bytes:
            raw = raw.partition("\n")[2]
        return [l for l in redact(raw).splitlines() if l.strip()][-lines:]
    except OSError:
        return []


def _summarize_event(obj: dict) -> tuple[str, str]:
    etype = obj.get("type", "unknown")
    # Codex JSONL events
    if etype == "thread.started":
        return "thread", f"started thread {obj.get('thread_id', '?')}"
    if etype == "turn.started":
        return "turn", "turn started"
    if etype == "turn.completed":
        u = obj.get("usage") or {}
        parts = []
        if u.get("input_tokens") is not None:
            parts.append(f"in={u['input_tokens']}")
        if u.get("cached_input_tokens"):
            parts.append(f"cached={u['cached_input_tokens']}")
        if u.get("output_tokens") is not None:
            parts.append(f"out={u['output_tokens']}")
        return "turn", "turn completed" + (f" ({', '.join(parts)})" if parts else "")
    if etype in ("turn.failed", "error"):
        msg = obj.get("message") or (obj.get("error") or {}).get("message") or json.dumps(obj, ensure_ascii=False)
        return "error", _clip(msg, 120)
    # Claude Code / DeepSeek / GLM / Kimi stream-json events
    if etype == "system" and obj.get("subtype") == "init":
        return "thread", f"init {obj.get('model', '?')} ({str(obj.get('session_id', '?'))[:8]})"
    if etype == "assistant" and isinstance(obj.get("message"), dict):
        content = obj["message"].get("content") or []
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "tool_use":
                tname = blk.get("name", "tool")
                inp = blk.get("input") or {}
                if tname == "Bash":
                    return "cmd", _clip(inp.get("command", ""), 95)
                if tname in ("Edit", "Write", "MultiEdit"):
                    return "file", _clip(inp.get("file_path") or inp.get("path") or tname, 95)
                return "tool", f"{tname}: {_clip(json.dumps(inp, ensure_ascii=False), 80)}"
            if btype == "text" and blk.get("text"):
                return "msg", _clip(blk["text"], 110)
            if btype == "thinking" and blk.get("thinking"):
                return "think", _clip(blk["thinking"], 90)
        return "msg", "(assistant update)"
    if etype == "result":
        u = obj.get("usage") or {}
        if obj.get("is_error"):
            return "error", _clip(obj.get("result") or "provider error", 120)
        return "turn", f"completed (in={u.get('input_tokens', 0)}, out={u.get('output_tokens', 0)})"
    # Codex item events
    item = obj.get("item")
    if isinstance(item, dict):
        itype = item.get("type", "item")
        status = item.get("status")
        if itype == "command_execution":
            cmd = _clip(item.get("command", ""), 90)
            rc = item.get("exit_code")
            suffix = f" [exit={rc}]" if rc is not None else (f" [{status}]" if status else "")
            return "cmd", f"{cmd}{suffix}"
        if itype == "file_change":
            changes = item.get("changes") or []
            paths = [c.get("path", "") for c in changes if isinstance(c, dict) and c.get("path")]
            if not paths and item.get("path"):
                paths = [item["path"]]
            return "file", ", ".join(paths[:5]) + (f" (+{len(paths) - 5})" if len(paths) > 5 else "")
        if itype == "mcp_tool_call":
            tool = item.get("tool") or item.get("name") or "mcp"
            return "mcp", f"{tool} [{status or etype}]"
        if itype == "agent_message":
            return "msg", _clip(item.get("text", ""), 110)
        if itype == "reasoning":
            return "think", _clip(item.get("text", ""), 90)
        return itype, _clip(item.get("text") or item.get("name") or etype, 90)
    return etype, _clip(obj.get("message") or obj.get("status") or "", 90)


def parse_events(path: Path, tail_n: int = 10, *, use_cache: bool = True, max_chunk_bytes: int = 512 * 1024) -> dict:
    """Incrementally parse multi-provider JSONL streams using byte-offset caching."""
    p = Path(path)
    key = str(p)
    empty = dict(
        exists=False, total_events=0, turns=0,
        usage=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0),
        commands=[], touched_files=[], errors=[], recent=[], subagent_calls=[], mtime=None, bytes_read=0,
    )
    if not p.exists():
        _STREAM_CACHE.pop(key, None)
        return empty
    try:
        st = p.stat()
    except OSError:
        return empty

    cached = _STREAM_CACHE.get(key) if use_cache else None
    if cached and cached["size"] == st.st_size and cached["mtime_ns"] == st.st_mtime_ns and cached["inode"] == st.st_ino:
        res = dict(cached["result"])
        res["recent"] = cached["recent"][-tail_n:]
        res["commands"] = cached["commands"][-tail_n:]
        res["bytes_read"] = 0
        return res

    if cached and cached["inode"] == st.st_ino and st.st_size >= cached["offset"]:
        offset = cached["offset"]
        line_no = cached["line_no"]
        state_res = dict(cached["result"])
        state_res["usage"] = dict(cached["result"]["usage"])
        recent = list(cached["recent"])
        commands = list(cached["commands"])
        seen_files = list(cached["result"]["touched_files"])
        seen_set = set(seen_files)
        errors = list(cached["result"]["errors"])
    else:
        offset = 0
        line_no = 0
        state_res = dict(empty, exists=True)
        state_res["usage"] = dict(empty["usage"])
        recent, commands, seen_files, seen_set, errors = [], [], [], set(), []

    bytes_read = 0
    try:
        with p.open("rb") as f:
            if st.st_size - offset > max_chunk_bytes:
                # Jump near tail if log grew massively between polls
                offset = max(0, st.st_size - max_chunk_bytes)
                f.seek(offset)
                f.readline(max_chunk_bytes)  # align within a bounded suffix
                offset = f.tell()
            else:
                f.seek(offset)
            chunk = f.read(max_chunk_bytes)
            bytes_read = len(chunk)
    except OSError:
        return empty

    # Keep incomplete trailing line for next poll
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        # Try parsing single complete line if file is finished
        complete = chunk
        new_offset = offset
        try:
            json.loads(complete.decode("utf-8", errors="replace"))
            new_offset = offset + len(chunk)
        except ValueError:
            complete = b""
    else:
        complete = chunk[: last_nl + 1]
        new_offset = offset + len(complete)

    for raw_line in complete.splitlines():
        line_no += 1
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        state_res["total_events"] += 1
        etype = obj.get("type", "")
        if etype in ("turn.completed", "result"):
            state_res["turns"] += 1
            u = obj.get("usage") or {}
            if isinstance(u.get("input_tokens"), int):
                state_res["usage"]["input_tokens"] += u["input_tokens"]
            cached_t = u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0
            if isinstance(cached_t, int):
                state_res["usage"]["cached_input_tokens"] += cached_t
            if isinstance(u.get("output_tokens"), int):
                state_res["usage"]["output_tokens"] += u["output_tokens"]

        kind, summary = _summarize_event(obj)
        if kind == "error":
            errors.append(summary)
        elif kind == "cmd" and etype in ("item.completed", "assistant"):
            commands.append(summary)
        elif kind == "file":
            item = obj.get("item") or {}
            for c in item.get("changes") or []:
                fp = c.get("path") if isinstance(c, dict) else None
                if fp and fp not in seen_set:
                    seen_set.add(fp)
                    seen_files.append(fp)
            if item.get("path") and item["path"] not in seen_set:
                seen_set.add(item["path"])
                seen_files.append(item["path"])
            if etype == "assistant" and summary and summary not in seen_set:
                seen_set.add(summary)
                seen_files.append(summary)
        if etype != "item.updated":
            recent.append(dict(idx=line_no, type=etype, kind=kind, summary=summary))

    recent = recent[-200:]
    commands = commands[-100:]
    errors = errors[-10:]
    subagent_calls = providers.inspect_subagent_delegations(
        p, lines=complete.decode(errors="replace").splitlines(), previous=state_res.get("subagent_calls", ()))
    state_res.update(
        exists=True,
        mtime=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
        touched_files=seen_files,
        errors=errors,
        commands=commands[-tail_n:],
        recent=recent[-tail_n:],
        subagent_calls=subagent_calls,
        bytes_read=bytes_read,
    )
    if use_cache:
        _STREAM_CACHE[key] = dict(
            inode=st.st_ino,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            offset=new_offset,
            line_no=line_no,
            result=dict(state_res),
            recent=recent,
            commands=commands,
        )
    return _safe_output(state_res)


def worktree_changed_files(ws: dict | None) -> list[str]:
    if not ws or ws.get("mode") != "git":
        return []
    wt = Path(ws.get("worktree_path", ""))
    if not wt.exists():
        return []
    try:
        return checkpoint.changed_files(ws)
    except (ValueError, OSError, subprocess.SubprocessError):
        return []


def _summarize_helpers(state: dict) -> list[dict]:
    out = []
    for name, h in state.get("helpers", {}).items():
        live = runtime.process_liveness(h) if h.get("status") == "running" else dict(status="exited", alive=False)
        out.append(
            dict(
                helper_id=h["helper_id"],
                name=name,
                provider=h.get("provider"),
                model=h.get("model"),
                workspace_mode=h.get("workspace_mode"),
                status=h.get("status"),
                live=live,
                elapsed_sec=_elapsed_sec(h.get("started_at"), h.get("finished_at")),
                files=h.get("files", []),
                landed=h.get("landed", False),
                exit_code=h.get("exit_code"),
                error=h.get("error"),
                brief=h.get("brief_preview"),
                report_path=h.get("report_path"),
                patch_path=h.get("patch_path"),
            )
        )
    return out


def run_summary_light(run_dir: Path, *, compute_files: bool = False) -> dict:
    """Fast O(state.json) summary for `ls` — avoids reading events.jsonl or patches."""
    run_dir = Path(run_dir).resolve()
    state = load(run_dir)
    events = state.get("events", [])
    latest_event = events[-1] if events else {}
    brief_line = _clip(events[0]["body"].splitlines()[0] if events else "", 80)
    attempts = state.get("attempts", [])
    latest_attempt = attempts[-1] if attempts else None
    att_light = None
    if latest_attempt:
        live = (
            runtime.process_liveness(latest_attempt)
            if latest_attempt.get("status") == "running"
            else dict(status="exited", alive=False)
        )
        att_light = dict(
            attempt_id=latest_attempt["attempt_id"],
            status=latest_attempt["status"],
            provider=latest_attempt.get("provider"),
            elapsed_sec=_elapsed_sec(latest_attempt.get("started_at"), latest_attempt.get("finished_at")),
            live=live,
        )
    ws = state.get("workspace")
    ws_light = None
    if ws:
        active_ws = ws.get("lifecycle") in ("active", "accepted", "stopped")
        changed = worktree_changed_files(ws) if (compute_files and active_ws) else []
        ws_light = dict(
            mode=ws.get("mode"),
            lifecycle=ws.get("lifecycle"),
            repo=ws.get("repo"),
            accepted_sha=ws.get("accepted_sha"),
            sync_status=ws.get("sync_status"), last_sync_error=ws.get("last_sync_error"),
            changed_files=changed,
        )
    verifs = state.get("verifications", [])
    pending_verify = sum(1 for v in verifs if v.get("status") == "pending_approval")
    wpart = (state.get("participants") or {}).get("worker") or {}
    return _safe_output(dict(
        id=state["id"],
        run=str(run_dir),
        worker=state.get("worker"),
        reviewer=state.get("reviewer"),
        next=state["next"],
        revision=latest_event.get("seq", 0),
        last_kind=latest_event.get("kind"),
        last_actor=latest_event.get("actor"),
        last_time=latest_event.get("time"),
        used=state.get("used", 0),
        limit=state.get("limit", 0),
        brief=brief_line,
        session_id=wpart.get("session_id") or state.get("session_id"),
        session_origin=wpart.get("session_origin"),
        fork_from_session=wpart.get("fork_from_session"),
        forked_from_session=wpart.get("forked_from_session"),
        partner=state.get("partner"),
        latest_attempt=att_light,
        workspace=ws_light,
        helper_count=len(state.get("helpers", {})),
        running_helpers=sum(1 for h in state.get("helpers", {}).values() if h.get("status") == "running"),
        pending_steering_count=len(pending_steering(state)),
        unresolved_steering_count=len(unresolved_steering(state)),
        pending_verify_count=pending_verify,
    ))


def run_status(run_dir: Path, tail_n: int = 10) -> dict:
    run_dir = Path(run_dir).resolve()
    state = load(run_dir)
    events = state.get("events", [])
    latest_event = events[-1] if events else {}
    brief_line = _clip(events[0]["body"].splitlines()[0] if events else "", 80)
    attempts = state.get("attempts", [])
    latest_attempt = attempts[-1] if attempts else None
    active = active_attempts(state)
    attempt_info = None
    stream_info = None
    stderr_tail = []
    if latest_attempt:
        live = runtime.process_liveness(latest_attempt)
        d = Path(latest_attempt["attempt_dir"])
        finished_at = latest_attempt.get("finished_at")
        receipt_path = d / "receipt.json"
        if not finished_at and receipt_path.exists():
            try:
                finished_at = json.loads((_read_bounded(receipt_path, 65536) or {}).get("text", "")).get("finished_at")
            except (ValueError, OSError):
                pass
        attempt_info = dict(
            attempt_id=latest_attempt["attempt_id"],
            gate_seq=latest_attempt["gate_seq"],
            provider=latest_attempt.get("provider"),
            model=latest_attempt.get("model"),
            sandbox=latest_attempt.get("sandbox"),
            session_mode=latest_attempt.get("session_mode"),
            status=latest_attempt["status"],
            pid=latest_attempt.get("pid"),
            scope_unit=latest_attempt.get("scope_unit"),
            started_at=latest_attempt.get("started_at"),
            finished_at=finished_at,
            elapsed_sec=_elapsed_sec(latest_attempt.get("started_at"), finished_at),
            live=live,
            exit_code=latest_attempt.get("exit_code"),
            cancelled=latest_attempt.get("cancelled", False),
        )
        stream_info = parse_events(d / "events.jsonl", tail_n=tail_n)
        stderr_tail = _stderr_tail(d / "stderr.log", lines=10)
    ws = state.get("workspace")
    ws_info = None
    if ws:
        changed = worktree_changed_files(ws) if ws.get("lifecycle") in ("active", "accepted", "stopped") else []
        ws_info = dict(
            mode=ws.get("mode"),
            lifecycle=ws.get("lifecycle"),
            repo=ws.get("repo"),
            worktree_path=ws.get("worktree_path"),
            base_commit=ws.get("base_commit"),
            current=ws.get("current"),
            accepted_sha=ws.get("accepted_sha"),
            landed_commit=ws.get("landed_commit"),
            sync_status=ws.get("sync_status"), last_sync_error=ws.get("last_sync_error"),
            local_fs_verified=ws.get("local_fs_verified"),
            changed_files=changed,
        )
    checkpoints = state.get("checkpoints", [])
    latest_del = latest_delivery_event(state)
    locked_sha = (ws or {}).get("accepted_sha") or (latest_del or {}).get("checkpoint_sha")
    active_cp = (
        next((c for c in reversed(checkpoints) if c.get("commit") == locked_sha), None)
        if locked_sha
        else (checkpoints[-1] if checkpoints else None)
    )
    wpart = (state.get("participants") or {}).get("worker") or {}
    return _safe_output(dict(
        id=state["id"],
        run=str(run_dir),
        worker=state.get("worker"),
        reviewer=state.get("reviewer"),
        participants=state.get("participants", {}),
        agy_reviewer=state.get("agy_reviewer"),
        next=state["next"],
        revision=latest_event.get("seq", 0),
        last_kind=latest_event.get("kind"),
        last_actor=latest_event.get("actor"),
        last_time=latest_event.get("time"),
        used=state.get("used", 0),
        limit=state.get("limit", 0),
        issue=state.get("issue"),
        brief=brief_line,
        automatic=bool(state.get("config")),
        session_id=wpart.get("session_id") or state.get("session_id"),
        session_origin=wpart.get("session_origin"),
        fork_from_session=wpart.get("fork_from_session"),
        forked_from_session=wpart.get("forked_from_session"),
        partner=state.get("partner"),
        attempt_count=len(attempts),
        latest_attempt=attempt_info,
        attempt_id=active[-1]["attempt_id"] if active else None,
        sync_status=(ws or {}).get("sync_status"),
        stream=stream_info,
        stderr_tail=stderr_tail,
        workspace=ws_info,
        checkpoint_count=len(checkpoints),
        latest_checkpoint=active_cp,
        locked_sha=locked_sha,
        steering=state.get("steering", []),
        unresolved_steering_ids=[item["id"] for item in unresolved_steering(state)],
        pending_steering_count=len(pending_steering(state)),
        unresolved_steering_count=len(unresolved_steering(state)),
        verify_config=state.get("verify_config", {"policy": "off"}),
        verifications=state.get("verifications", []),
        helper_policy=state.get("helper_policy", {"mode": "off"}),
        helpers=_summarize_helpers(state),
        board_events=[
            dict(seq=e["seq"], actor=e["actor"], kind=e["kind"], time=e["time"],
                 checkpoint_sha=e.get("checkpoint_sha"), preview=_clip(e["body"], 90))
            for e in events[-tail_n:]
        ],
    ))


def run_detail(run_dir: Path, tail_n: int = 30, max_diff_bytes: int = 200000) -> dict:
    info = run_status(run_dir, tail_n=tail_n)
    state = load(Path(run_dir).resolve())
    info["full_events"] = state.get("events", [])
    info["runtime_log"] = state.get("runtime_log", [])[-30:]
    info["checkpoints"] = state.get("checkpoints", [])
    # Attach bounded verification logs
    for v in info["verifications"]:
        if v.get("log_path"):
            v["log_preview"] = _read_bounded(Path(v["log_path"]), max_bytes=16000)
    # Attach bounded diff strictly for locked delivery/accepted checkpoint
    diff_info = None
    cp = info["latest_checkpoint"]
    if cp:
        rev_dir = Path(cp["review"])
        diff_info = dict(
            rev=cp["rev"],
            commit=cp.get("commit"),
            review_md=_read_bounded(rev_dir / "REVIEW.md", max_bytes=60000),
            changes_patch=_read_bounded(rev_dir / "changes.patch", max_bytes=max_diff_bytes),
            incremental_patch=_read_bounded(rev_dir / "incremental.patch", max_bytes=max_diff_bytes),
        )
    info["diff"] = diff_info
    return _safe_output(info)


def find_overlaps(items: list[dict]) -> list[dict]:
    by_repo_file: dict[tuple[str, str], list[str]] = {}
    for item in items:
        ws = item.get("workspace")
        if not ws or ws.get("mode") != "git":
            continue
        if ws.get("lifecycle") not in ("active", "accepted", "stopped"):
            continue
        repo = ws.get("repo") or ""
        for f in ws.get("changed_files") or []:
            by_repo_file.setdefault((repo, f), []).append(item["id"][:8])
    return [
        dict(repo=repo, path=path, runs=runs)
        for (repo, path), runs in sorted(by_repo_file.items())
        if len(runs) >= 2
    ]


def list_runs(root: Path, include_all: bool = False) -> dict:
    root = Path(root)
    items = []
    if root.exists():
        for state_file in root.glob("*/state.json"):
            try:
                info = run_summary_light(state_file.parent, compute_files=True)
            except (ValueError, KeyError, OSError):
                continue
            ws = info.get("workspace") or {}
            active_like = info["next"] != "closed" or ws.get("lifecycle") in ("active", "accepted", "stopped")
            if include_all or active_like or ws.get("sync_status") == "failed":
                items.append(info)
    items.sort(key=lambda x: x.get("last_time") or "", reverse=True)
    return dict(runs=items, overlaps=find_overlaps(items))


def format_list(data: dict) -> str:
    runs = data["runs"]
    if not runs:
        return "No matching relay runs."
    lines = [
        f"{'RUN':<10} {'NEXT':<10} {'REV':<4} {'WS':<10} {'WORKER':<16} {'HLP':<4} BRIEF",
        "-" * 92,
    ]
    for r in runs:
        ws = (r.get("workspace") or {}).get("lifecycle", "-")
        att = r.get("latest_attempt")
        if att:
            st_tag = att["live"]["status"] if att["status"] == "running" else att["status"]
            worker_col = f"{st_tag}({_fmt_duration(att['elapsed_sec'])})"
        else:
            worker_col = "-"
        hlp = f"{r['running_helpers']}/{r['helper_count']}" if r["helper_count"] else "-"
        lines.append(
            f"{r['id'][:8]:<10} {r['next']:<10} #{r['revision']:<3} {ws:<10} "
            f"{worker_col:<16} {hlp:<4} {r['brief']}"
        )
    if data["overlaps"]:
        lines.append("")
        lines.append("OVERLAP WARNINGS (same repo file touched by multiple worktrees):")
        for ov in data["overlaps"]:
            lines.append(f"  ! {ov['path']}  runs={','.join(ov['runs'])}  repo={ov['repo']}")
    return "\n".join(lines)


def format_status(info: dict) -> str:
    lines = [
        f"Run:      {info['id']} ({info['run']})",
        f"State:    next={info['next']} | rev=#{info['revision']} ({info['last_actor']}:{info['last_kind']}) | feedback={info['used']}/{info['limit']}",
        f"Roles:    worker={info['worker']} | reviewer={info['reviewer']}",
        f"Brief:    {info['brief']}",
    ]
    sess_bits = []
    if info.get("session_origin"):
        sess_bits.append(f"origin={info['session_origin']}")
    if info.get("session_id"):
        sess_bits.append(f"sid={info['session_id']}")
    if info.get("fork_from_session"):
        sess_bits.append(f"fork_from={info['fork_from_session']}")
    if info.get("forked_from_session"):
        sess_bits.append(f"forked_from={info['forked_from_session']}")
    if sess_bits:
        lines.append(f"Session:  {' | '.join(sess_bits)}")
    if isinstance(info.get("partner"), dict):
        pm = info["partner"]
        lines.append(
            f"Partner:  owner={pm.get('owner_id', '-')} | mode={pm.get('mode', '-')} | "
            f"kind={pm.get('kind', '-')} | action={pm.get('action', '-')}"
        )
    if info.get("issue"):
        lines.append(f"Issue:    {info['issue']}")
    if info.get("unresolved_steering_count"):
        lines.append(f"Steering: {info['pending_steering_count']} queued, {info['unresolved_steering_count']} unresolved")
    if info.get("verifications"):
        v = info["verifications"][-1]
        lines.append(f"Verify:   {v['verify_id']} policy={v['policy']} status={v['status']} sha={str(v.get('checkpoint_sha') or '')[:8]}")
    if info.get("helpers"):
        lines.append(f"Helpers:  {len(info['helpers'])} total:")
        for h in info["helpers"]:
            lines.append(f"  - {h['name']} [{h['provider']}/{h['workspace_mode']}] status={h['status']} landed={h['landed']} files={len(h['files'])}")
    ws = info.get("workspace")
    if ws:
        extra = f" | accepted={ws['accepted_sha'][:8]}" if ws.get("accepted_sha") else ""
        lines.append(f"Worktree: {ws['mode']} ({ws['lifecycle']}{extra}) -> {ws.get('worktree_path') or '-'}")
    att = info.get("latest_attempt")
    if att:
        lines.append(
            f"Attempt:  #{info['attempt_count']} gate=#{att['gate_seq']} provider={att.get('provider')} "
            f"status={att['status']} live={att['live']['status']} elapsed={_fmt_duration(att['elapsed_sec'])}"
        )
    stream = info.get("stream")
    if stream and stream.get("exists"):
        u = stream["usage"]
        lines.append(f"Stream:   events={stream['total_events']} turns={stream['turns']} tokens(in={u['input_tokens']}, out={u['output_tokens']})")
        sub_calls = stream.get("subagent_calls") or []
        if sub_calls:
            parts = []
            for sc in sub_calls[:5]:
                m = sc.get("model") or "-"
                e = sc.get("reasoning_effort") or "-"
                st_tag = sc.get("status") or "-"
                parts.append(f"{m}/{e}[{st_tag}]")
            more = f" (+{len(sub_calls) - 5})" if len(sub_calls) > 5 else ""
            lines.append(f"Subagents: {len(sub_calls)} call(s) ({', '.join(parts)}{more})")
        for ev in stream["recent"]:
            lines.append(f"  [{ev['idx']:>3}] {ev['kind']:<6} {ev['summary']}")
    noise = re.compile(r"^(?:WARNING:\s*This thread is configured to ask a human for approval"
                       r"|- To (?:review requests yourself|change the thread's saved reviewer|disable approval prompts))", re.I)
    errors = [line for line in info.get("stderr_tail") or [] if not noise.match(line.strip())]
    if errors:
        lines.append("Stderr tail:")
        for l in errors:
            lines.append(f"  | {l}")
    return "\n".join(lines)


def tail_run(run_dir: Path, follow: bool = False, interval: float = 1.0, last_n: int = 15) -> None:
    run_dir = Path(run_dir).resolve()
    seen_board = 0
    seen_stream: dict[str, int] = {}
    first = True
    while True:
        state = load(run_dir)
        events = state.get("events", [])
        to_show = events[-last_n:] if first else [e for e in events if e["seq"] > seen_board]
        if to_show:
            seen_board = to_show[-1]["seq"]
        for e in to_show:
            print(f"[board #{e['seq']}] {e['actor']} {e['kind']} ({e['time']}): {_clip(e['body'], 100)}", flush=True)
        attempts = state.get("attempts", [])
        if attempts:
            a = attempts[-1]
            aid = a["attempt_id"]
            parsed = parse_events(Path(a["attempt_dir"]) / "events.jsonl", tail_n=200)
            prev_idx = seen_stream.get(aid, 0)
            new_ev = [ev for ev in parsed["recent"] if ev["idx"] > prev_idx]
            if first and not prev_idx:
                new_ev = new_ev[-last_n:]
            for ev in _safe_output(new_ev):
                print(f"[stream {aid[:8]}:{ev['idx']}] {ev['kind']:<6} {ev['summary']}", flush=True)
            if new_ev:
                seen_stream[aid] = new_ev[-1]["idx"]
        first = False
        if not follow:
            return
        if state["next"] == "closed" and not any(runtime.process_liveness(a)["alive"] for a in attempts):
            print("[tail] run closed and no live attempts.", flush=True)
            return
        time.sleep(max(0.2, interval))
