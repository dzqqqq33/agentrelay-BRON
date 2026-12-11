"""Tests for standalone `relay serve`: Host/Origin/CSRF, one-time token, 409 conflicts, idempotency, read-only."""
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import unittest
import urllib.error
import urllib.request

from agent_relay import checkpoint, config, server, store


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
