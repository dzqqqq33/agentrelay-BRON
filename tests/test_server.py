"""Tests for standalone `relay serve`: Host/Origin/CSRF, one-time token, 409 conflicts, idempotency, read-only."""
import contextlib
import errno
import io
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest import mock
import urllib.error
import urllib.request

from agent_relay import checkpoint, cli, config, server, store


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(config.temp_dir()))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runs = self.base / "runs"
        self.trees = self.base / "trees"
        self.repo = self.base / "repo"
        self.runs.mkdir()
        self.repo.mkdir()
        checkpoint.git(self.repo, "init", "-q", "-b", "main")
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@e.com"], check=True)
        (self.repo / "a.txt").write_text("1\n", encoding="utf-8")
        checkpoint.git(self.repo, "add", "a.txt")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)
        self.run = store.init_run(
            root=self.runs,
            wt_root=self.trees,
            brief="server test",
            worker="codex",
            reviewer="manual",
            participants={"worker": {"provider": "codex"}, "reviewer": {"provider": "manual"}},
            runtime_config=None,
            repo=self.repo,
            worktree=True,
            min_free_gib=0.0,
        )

    def _start_srv(self, bound_run=None, writable=True, panel_control=False):
        httpd, srv_state = server.create_server(root=self.runs, bound_run=bound_run, writable=writable, port=0, panel_control=panel_control)
        t = Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        return httpd, srv_state

    def _req(self, port, path, method="GET", body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_security_one_time_bootstrap_origin_idempotency_and_409_conflict(self):
        _, st = self._start_srv(bound_run=self.run, writable=True)
        origin = f"http://127.0.0.1:{st.port}"

        # Unauthenticated GET rejected (401)
        code, _ = self._req(st.port, "/api/runs")
        self.assertEqual(code, 401)

        # Evil Origin rejected (403)
        code, _ = self._req(st.port, "/api/auth/exchange", method="POST",
                            body={"bootstrap": st.bootstrap_code}, headers={"Origin": "http://evil.example"})
        self.assertEqual(code, 403)

        # Valid one-time bootstrap exchange succeeds ONCE
        code, ex = self._req(st.port, "/api/auth/exchange", method="POST",
                             body={"bootstrap": st.bootstrap_code}, headers={"Origin": origin})
        self.assertEqual(code, 200)
        tok = ex["token"]
        code2, _ = self._req(st.port, "/api/auth/exchange", method="POST",
                             body={"bootstrap": st.bootstrap_code}, headers={"Origin": origin})
        self.assertEqual(code2, 401)

        auth = {"Origin": origin, "X-Relay-Token": tok}

        # Idempotent steer: duplicate request_id produces ONLY ONE queued item
        c1, r1 = self._req(st.port, "/api/steer", method="POST",
                           body={"id": self.run.name, "body": "note A", "request_id": "dup-1"}, headers=auth)
        c2, r2 = self._req(st.port, "/api/steer", method="POST",
                           body={"id": self.run.name, "body": "note A", "request_id": "dup-1"}, headers=auth)
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(r1["result"]["steering"]["id"], r2["result"]["steering"]["id"])
        self.assertEqual(len(store.load(self.run)["steering"]), 1)

        # Dual-tab user reply race: second tab with stale revision gets 409 Conflict
        store.post_event(self.run, actor="user", at=1, kind="PAUSE", body="pause")
        ok_code, _ = self._req(st.port, "/api/user-reply", method="POST",
                               body={"id": self.run.name, "at": 2, "kind": "ANSWER", "body": "tab1", "request_id": "t1"}, headers=auth)
        self.assertEqual(ok_code, 200)
        stale_code, stale_body = self._req(st.port, "/api/user-reply", method="POST",
                                           body={"id": self.run.name, "at": 2, "kind": "ANSWER", "body": "tab2", "request_id": "t2"}, headers=auth)
        self.assertEqual(stale_code, 409)
        self.assertTrue(stale_body.get("conflict"))

    def test_overview_server_is_readonly_and_single_run_readonly_flag(self):
        _, st = self._start_srv(bound_run=None, writable=True)  # overview MUST still be read-only
        self.assertFalse(st.writable)
        origin = f"http://127.0.0.1:{st.port}"
        _, ex = self._req(st.port, "/api/auth/exchange", method="POST",
                          body={"bootstrap": st.bootstrap_code}, headers={"Origin": origin})
        code, _ = self._req(st.port, "/api/steer", method="POST",
                            body={"id": self.run.name, "body": "nope"},
                            headers={"Origin": origin, "X-Relay-Token": ex["token"]})
        self.assertEqual(code, 403)

    def _occupy_loopback_port(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock.getsockname()[1]

    def test_default_port_auto_fallback_when_occupied(self):
        busy_port = self._occupy_loopback_port()
        with mock.patch.object(server, "DEFAULT_PORT", busy_port):
            httpd, st = server.create_server(root=self.runs, bound_run=self.run, writable=True, port=None)
            t = Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            self.addCleanup(httpd.shutdown)
            self.addCleanup(httpd.server_close)
            self.assertNotEqual(st.port, busy_port)
            self.assertGreater(st.port, 0)
            self.assertEqual(st.fallback_from_port, busy_port)
            code, meta = self._req(st.port, "/api/meta")
            self.assertEqual(code, 200)
            self.assertTrue(meta["ok"])

    def test_explicit_occupied_port_raises_without_fallback(self):
        busy_port = self._occupy_loopback_port()
        with self.assertRaises(OSError) as ctx:
            server.create_server(root=self.runs, bound_run=self.run, writable=True, port=busy_port)
        self.assertEqual(ctx.exception.errno, errno.EADDRINUSE)

    def test_explicit_port_zero_allocates_free_port(self):
        httpd, st = server.create_server(root=self.runs, bound_run=self.run, writable=True, port=0)
        self.addCleanup(httpd.server_close)
        self.assertGreater(st.port, 0)
        self.assertIsNone(st.fallback_from_port)

    def test_serve_cli_flags_and_open_browser_behavior(self):
        parser = cli.build_parser()
        default_args = parser.parse_args(["serve"])
        self.assertIsNone(default_args.port)
        self.assertFalse(default_args.open_browser)

        open_args = parser.parse_args(["serve", "--open", "--port", "0"])
        self.assertEqual(open_args.port, 0)
        self.assertTrue(open_args.open_browser)

        busy_port = self._occupy_loopback_port()
        opened_urls: list[str] = []

        def fake_open(url: str) -> bool:
            opened_urls.append(url)
            return True

        buf = io.StringIO()
        with (
            mock.patch.object(server, "DEFAULT_PORT", busy_port),
            mock.patch.object(server, "_has_local_browser_env", return_value=True),
            mock.patch.object(server.webbrowser, "open", side_effect=fake_open),
            mock.patch.object(server.ThreadingHTTPServer, "serve_forever", return_value=None),
            contextlib.redirect_stdout(buf),
        ):
            server.serve_forever(root=self.runs, bound_run=self.run, writable=True, port=None, open_browser=True)
        out = buf.getvalue()
        self.assertEqual(len(opened_urls), 1)
        self.assertIn(f"Port {busy_port} is in use; switched to available loopback port ", out)
        self.assertIn("ssh -N -L ", out)
        self.assertIn(opened_urls[0], out)

        # Browser open failure prints fallback guidance without crashing
        buf_fail = io.StringIO()
        with (
            mock.patch.object(server, "_has_local_browser_env", return_value=True),
            mock.patch.object(server.webbrowser, "open", side_effect=RuntimeError("no browser")),
            mock.patch.object(server.ThreadingHTTPServer, "serve_forever", return_value=None),
            contextlib.redirect_stdout(buf_fail),
        ):
            server.serve_forever(root=self.runs, bound_run=self.run, writable=True, port=0, open_browser=True)
        self.assertIn("Could not open a local browser automatically", buf_fail.getvalue())

    def _authenticated(self, bound=None):
        _, st = self._start_srv(bound_run=bound)
        headers = {"Origin": f"http://127.0.0.1:{st.port}"}
        code, result = self._req(st.port, "/api/auth/exchange", "POST", {"bootstrap": st.bootstrap_code}, headers)
        self.assertEqual(code, 200)
        headers["X-Relay-Token"] = result["token"]
        return st.port, headers

    def test_panel_control_requires_separate_permission_and_revision(self):
        from agent_relay import panel, roles

        panel.init_panel(self.base, panel_id="scope", mode="research", repo=self.repo,
                         brief="check", profile=roles.default_profile())
        path = "/api/panel/control"
        port, auth = self._authenticated()
        self.assertEqual(self._req(port, path, "POST", {}, auth)[0], 403)
        _, st = self._start_srv(panel_control=True)
        self.assertFalse(st.writable)
        headers = {"Origin": f"http://127.0.0.1:{st.port}"}
        self.assertEqual(self._req(st.port, path, "POST", {}, headers)[0], 401)
        _, receipt = self._req(st.port, "/api/auth/exchange", "POST", {"bootstrap": st.bootstrap_code}, headers)
        headers["X-Relay-Token"] = receipt["token"]
        _, data = self._req(st.port, "/api/panel?id=scope", headers=headers)
        payload = dict(action="pause", text="new question", id="scope", revision=data["panel"]["revision"])
        self.assertEqual(self._req(st.port, path, "POST", payload, dict(headers, Origin="null"))[0], 403)
        self.assertEqual(self._req(st.port, path, "POST", payload, headers)[0], 200)
        self.assertEqual(self._req(st.port, path, "POST", payload, headers)[0], 409)
        self.assertEqual(self._req(st.port, "/api/steer", "POST", {}, headers)[0], 403)

    def test_serve_with_aliased_parent(self):
        alias = self.base / "var"
        physical = self.base / "private/var"
        physical.mkdir(parents=True)
        alias.symlink_to(physical, target_is_directory=True)
        self.runs = alias / "folders/runs"
        run = store.init_run(root=self.runs, wt_root=alias / "trees", brief="via alias",
                             worker="generic", reviewer="manual", participants={}, runtime_config=None)
        port, headers = self._authenticated(self.runs / run.name)
        code, data = self._req(port, "/api/run?id=" + run.name, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(data["run"]["id"], run.name)
        code, _ = self._req(port, "/api/steer", "POST", {"id": run.name, "body": "note"}, headers)
        self.assertEqual(code, 200)
        self.assertEqual(store.load(physical / "folders/runs" / run.name)["steering"][0]["body"], "note")

    def test_live_debate_scope_and_evidence(self):
        from agent_relay import panel, roles
        port, headers = self._authenticated()
        url = "/api/panel?id=study"
        self.assertEqual(self._req(port, url)[0], 401)
        bound, auth = self._authenticated(self.run)
        self.assertEqual(self._req(bound, url, headers=auth)[0], 403)
        prof = roles.default_profile()
        panel.init_panel(self.base, brief="private brief", repo=self.repo, panel_id="study",
                         profile=prof, mode="research", focus="overall")
        def detail():
            code, body = self._req(port, url, headers=headers)
            self.assertEqual(code, 200, body)
            self.assertNotIn("private brief", str(body))
            return body["panel"]

        self.assertAlmostEqual(sum(a["effective_weight"] for a in detail()["analysts"]), 1)
        for role in prof.analysts:
            payload = dict(approach_id="primary_plan", stance_summary="same", recommended_plan=["plan"],
                           files_to_change=[], invariants=[], risks=[], proposed_verify_cmd="", confidence=.8,
                           evidence=[dict(claim="tested", type="test_output", ref="suite", verified=True)])
            panel.submit_r1(self.base, "study", role_id=role.role_id, payload=payload, checked_by="auditor")
        panel.arbitrate(self.base, "study")
        self.assertEqual(detail()["current_round"], 2)
        for n, field in [(2, "challenges"), (3, "responses")]:
            for role in prof.analysts:
                panel.submit_round(self.base, "study", role_id=role.role_id, round_number=n,
                                   payload={"stance_summary": "review", field: ["point"], "unresolved": ["gap"]})
        panel.arbitrate(self.base, "study")
        panel.lock_spec(self.base, "study")
        live = detail()
        self.assertEqual(live["spec_summary"], "plan")
        self.assertIn("gap", str(live["arbitration"]["unresolved"]))
        self.assertEqual(live["rounds"][0]["entries"][0]["evidence"][0]["checked_by"], "auditor")
        self.assertEqual(live["rounds"][2]["entries"][0]["responses"], ["point"])
        spec = self.base / "panels/study/spec.md"
        spec.unlink()
        spec.symlink_to(self.base / "panels/study/brief.md")
        self.assertIn(self._req(port, url, headers=headers)[0], (400, 403))

    def test_inbox_scope_and_panel_phases(self):
        from agent_relay import panel, roles
        port, headers = self._authenticated()
        for path in ("/api/panels", "/api/inbox"):
            self.assertEqual(self._req(port, path)[0], 401)
        panel.init_panel(self.base, brief="private prompt", repo=self.repo, panel_id="one", profile=roles.default_profile())
        root = self.base / "panels"
        (root / "bad").mkdir()
        (root / "bad/panel.json").write_text("{")
        (root / "linked").symlink_to(root / "one")
        st = panel.load_panel(self.base, "one")
        for status, action in (("collecting_r1", "run-r1"), ("collecting_r1", "arbitrate"),
                               ("r2_challenge_required", "challenge-r2"), ("ready_to_lock", "lock-spec"),
                               ("spec_locked", "execute"), ("launching", None)):
            if action == "arbitrate":
                st["r1_submissions"] = {a["role_id"]: {} for a in st["profile"]["analysts"]}
            st["status"] = status
            panel.save_panel(self.base, "one", st)
            code, data = self._req(port, "/api/panels", headers=headers)
            self.assertEqual(code, 200)
            self.assertEqual([p["action"] for p in data["panels"]], [action])
            self.assertNotIn("profile", str(data))
            inbox = self._req(port, "/api/inbox", headers=headers)[1]
            self.assertEqual(inbox["panels"], data["panels"] if action else [])
        store.post_event(self.run, actor="worker", at=1, kind="NEED_DECISION", body="review")
        def inbox():
            return self._req(port, "/api/inbox", headers=headers)[1]
        self.assertEqual(inbox()["review"][0]["id"], self.run.name)
        store.steer_add(self.run, "pending")
        self.assertEqual(inbox()["human"][0]["unresolved_steering_ids"], ["st-1"])
        self.assertFalse(inbox()["review"])
        state = store.load(self.run)
        state["next"] = "closed"
        state["workspace"].update(sync_status="failed", lifecycle="merged")
        store.commit(self.run, state)
        self.assertEqual(inbox()["human"][0]["reasons"], ["sync_failed"])
        self.assertEqual(self._req(port, "/api/runs", headers=headers)[1]["runs"][0]["id"], self.run.name)
        other = store.init_run(root=self.runs, wt_root=self.trees, brief="other", worker="generic",
                               reviewer="manual", participants={}, runtime_config=None)
        store.post_event(other, actor="user", at=1, kind="PAUSE", body="wait")
        port, headers = self._authenticated(other)
        self.assertFalse(self._req(port, "/api/panels", headers=headers)[1]["panels"])
        self.assertFalse(inbox()["panels"])
        self.assertEqual([x["id"] for x in inbox()["human"]], [other.name])
        self.assertEqual(inbox()["human"][0]["reasons"], ["user"])

    def test_pause_pins_attempt_revision_and_request(self):
        port, headers = self._authenticated(self.run)
        state = store.load(self.run)
        state["attempts"] = [dict(attempt_id="a2", gate_seq=1, status="claimed", attempt_dir=str(self.run))]
        state["workspace"]["sync_status"] = "failed"
        store.commit(self.run, state)
        detail = self._req(port, "/api/run?id=" + self.run.name, headers=headers)[1]["run"]
        self.assertEqual((detail["attempt_id"], detail["sync_status"]), ("a2", "failed"))
        payload = dict(id=self.run.name, action="PAUSE", expected_revision=1,
                       expected_attempt_id="a2", request_id="pause-1")
        def pause(**updates):
            return self._req(port, "/api/pause", "POST", dict(payload, **updates), headers)
        for wrong in ("a1", None):
            self.assertEqual(pause(expected_attempt_id=wrong)[1]["code"], "ATTEMPT_MISMATCH")
        self.assertEqual(pause(expected_revision=0)[1]["code"], "STALE_REVISION")
        self.assertEqual(store.load(self.run)["next"], "worker")
        first = pause()
        self.assertEqual(first[0], 200)
        self.assertEqual(first, pause())
        self.assertEqual(pause(action="STOP")[1]["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(store.load(self.run)["next"], "user")

    def test_user_accept_requires_explicit_disposition(self):
        port, headers = self._authenticated(self.run)
        store.steer_add(self.run, "check")
        state = store.load(self.run)
        store.inject_steering(state, store.pending_steering(state), "manual", 1)
        store.commit(self.run, state)
        store.post_event(self.run, actor="worker", at=1, kind="READY_FOR_REVIEW", red=True, body="done")
        body = dict(id=self.run.name, kind="ACCEPT", at=2, body="approved",
                    expected_sha=store.load(self.run)["events"][-1]["checkpoint_sha"])
        self.assertEqual(self._req(port, "/api/user-reply", "POST", body, headers)[0], 409)
        body["steer_dispositions"] = [dict(id="st-1", disposition="waived", reason="out of scope")]
        self.assertEqual(self._req(port, "/api/user-reply", "POST", body, headers)[0], 200)
        self.assertEqual(store.load(self.run)["steering"][0]["disposition"], "waived")
