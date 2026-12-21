"""Black-box MCP contracts using temporary relay homes and real local Git worktrees."""
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from agent_relay import checkpoint, mcp_server, panel, partner, providers, store, verification


ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-" + "x" * 24
MISSING = "77777777-7777-4777-8777-777777777777"
READ = {
    "list_runs", "get_status", "get_diff", "list_panels", "get_panel", "partner_show",
    "partner_backflow_list", "weights_categories", "weights_recommend",
}
WRITE = {
    "post", "steer", "steer_clear", "cancel", "verify_approve", "verify_waive", "verify_run",
    "land", "partner_backflow_resolve", "partner_backflow_requeue", "panel_init",
    "panel_submit_r1", "panel_arbitrate", "panel_lock_spec",
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("RELAY_", "GIT_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("RELAY_HOME", "RELAY_ROOT", "RELAY_PARTNER_ROOT"):
        monkeypatch.setenv(name, str(tmp_path / "other-home"))
    monkeypatch.setenv("DEMO_API_KEY", SECRET)


@pytest.fixture
def home(tmp_path):
    return tmp_path / "state"


def new_run(home, brief="实现功能", **kwargs):
    return store.init_run(
        root=home / "runs", wt_root=home / "worktrees", brief=brief,
        worker="generic", reviewer="manual", participants={}, runtime_config=None, **kwargs,
    )


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


def rpc(method, params=None, ident=1):
    req = {"jsonrpc": "2.0", "method": method}
    if ident is not None:
        req["id"] = ident
    if params is not None:
        req["params"] = params
    return req


INIT = rpc("initialize", dict(protocolVersion="2025-11-25", capabilities={},
                              clientInfo=dict(name="测试", version="1")), 0)
READY = rpc("notifications/initialized", ident=None)


def tool(name, **args):
    return rpc("tools/call", {"name": "relay_" + name, "arguments": args})


def frame(req, header=False):
    payload = json.dumps(req, ensure_ascii=False).encode()
    if header:
        return f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
    return payload + b"\n"


def serve(home, data, **options):
    stream = io.BytesIO()
    mcp_server.serve(io.BytesIO(data), stream, state_root=home, **options)
    output = stream.getvalue()
    assert SECRET.encode() not in output
    return output


def exchange(home, *requests, **options):
    wire = b"".join(frame(req) for req in [INIT, READY, *requests])
    messages = [json.loads(line) for line in serve(home, wire, **options).splitlines()]
    assert [m["id"] for m in messages] == [0, *(r["id"] for r in requests if "id" in r)]
    assert all(m["jsonrpc"] == "2.0" for m in messages)
    assert "result" in messages[0]
    return messages[1:]


def call(home, name, *, denied=False, options=None, **args):
    reply, = exchange(home, tool(name, **args), **(options or {}))
    result = reply["result"]
    assert result.get("isError", False) is denied, result
    assert result["content"][0]["type"] == "text" and result["content"][0]["text"]
    assert isinstance(result["structuredContent"], dict)
    return result["structuredContent"]


def read(home, uri, *, denied=False, **options):
    reply, = exchange(home, rpc("resources/read", {"uri": uri}), **options)
    if denied:
        assert reply["error"]["code"] == -32602
        return
    item, = reply["result"]["contents"]
    assert item["uri"] == uri
    return item["text"]


def test_mixed_framing_lifecycle_and_notifications(home):
    run = new_run(home)
    silent = tool("steer", run_id=run.name, body="ignored")
    del silent["id"]
    wire = (frame(rpc("tools/list")) + frame(INIT) + frame(rpc("resources/list"))
            + frame(READY, True) + frame(silent) + frame(rpc("ping", ident="中文"), True)
            + frame(rpc("ping", ident=3)))
    stream = io.BytesIO(serve(home, wire))
    assert "error" in json.loads(stream.readline())
    result = json.loads(stream.readline())["result"]
    assert result["protocolVersion"] == "2025-11-25" and result["serverInfo"]["name"]
    assert {"tools", "resources"} <= result["capabilities"].keys()
    assert "error" in json.loads(stream.readline())
    header = stream.readline()
    assert header.lower().startswith(b"content-length:") and stream.readline() == b"\r\n"
    pong = json.loads(stream.read(int(header.split(b":")[1])))
    assert pong == dict(jsonrpc="2.0", result={}, id="中文")
    assert json.loads(stream.readline())["id"] == 3 and not stream.read()
    assert not store.load(run).get("steering")


def test_short_reads_flush_and_version_negotiation(home):
    class Chunked(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(3, size))

    class Output(io.BytesIO):
        flush_count = 0

        def flush(self):
            self.flush_count += 1
            super().flush()

    init = rpc("initialize", dict(INIT["params"], protocolVersion="unknown"))
    wire = frame(init, True) + frame(READY) + frame(rpc("ping"))
    output = Output()
    mcp_server.serve(Chunked(wire), output, state_root=home)
    assert output.flush_count == 2
    header, rest = output.getvalue().split(b"\r\n\r\n", 1)
    size = int(header.split(b":")[1])
    assert json.loads(rest[:size])["result"]["protocolVersion"] == "2025-11-25"
    assert json.loads(rest[size:])["result"] == {}


def test_invalid_numbers_and_response_limit(home, monkeypatch):
    wire = frame(INIT) + frame(READY) + b'{"id":NaN}\n{"id":1e500}\n'
    wire += frame(rpc("tools/list")) + frame(rpc("ping"))
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE", 2048)
    replies = [json.loads(line) for line in serve(home, wire).splitlines()]
    assert [r["error"]["code"] for r in replies[1:-1]] == [-32700, -32700, -32603]
    assert replies[-1]["result"] == {}


def test_protocol_errors_recover(home):
    wire = frame(INIT) + frame(READY) + b'{\n\xff\n' + b"".join(map(frame, [
        {"method": "ping", "id": 1}, rpc("bad-method"), rpc("tools/call", {}),
        tool("unknown"), rpc("ping"),
    ]))
    replies = [json.loads(line) for line in serve(home, wire).splitlines()]
    assert [r["error"]["code"] for r in replies[1:-1]] == [
        -32700, -32700, -32600, -32601, -32602, -32602,
    ]
    assert replies[-1]["result"] == {}
    assert serve(home, b"") == b""


@pytest.mark.parametrize("bad", [
    b"-1", b"2\r\nContent-Length: 2", b"9999999999", b"12",
])
def test_invalid_or_truncated_frame(home, bad):
    wire = serve(home, b"Content-Length: " + bad + b"\r\n\r\n{}")
    header, payload = wire.split(b"\r\n\r\n", 1)
    assert int(header.split(b":")[1]) == len(payload)
    assert json.loads(payload)["error"]["code"] == -32700


def test_launcher(home):
    run = new_run(home)
    args = ["./bin/relay", "mcp", "--state-root", home, "--run", run.name,
            "--role", "worker", "--readonly"]
    data = b"".join(map(frame, [INIT, READY, rpc("tools/list"),
                                rpc("resources/read", {"uri": f"relay://runs/{run.name}/board"}),
                                tool("post", run_id=run.name, actor="worker", at=1,
                                     kind="READY_FOR_REVIEW", body="done")]))
    proc = subprocess.run(args, cwd=ROOT, input=data, capture_output=True, timeout=15, check=True)
    assert SECRET.encode() not in proc.stderr + proc.stdout
    _, listing, board, denied = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    assert {t["name"] for t in listing["tools"]} == {"relay_" + name for name in READ if
                                                     "panel" not in name and "partner" not in name}
    assert "实现功能" in board["contents"][0]["text"]
    assert denied["isError"] and len(store.load(run)["events"]) == 1


@pytest.mark.parametrize("arg", ["--run", "--role", "--unknown"])
def test_launcher_rejects_invalid_options(arg):
    bad = subprocess.run(["./bin/relay", "mcp", arg, SECRET], cwd=ROOT,
                         input=b"", capture_output=True, timeout=15)
    assert SECRET.encode() not in bad.stderr
    assert bad.returncode and not bad.stdout and b"Traceback" not in bad.stderr


@pytest.mark.parametrize("role,allowed", [
    ("operator", WRITE), ("worker", {"post"}), ("reviewer", {"post"}), ("readonly", set()),
])
def test_discovery_and_direct_calls(home, role, allowed):
    run = new_run(home)
    before = snapshot(home)
    reply, = exchange(home, rpc("tools/list"), role=role)
    tools = reply["result"]["tools"]
    assert {t["name"] for t in tools} == {"relay_" + name for name in READ | allowed}
    for spec in tools:
        schema = spec["inputSchema"]
        assert spec["description"] and schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema.get("required", [])) <= schema["properties"].keys()
    if role != "operator":
        for name in WRITE - allowed:
            args = {
                "steer": dict(run_id=run.name, body="denied"),
                "post": dict(run_id=run.name, actor="worker", at=1, kind="BLOCKED", body="wait"),
                "cancel": dict(run_id=run.name, action="STOP", reason="no"),
                "panel_init": dict(repo=str(home), brief="blocked"),
            }.get(name, {})
            error = call(home, name, denied=True, options=dict(role=role), **args)
            assert "not available" in error["error"].lower()
    assert before == snapshot(home)


def test_bound_run_filters_enumeration_and_access(home):
    run = new_run(home)
    other = new_run(home, "UNRELATED")
    scope = {"run_id": run.name}
    before = snapshot(home)
    replies = exchange(home, rpc("resources/list"), tool("list_runs", include_all=True),
                       tool("get_status", run_id=run.name),
                       rpc("resources/read", {"uri": "relay://runs"}), **scope)
    for reply in replies:
        data = json.dumps(reply["result"])
        assert run.name in data and other.name not in data and "UNRELATED" not in data
    assert {item["uri"] for item in replies[0]["result"]["resources"]} == {
        "relay://runs", f"relay://runs/{run.name}/board", f"relay://runs/{run.name}/status",
    }
    for name, args in [("get_status", dict(run_id=other.name)),
                       ("steer", dict(run_id=other.name, body="no")),
                       ("list_panels", {}), ("partner_show", dict(owner_id="team"))]:
        err = call(home, name, denied=True, options=scope, **args)
        assert other.name not in str(err) and "UNRELATED" not in str(err)
    for uri in ("relay://panels", f"relay://runs/{other.name}/board"):
        read(home, uri, denied=True, **scope)
    assert snapshot(home) == before


def test_read_only_snapshots_and_explicit_home(home):
    run = new_run(home, "public " + SECRET + " PASSWORD=HIDDEN_PASS Bearer HIDDEN_BEARER")
    (run / ".lock").unlink(missing_ok=True)
    path = partner.partner_path(home, "team")
    path.parent.mkdir()
    path.write_text(json.dumps({"owner_id": "team", "session_id": "HIDDEN_SESSION",
                                "pending_backflow": [{"summary": "legacy " + SECRET}]}))
    state = store.load(run)
    state["config"] = {"env": {"KEY": "HIDDEN_ENV"}, "argv": ["HIDDEN_ARG"]}
    (run / "state.json").write_text(json.dumps(state))
    before = snapshot(home)
    replies = exchange(home, tool("partner_show", owner_id="team", all_slots=True),
                       tool("partner_backflow_list", owner_id="team"),
                       tool("get_status", run_id=run.name), tool("list_runs"),
                       tool("list_panels"), tool("weights_categories"),
                       tool("weights_recommend", focus="overall", models=["first", "second"]),
                       readonly=True)
    for reply in replies:
        assert not reply["result"].get("isError"), reply
    assert "bf-1" in str(replies) and "HIDDEN_" not in str(replies)
    for suffix in ("status", "board"):
        text = read(home, f"relay://runs/{run.name}/{suffix}", readonly=True)
        assert "public" in text and "HIDDEN_" not in text
    for name, args in [("get_status", dict(run_id=MISSING)), ("get_panel", dict(panel_id="absent")),
                       ("partner_show", dict(owner_id="absent"))]:
        call(home, name, denied=True, options=dict(readonly=True), **args)
    assert snapshot(home) == before and not (home.parent / "other-home").exists()


@pytest.mark.parametrize("bad", ["../escape", "/absolute", ".", "..", "a\\b", "bad\n", "%2e%2e"])
def test_ids_and_uri_traversal(home, bad):
    for name, args in [
        ("get_status", dict(run_id=bad)), ("panel_init", dict(panel_id=bad, brief="x", repo=str(home))),
        ("partner_show", dict(owner_id=bad)), ("partner_show", dict(owner_id="team", slot=bad)),
    ]:
        call(home, name, denied=True, **args)
    read(home, f"relay://runs/{bad}/board", denied=True)
    assert not home.exists()


def test_noncanonical_uris_and_schema(home):
    run = new_run(home)
    before = snapshot(home)
    for uri in (f"relay://runs/{run.name}/board{suffix}" for suffix in ("?", "?q=1", "#f", "/", "/..")):
        read(home, uri, denied=True)
    read(home, (run / "state.json").as_uri(), denied=True)
    post = dict(run_id=run.name, actor="worker", at=1, kind="READY_FOR_REVIEW", body="ok")
    for changes in [dict(at=True), dict(at=-1), dict(red=0), dict(kind="OTHER"),
                    dict(extra=True), dict(body=""), dict(body="a" * 13000),
                    dict(steer_dispositions=[dict(id="st-1", disposition="adopted",
                                                  evidence="ok", delivery_seq=1)])]:
        call(home, "post", denied=True, **(post | changes))
    for name, args in [
        ("post", dict(run_id=run.name)), ("get_diff", dict(run_id=run.name, mode="../patch")),
        ("get_status", dict(run_id=run.name, tail=-1)),
        ("weights_recommend", dict(benchmarks_path=str(run))),
        ("panel_init", dict(brief="bad", repo=str(home.parent))),
        ("panel_submit_r1", dict(panel_id="board", json_file="input", role_id="lead")),
        ("land", dict(run_id=run.name, sync_cmd="forbidden")),
    ]:
        call(home, name, denied=True, **args)
    assert snapshot(home) == before


@pytest.mark.parametrize("target", ["runs", "run", "state.json", ".lock"])
def test_symlinks_cannot_redirect_board_operations(home, target):
    run = new_run(home, "EXTERNAL_DATA")
    path = {"runs": run.parent, "run": run}.get(target, run / target)
    outside = home.parent / "outside"
    path.rename(outside)
    path.symlink_to(outside)
    before = snapshot(home.parent)
    call(home, "steer", run_id=run.name, body="writing", denied=True)
    if target != ".lock":
        call(home, "get_status", run_id=run.name, denied=True)
        read(home, f"relay://runs/{run.name}/board", denied=True)
        replies = exchange(home, tool("list_runs"), rpc("resources/list"))
        assert "EXTERNAL_DATA" not in str(replies)
    assert snapshot(home.parent) == before


def test_redacts_errors_and_diagnostics(home, monkeypatch, capsys):
    run = new_run(home)

    def noisy(*args, **kwargs):
        print("noise", SECRET)
        raise ValueError("invalid " + SECRET)

    monkeypatch.setattr(store, "steer_add", noisy)
    failure, pong = exchange(home, tool("steer", run_id=run.name, body="ok"), rpc("ping"))
    assert failure["result"]["isError"] and pong["result"] == {}
    captured = capsys.readouterr()
    assert not captured.out and SECRET not in captured.err and "Traceback" not in captured.err


def inject(run):
    # Model the worker runtime delivering the queued message, without launching a provider.
    with store.locked(run):
        state = store.load(run)
        store.inject_steering(state, store.pending_steering(state), "manual", state["events"][-1]["seq"])
        store.commit(run, state)


def test_post_roles_revision_idempotency_and_stale_dispositions(home):
    run = new_run(home)
    shared = dict(run_id=run.name, request_id="same")
    steer = call(home, "steer", body="document", **shared)
    assert call(home, "steer", body="document", **shared) == steer
    assert len(store.load(run)["steering"]) == 1
    inject(run)
    worker = dict(role="worker")
    reviewer = dict(role="reviewer")
    adopt = dict(id="st-1", disposition="adopted", evidence="documented")
    deliver = dict(actor="worker", kind="READY_FOR_REVIEW", body="done", at=1, steer_dispositions=[adopt])
    call(home, "post", options=reviewer, denied=True, **shared, **deliver)
    call(home, "post", options=worker, denied=True, **shared, **(deliver | dict(at=2)))
    result = call(home, "post", options=worker, **shared, **deliver)
    assert result["event"]["seq"] == 2
    assert call(home, "post", options=worker, **shared, **deliver) == result
    revise = dict(actor="reviewer", kind="REVISE", at=2, body="again")
    call(home, "post", options=worker, denied=True, **shared, **revise)
    call(home, "post", options=reviewer, **shared, **revise)
    call(home, "post", options=worker, run_id=run.name, actor="worker", kind="READY_FOR_REVIEW",
         at=3, body="again")
    accept = dict(run_id=run.name, actor="reviewer", kind="ACCEPT", at=4, body="ok")
    call(home, "post", options=reviewer, denied=True, **accept)
    waiver = dict(id="st-1", disposition="waived", reason="withdrawn")
    call(home, "post", options=worker, denied=True, steer_dispositions=[waiver], **accept)
    call(home, "post", options=reviewer, steer_dispositions=[waiver], **accept)
    assert store.load(run)["next"] == "closed"


def test_pause_resume_clear_and_user_impersonation(home):
    run = new_run(home)
    call(home, "cancel", run_id=run.name, action="PAUSE", reason="wait")
    for role in ("worker", "reviewer"):
        call(home, "post", options=dict(role=role), run_id=run.name, actor="user",
             kind="ANSWER", at=2, body="impersonate", denied=True)
    resume = dict(run_id=run.name, resume=True, body="continue", request_id="resume")
    call(home, "steer", expected_revision=1, denied=True, **resume)
    call(home, "steer", expected_revision=2, **resume)
    assert store.load(run)["next"] == "worker"
    clear = dict(run_id=run.name, target="st-1", request_id="resume")
    result = call(home, "steer_clear", **clear)
    assert call(home, "steer_clear", **clear) == result
    assert store.load(run)["steering"][0]["status"] == "cancelled"
    call(home, "cancel", run_id=run.name, action="STOP", reason="end")
    assert store.load(run)["next"] == "closed"


def git_repo(repo):
    repo.mkdir(parents=True)
    git = checkpoint.git
    git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "-C", repo, "config", key, value], check=True)
    (repo / "target").write_text("1")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo


@pytest.mark.parametrize("waive", [False, True])
def test_git_verification_and_moved_target(home, monkeypatch, waive):
    repo = git_repo(home.parent / "repo")
    git = checkpoint.git
    command = shlex.join([sys.executable, "-c",
                          "from pathlib import Path; assert Path('target').read_text() == '1'"])
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0, verify_policy="ask",
                  verify_cmd=command, verify_timeout=10)
    wt = Path(store.load(run)["workspace"]["worktree_path"])
    (wt / "feature").write_text("added " + SECRET + "\n")
    call(home, "steer", run_id=run.name, body="feature")
    inject(run)
    adopt = dict(id="st-1", disposition="adopted", evidence="feature")
    delivery = call(home, "post", run_id=run.name, actor="worker", at=1, kind="READY_FOR_REVIEW",
                    body="ready", steer_dispositions=[adopt])
    sha = delivery["event"]["checkpoint_sha"]
    entry = store.load(run)["steering"][0]
    assert entry["checkpoint_sha"] == sha and entry["delivery_seq"] == 2
    assert "added" in call(home, "get_diff", run_id=run.name, mode="full")["diff"]
    assert "ready" in call(home, "get_diff", run_id=run.name, mode="review")["diff"]
    accept = dict(run_id=run.name, actor="reviewer", at=2, kind="ACCEPT", body="ok")
    call(home, "post", denied=True, expected_sha=sha, **accept)
    verify = dict(run_id=run.name, verify_id="v-1")
    wrong = "0" * 40
    for role in ("worker", "reviewer"):
        for name in ("verify_approve", "verify_waive", "verify_run"):
            extra = dict(reason="manual") if name == "verify_waive" else {}
            call(home, name, denied=True, options=dict(role=role), sha=sha, **verify, **extra)
    call(home, "verify_waive", denied=True, sha=wrong, reason="manual", **verify)
    call(home, "verify_waive", denied=True, sha=sha, **verify)
    call(home, "verify_approve", denied=True, sha=wrong, **verify)
    assert not call(home, "verify_run", sha=sha, **verify)["executed"]
    assert not store.load(run)["verifications"][0]["attempts"]

    executed = []
    execute = verification.execute

    def check_lock(*args, **kwargs):
        with store.locked(run, nonblocking=True):
            executed.append(True)
        return execute(*args, **kwargs)

    monkeypatch.setattr(verification, "execute", check_lock)
    if waive:
        call(home, "verify_waive", sha=sha, reason="manual", **verify)
    else:
        call(home, "verify_approve", sha=sha, **verify)
        call(home, "verify_run", denied=True, sha=wrong, **verify)
        assert not executed
        assert call(home, "verify_run", sha=sha, **verify)["status"] == "pass"
        assert not call(home, "verify_run", sha=sha, **verify)["executed"]
        assert len(executed) == 1
    call(home, "post", denied=True, expected_sha=wrong, **accept)
    call(home, "post", expected_sha=sha, **accept)
    assert store.load(run)["workspace"]["accepted_sha"] == sha
    (wt / "feature").write_text("unreviewed")
    git(repo, "commit", "--allow-empty", "-qm", "move target")
    land = dict(run_id=run.name, commit_msg="feature")
    call(home, "land", dry_run=True, denied=True, **land)
    (wt / "feature").write_text("added " + SECRET + "\n")
    assert call(home, "land", dry_run=True, **land)["dry_run"]
    for role in ("worker", "reviewer", "readonly"):
        call(home, "land", denied=True, options=dict(role=role), dry_run=True, **land)
    call(home, "land", denied=True, **land)
    call(home, "land", denied=True, verify_cmd=shlex.join([sys.executable, "-V"]), **land)
    call(home, "land", denied=True, skip_reverify=True, **land)
    assert not git(repo, "status", "--porcelain")
    assert not store.load(run).get("candidate_verifications")
    (repo / "target").write_text("2")
    git(repo, "commit", "-qam", "break candidate")
    head = git(repo, "rev-parse", "HEAD")
    call(home, "land", denied=True, approve_reverify=True, **land)
    assert git(repo, "rev-parse", "HEAD") == head and not (repo / "feature").exists()
    assert store.load(run)["candidate_verifications"][-1]["outcome"] == "test_failed"
    (repo / "target").write_text("1")
    git(repo, "commit", "-qam", "repair candidate")
    head = git(repo, "rev-parse", "HEAD")
    call(home, "land", denied=True, approve_reverify=True, verify_cmd=command, **land)
    call(home, "land", verify_cmd=command, **land)
    assert len(executed) == (2 if waive else 3)
    candidate = store.load(run)["candidate_verifications"][-1]
    assert candidate["outcome"] == "pass"
    assert git(repo, "rev-parse", "HEAD^") == head
    assert git(repo, "rev-parse", "HEAD^{tree}").decode().strip() == candidate["candidate_tree_sha"]
    assert (repo / "feature").read_text().startswith("added") and not git(repo, "status", "--porcelain")


def test_pre_authorized_verification_failure(home):
    repo = git_repo(home.parent / "repo")
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0, verify_policy="auto",
                  verify_cmd=shlex.join([sys.executable, "-c", "raise SystemExit(2)"]), verify_timeout=10)
    call(home, "post", run_id=run.name, actor="worker", kind="READY_FOR_REVIEW", at=1, body="try")
    result = call(home, "verify_run", run_id=run.name, verify_id="v-1")
    assert result["executed"] and result["status"] == "test_failed"
    assert result["verification"]["exit_code"] == 2
    assert store.load(run)["next"] == "worker"
    call(home, "post", run_id=run.name, actor="reviewer", kind="ACCEPT", at=2, body="ok", denied=True)


def test_incremental_diff_and_symlink(home):
    repo = git_repo(home.parent / "repo")
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0)
    wt = Path(store.load(run)["workspace"]["worktree_path"])
    for seq, name in [(1, "first"), (3, "second")]:
        (wt / name).write_text(name)
        call(home, "post", run_id=run.name, actor="worker", at=seq, body=name, kind="READY_FOR_REVIEW")
        if seq == 1:
            call(home, "post", run_id=run.name, actor="reviewer", at=2, body="again", kind="REVISE")
    delta = call(home, "get_diff", run_id=run.name, mode="incremental")["diff"]
    assert "second" in delta and "first" not in delta
    review = Path(store.load(run)["checkpoints"][-1]["review"])
    patch = review / "changes.patch"
    patch.rename(home.parent / "outside")
    patch.symlink_to(home.parent / "outside")
    call(home, "get_diff", run_id=run.name, denied=True)


def test_panel_round_trip_literal_brief_and_verified_resources(home):
    repo = git_repo(home / "repo")
    outside = home.parent / "outside"
    outside.write_text("NOT_THE_BRIEF")
    args = dict(panel_id="panel-test")
    result = call(home, "panel_init", repo=str(repo), brief="@" + str(outside), **args)
    directory = panel.panel_dir(home, args["panel_id"])
    assert (directory / "brief.md").read_text().strip() == "@" + str(outside)
    call(home, "panel_lock_spec", denied=True, **args)
    call(home, "panel_arbitrate", denied=True, **args)
    proposed = "echo mcp-r1-proposal"
    trusted = panel.load_panel(home, args["panel_id"])["profile"]["execution_backend"]["verify_cmd"] or ""
    assert proposed != trusted
    payload = dict(approach_id="primary_plan", stance_summary="agree", recommended_plan=["add tests"],
                   files_to_change=["test.py"], invariants=["keep API"], risks=[], evidence=[],
                   proposed_verify_cmd=proposed, confidence=0.9)
    for analyst in result["analysts"]:
        submit = dict(role_id=analyst["role_id"], **args)
        call(home, "panel_submit_r1", payload=dict(payload, confidence=True), denied=True, **submit)
        call(home, "panel_submit_r1", payload=payload, **submit)
    first = next((directory / "r1").glob("*.json"))
    saved = home.parent / "r1"
    first.rename(saved)
    first.symlink_to(saved)
    call(home, "panel_arbitrate", denied=True, **args)
    saved.replace(first)
    call(home, "panel_arbitrate", **args)
    call(home, "panel_lock_spec", **args)
    # The submitted command is evidence for the reviewer, never execution authority.
    submissions = list((directory / "r1").glob("*.json"))
    assert len(submissions) == len(result["analysts"])
    for submission in submissions:
        assert json.loads(submission.read_text())["proposed_verify_cmd"] == proposed
    for filename in ("arbitration.json", "spec.json"):
        assert (json.loads((directory / filename).read_text())["verify_cmd"] or "") == trusted
    base = "relay://panels/panel-test/"
    before = snapshot(home)
    assert "panel-test" in str(call(home, "list_panels"))
    assert call(home, "get_panel", **args)["panel_id"] == "panel-test"
    listing, = exchange(home, rpc("resources/list"), readonly=True)
    assert {"relay://panels", base + "state", base + "spec"} <= {
        item["uri"] for item in listing["result"]["resources"]}
    assert "panel-test" in read(home, "relay://panels") and "panel-test" in read(home, base + "state")
    text = read(home, base + "spec")
    assert "add tests" in text and proposed not in text
    assert before == snapshot(home)
    spec = directory / "spec.md"
    saved = home.parent / "spec"
    spec.rename(saved)
    spec.symlink_to(saved)
    read(home, base + "spec", denied=True)
    saved.replace(spec)
    original = spec.read_text()
    spec.write_text(original + "unexpected change")
    read(home, base + "spec", denied=True)
    spec.write_text(original)
    (directory / "spec.json").write_text("{}")
    read(home, base + "spec", denied=True)


def test_partner_batch_staleness_receipts_and_session_privacy(home):
    run = new_run(home)
    owner = dict(owner_id="team", slot="qa")
    partner.record_finish(home, **owner, kind="fork", session_id="HIDDEN_SESSION",
                          relay_run=run.name, backflow="reviewed " + SECRET)

    def deliver():
        return partner.record_launch(home, **owner, consume_backflow=True, relay_run=run.name)["backflow_batch"]

    batch = deliver()
    before = snapshot(home)
    checks = exchange(home, tool("partner_show", **owner), tool("partner_backflow_list", **owner),
                      readonly=True)
    for check in checks:
        assert batch in str(check) and "HIDDEN_SESSION" not in str(check)
    assert snapshot(home) == before
    receipt = dict(**owner, note_id="bf-1", actor="user", batch_id=batch)
    call(home, "partner_backflow_requeue", reason="retry", delivered_run=run.name, **receipt)
    partner.record_finish(home, **owner, relay_run=run.name)
    fresh = deliver()
    assert fresh != batch
    call(home, "partner_backflow_resolve", disposition="adopted", evidence="old", denied=True, **receipt)
    receipt.update(batch_id=fresh, disposition="adopted", resolved_run=run.name)
    call(home, "partner_backflow_resolve", denied=True, **receipt)
    note = call(home, "partner_backflow_resolve", evidence="new", **receipt)
    assert call(home, "partner_backflow_resolve", evidence="new", **receipt) == note
    call(home, "partner_backflow_resolve", denied=True, evidence="different", **receipt)
    record = partner.partner_path(home, **owner)
    assert json.loads(record.read_text())["delivered_backflow"][0]["status"] == "adopted"
    outside = home.parent / "outside"
    record.rename(outside)
    record.symlink_to(outside)
    call(home, "partner_show", denied=True, **owner)


def test_bound_status_and_diff_never_inspect_external_rollouts(home, monkeypatch):
    repo = git_repo(home.parent / "repo")
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0)
    wt = Path(store.load(run)["workspace"]["worktree_path"])
    (wt / "feature").write_text("locked")
    result = call(home, "post", run_id=run.name, actor="worker", kind="READY_FOR_REVIEW", at=1, body="done")
    sha = result["event"]["checkpoint_sha"]
    directory = run / "attempts" / "attempt-1"
    directory.mkdir(parents=True)
    events = directory / "events.jsonl"
    events.write_text(json.dumps({"type": "thread.started", "thread_id": "HIDDEN_THREAD"}) + "\n")
    with store.locked(run):
        state = store.load(run)
        state["attempts"].append(dict(attempt_id=directory.name, attempt_dir=str(directory),
                                      role="worker", provider="codex", status="finished", gate_seq=1))
        store.commit(run, state)

    inspected = []

    def record_inspection(path):
        inspected.append(path)
        return []

    monkeypatch.setattr(providers, "inspect_subagent_delegations", record_inspection)
    scope = dict(run_id=run.name, readonly=True)
    status = call(home, "get_status", run_id=run.name, options=scope)
    assert status["locked_sha"] == sha and "HIDDEN_THREAD" not in str(status)
    diff = call(home, "get_diff", run_id=run.name, options=scope)
    assert diff["checkpoint_sha"] == sha and "locked" in diff["diff"]
    assert not inspected
    saved = home.parent / "outside"
    events.rename(saved)
    events.symlink_to(saved)
    call(home, "get_status", run_id=run.name, options=scope, denied=True)
    call(home, "get_diff", run_id=run.name, options=scope, denied=True)
    assert not inspected


def test_writable_notice_exact_protocol_id_and_role_schema(home):
    for opts in ([], ["--readonly"], ["--role", "worker"], ["--role", "reviewer"]):
        data = b"".join(map(frame, [INIT, READY, rpc("tools/list"), rpc("ping", ident=SECRET)]))
        proc = subprocess.run(["./bin/relay", "mcp", "--state-root", home, *opts], cwd=ROOT,
                              input=data, capture_output=True, check=True, timeout=15)
        assert not proc.stderr
        init, listing, pong = map(json.loads, proc.stdout.splitlines())
        assert pong["id"] == SECRET
        assert ("--readonly" in init["result"].get("instructions", "")) == ("--readonly" not in opts)
        if "--role" in opts:
            post = next(x for x in listing["result"]["tools"] if x["name"] == "relay_post")
            assert post["inputSchema"]["properties"]["actor"]["enum"] == [opts[-1]]


def test_request_binding_and_stale_attempt(home, monkeypatch):
    run = new_run(home)
    args = dict(run_id=run.name, request_id="draft")
    call(home, "steer", body="a", **args)
    conflict = call(home, "steer", body="b", denied=True, **args)
    assert conflict["code"] == "IDEMPOTENCY_CONFLICT" and conflict["current_revision"] == 1
    assert conflict["next_action"] and not conflict["retryable"] and conflict["field"] == "request_id"
    call(home, "steer", run_id=run.name, body="b", expected_revision=2, denied=True)
    state = store.load(run)
    state["attempts"] = [dict(attempt_id="active", attempt_dir=str(run / "attempts/active"),
                              status="running", scope_unit="unavailable.scope", pid=999999)]
    store.commit(run, state)
    assert call(home, "get_status", run_id=run.name)["attempt_id"] == "active"
    args["request_id"] = "cancel"
    for attempt in ({}, {"expected_attempt_id": "old"}):
        assert call(home, "cancel", denied=True, **args, **attempt)["code"] == "ATTEMPT_MISMATCH"
    monkeypatch.setattr("agent_relay.runtime.scope_active", lambda unit: "unknown")
    args["expected_attempt_id"] = "active"
    result = call(home, "cancel", **args)
    assert not result["cancelled"][0]["terminated"] and result["cancelled"][0]["reason"]
    assert call(home, "cancel", **args) == result
    assert call(home, "cancel", denied=True, action="STOP", **args)["code"] == "IDEMPOTENCY_CONFLICT"


def test_status_and_cached_diff_pages(home, monkeypatch):
    run = new_run(home)
    state = store.load(run)
    state["steering"] = [dict(id=f"st-{i}", status="queued", time="now", body="中"*12000) for i in range(59)]
    review = run / "checkpoints/rev_1/review"
    review.mkdir(parents=True)
    state["checkpoints"] = [dict(rev=1, review=str(review))]
    store.commit(run, state)
    bad = new_run(home)
    (bad / "state.json").write_text("broken")
    assert [r["id"] for r in call(home, "list_runs")["runs"]] == [run.name]
    status = call(home, "get_status", run_id=run.name)
    assert len(json.dumps(status).encode()) < 4096 and status["steering_count"] == 59
    assert "steering" not in status and "verifications" not in status
    args = dict(run_id=run.name, detail="steering")
    page = call(home, "get_status", **args)
    assert page["truncated"] and len(page["detail"].encode()) <= 12288
    assert call(home, "get_status", cursor=page["next_cursor"], **args)["detail"]
    path = review / "changes.patch"
    path.write_text("Authorization: Basic hidden\n" + "汉字"*90)
    ctx = mcp_server.Context(home, "readonly", None)
    reads = []
    original = mcp_server._read_text

    def track(stream, limit):
        reads.append(limit)
        return original(stream, limit)

    monkeypatch.setattr(mcp_server, "_read_text", track)
    args = dict(run_id=run.name, max_bytes=32)
    diff = mcp_server._diff(ctx, args)
    assert "hidden" not in diff["diff"] and diff["redacted"]
    args["cursor"] = diff["next_cursor"]
    assert mcp_server._diff(ctx, args)["diff"] and len(reads) == 2
    assert not mcp_server.Session(ctx).ctx.pages
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    with pytest.raises(store.ConflictError, match="Restart"):
        mcp_server._diff(ctx, args)
    monkeypatch.setattr(mcp_server, "_CACHE_BYTES", 1)
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: 1e12)
    mcp_server._diff(ctx, dict(run_id=run.name))
    assert not ctx.pages


def test_verify_orphan_requires_fresh_manual_approval(home, monkeypatch):
    from agent_relay import runtime
    repo = git_repo(home.parent / "repo")
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0, verify_policy="ask",
                  verify_cmd="true", verify_timeout=5)
    sha = store.post_event(run, actor="worker", kind="READY_FOR_REVIEW", at=1, body="done")["event"]["checkpoint_sha"]
    args = dict(run_id=run.name, verify_id="v-1", sha=sha)
    call(home, "verify_approve", request_id="approve", **args)
    with monkeypatch.context() as patch:
        patch.setattr(verification, "execute", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            runtime.run_verification(run, "v-1", request_id="interrupted")
    state = store.load(run)
    state["verifications"][0]["attempts"][0]["owner_start"] = "stale"
    store.commit(run, state)
    assert runtime.run_verification(run, "v-1", request_id="interrupted")["status"] == "unknown"
    assert not call(home, "verify_run", **args)["executed"]
    call(home, "verify_approve", denied=True, **args)
    store.verify_approve(run, "v-1", expected_sha=sha)
    result = call(home, "verify_run", request_id="run", **args)
    assert result["status"] == "pass" and call(home, "verify_run", request_id="run", **args) == result
    assert "pid_start" in store.load(run)["verifications"][0]["attempts"][-1]


def test_state_parent_alias_with_git_delivery(tmp_path):
    physical = tmp_path / "private/var/folders"
    physical.mkdir(parents=True)
    alias = tmp_path / "var"
    alias.symlink_to(physical.parent, target_is_directory=True)
    home = alias / "folders/state"
    repo = git_repo(alias / "folders/repo")
    run = new_run(home, repo=repo, worktree=True, min_free_gib=0)
    wt = Path(store.load(run)["workspace"]["worktree_path"])
    (wt / "target").write_text("changed")
    store.post_event(run, actor="worker", at=1, kind="READY_FOR_REVIEW", body="done")
    assert call(home, "get_status", run_id=run.name)["revision"] == 2
    assert "changed" in call(home, "get_diff", run_id=run.name)["diff"]
    call(home, "steer", run_id=run.name, body="check")
    assert len(store.load(physical / "state/runs" / run.name)["steering"]) == 1
    checkpoint.preflight(run, store.load(run))
    local = git_repo(home / "local")
    assert call(home, "panel_init", repo=str(local), brief="review", panel_id="local")["panel_id"] == "local"
    (home / "link").symlink_to(local, target_is_directory=True)
    call(home, "panel_init", repo=str(home / "link"), brief="no", panel_id="linked", denied=True)
    call(home, "panel_init", repo=str(home / "../repo"), brief="no", panel_id="escape", denied=True)
    assert checkpoint.read_file(local, "target")[0] == b"1"
    (local / "link").symlink_to(repo, target_is_directory=True)
    with pytest.raises(OSError):
        checkpoint.read_file(local, "link/target")


def test_parent_alias_does_not_authorize_links_at_or_below_root(tmp_path):
    physical = tmp_path / "private"
    physical.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(physical, target_is_directory=True)
    home = alias / "state"
    run = new_run(home)
    root_link = alias / "redirect"
    root_link.symlink_to(home, target_is_directory=True)
    out = io.BytesIO()
    assert mcp_server.serve(io.BytesIO(frame(INIT)), out, state_root=root_link) == 1
    assert not out.getvalue()
    saved = physical / "saved"
    run.rename(saved)
    run.symlink_to(saved, target_is_directory=True)
    before = snapshot(saved)
    call(home, "get_status", run_id=run.name, denied=True)
    call(home, "steer", run_id=run.name, body="denied", denied=True)
    assert snapshot(saved) == before
