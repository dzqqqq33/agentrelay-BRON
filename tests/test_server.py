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

    def _start_srv(self, bound_run=None, writable=True):
        httpd, srv_state = server.create_server(root=self.runs, bound_run=bound_run, writable=writable, port=0)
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
