"""Pure-stdlib loopback HTTP server (`relay serve [RUN]`) with Host/Origin/token & 409 conflict guards."""
import errno, hashlib, json, os, re, secrets, sys, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread, Lock
from urllib.parse import parse_qs, urlparse

from . import config, panel, panel_io, roles, observe, runtime, store

DEFAULT_PORT = 8765
RUN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
WEB_DIR = Path(__file__).resolve().parent / "web"

class RelayServerState:
    def __init__(self, *, root: Path, bound_run: Path | None, writable: bool, host: str, port: int, panel_control: bool = False):
        self.root = root.resolve()
        self.bound_run = bound_run.resolve() if bound_run else None
        self.bound_run_id = self.bound_run.name if self.bound_run else None
        self.writable = bool(writable and self.bound_run is not None)
        self.panel_control = bool(panel_control and writable and not bound_run)
        self.host = host
        self.port = port
        self.fallback_from_port: int | None = None
        self.bootstrap_code = secrets.token_urlsafe(32)
        self.bootstrap_consumed = False
        self.session_token = secrets.token_urlsafe(32)

    def resolve_run(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
            raise ValueError("Invalid run ID")
        if self.bound_run_id and run_id != self.bound_run_id:
            raise PermissionError("This server session is scoped to a single run")
        return self.bound_run or self.root / run_id

def _panels(srv):
    if srv.bound_run:
        return []

    root = srv.root.parent / "panels"
    if root.is_symlink() or not root.is_dir():
        return []
    rows = []
    for directory in sorted(root.iterdir()):
        pid = directory.name
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", pid):
            continue
        try:
            state = json.loads(panel_io.read_text(root, directory / "panel.json", 4 * 1024 * 1024))
            if state["panel_id"] != pid:
                continue
            analysts = state["profile"]["analysts"]
            submitted = state.get("r1_submissions", {})
            if not isinstance(analysts, list) or not analysts or not isinstance(submitted, dict):
                continue
            status = state['status']
            step, command = observe.panel_action(state)
            if step == 'execute' and state.get('execution'):
                step = None
            hint = 'relay ' + command if step else None
            rows.append(dict(panel_id=pid, status=status, updated_at=state.get("updated_at"), action=step, command=hint,
                             run_id=Path((state.get("execution") or {}).get("run_path") or "").name,
                             r1_total=len(analysts), r1_received=sum(a["role_id"] in submitted for a in analysts)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    return rows

def _panel_detail(srv, pid):

    if srv.bound_run:
        raise PermissionError("Run-scoped session")
    root = panel_io.state_root(srv.root.parent)
    st = panel_io.read_panel(root, pid)
    directory = root / "panels" / pid
    prof = roles.WorkflowProfile.from_dict(st["profile"])
    weights = prof.normalized_weights()
    rec = st.get("weight_recommendation") or {}
    source = Path(rec.get("benchmarks_source") or "profile").name
    if rec.get("benchmark_sources"):
        source = ", ".join(rec["benchmark_sources"])
    analysts = [
        dict(role_id=a.role_id, model=a.model, provider=a.provider,
             initial_weight=st.get("initial_weights", weights)[a.role_id],
             effective_weight=weights[a.role_id], source=source,
             unranked=a.role_id in rec.get("unranked_roles", []))
        for a in prof.analysts
    ]
    first = {}
    for role, meta in st["r1_submissions"].items():
        raw = json.loads(panel_io.read_text(root, panel_io.r1_path(root, directory, role)))
        digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
        if meta.get("checked_by") and digest != meta.get("submission_digest"):
            raise ValueError("Checked submission changed")
        item = panel.validate_r1_payload(raw)
        panel._attribute(item["evidence"], role, meta.get("checked_by"))
        first[role] = item

    def text_lists(row, names):
        return {name: [v for v in row[name] if isinstance(v, str)]
                for name in names.split() if isinstance(row.get(name), list)}

    timeline = []
    for n in range(1, prof.arbitration.min_debate_rounds + 1):
        rows = first if n == 1 else st["rounds"].get(str(n), {})
        entries = []
        for role in weights:
            if role in rows:
                row = rows[role]
                evidence = [panel_io.fields(ev, "claim type ref verified submitted_by checked_by")
                            for ev in row.get("evidence", [])]
                entries.append(dict(role_id=role, evidence=evidence,
                                    **panel_io.fields(row, "stance_summary approach_id"),
                                    user_answers={qid: val for qid, val in row.get("user_answers", {}).items()
                                                  if re.fullmatch(r"q[0-9]+", qid) and isinstance(val, str)},
                                    **text_lists(row, "recommended_plan risks challenges responses "
                                                      "responding_to unresolved dispositions")))
        timeline.append(dict(round=n, entries=entries))
    arb = {}
    if st.get("arbitration"):
        raw = json.loads(panel_io.read_text(root, directory / "arbitration.json"))
        arb = panel_io.fields(raw, "decision status adopted_approach rationale")
        arb.update(text_lists(raw, "adopted_plan unresolved"))
        arb["minority_dissent"] = [panel_io.fields(d, "role_id approach_id stance_summary")
                                   for d in raw.get("minority_dissent", [])]
    spec_summary = ""
    if st.get("spec"):
        _, spec, _ = panel.verify_locked_spec(root, pid, reader=lambda p: panel_io.read_text(directory, p))
        spec_summary = "\n".join(spec["recommended_plan"])[:1500]
    return panel_io.redact(dict(panel_id=pid, status=st["status"], current_round=st.get("current_round"),
                                revision=panel.revision(st), paused_from=st.get("paused_from"),
                                parent_panel=st.get("parent_panel"), interventions=st.get("interventions", []),
                                focus=st.get("focus"), snapshot_date=rec.get("snapshot_date"),
                                analysts=analysts, rounds=timeline, arbitration=arb, spec_summary=spec_summary))

def _inbox(srv, panels):
    groups = dict(human=[], review=[], panels=[p for p in panels if p["action"]])
    paths = [srv.bound_run] if srv.bound_run else sorted(srv.root.glob("*"))
    for run in paths:
        if not RUN_ID_RE.fullmatch(run.name) or run.is_symlink() or (run / "state.json").is_symlink():
            continue
        try:
            state = store.load(run)
            ids = [s["id"] for s in store.unresolved_steering(state)]
            sync = (state.get("workspace") or {}).get("sync_status")
            turn = state["next"]
            reasons = [k for k, active in [('user', turn == 'user'), ('steering', ids),
                                           ('sync_failed', sync == 'failed')] if active]
            if reasons or turn == "reviewer":
                groups["human" if reasons else "review"].append(dict(
                    id=run.name, next=turn, reasons=reasons or ["review"],
                    unresolved_steering_ids=ids, sync_status=sync))
        except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError, RecursionError):
            continue
    return dict(groups, all_panels=panels)

def _write(srv, path, data):
    if path == '/api/panel/control':
        if not srv.panel_control:
            raise PermissionError('Start relay serve --panel-control to enable panel actions')
        return dict(panel_id=panel.control(srv.root.parent, data))
    if not srv.writable:
        raise PermissionError('Read-only server mode')
    run = srv.resolve_run(data.get('id'))
    rid, rev = data.get('request_id'), data.get('expected_revision')
    body, sha = str(data.get('body') or ''), data.get('expected_sha')
    if path == '/api/steer':
        res = store.steer_add(run, body, resume=bool(data.get('resume')), expected_revision=rev, request_id=rid)
    elif path == '/api/steer-clear':
        target = str(data.get('target') or 'all').strip()
        if not re.fullmatch(r'all|st-\d+', target):
            raise ValueError('Invalid steering target')
        res = store.steer_clear(run, target, request_id=rid)
    elif path == '/api/pause':
        action = data.get('action', 'PAUSE')
        if action not in ('PAUSE', 'STOP'):
            raise ValueError('Expected PAUSE or STOP')
        res = store.cancel_run(run, action=action, body=str(data.get('reason') or 'Logical pause from web dashboard'),
                               hard_kill=False, require_attempt=True, expected_attempt_id=data.get('expected_attempt_id'),
                               expected_revision=rev, request_id=rid)
    elif path == '/api/user-reply':
        kind = data.get('kind')
        if kind not in ('ANSWER', 'ACCEPT', 'STOP'):
            raise ValueError('Unsupported user reply kind')
        res = store.post_event(run, actor='user', at=int(data.get('at')), kind=kind, body=body,
                               expected_sha=sha, steer_dispositions=data.get('steer_dispositions'), request_id=rid)
    elif path in ('/api/verify-approve', '/api/verify-waive'):
        vid = str(data.get('verify_id') or '')
        args = dict(expected_sha=str(sha or ''), approver='web_user', request_id=rid)
        if path.endswith('waive'):
            res = store.verify_waive(run, vid, reason=str(data.get('reason') or ''), **args)
        else:
            res = store.verify_approve(run, vid, **args)
            if res.get('changed') and data.get('run_now', True):
                Thread(target=runtime.run_verification, args=(run, vid), daemon=True).start()
    else:
        return None
    return dict(result=res)

def _read(srv, path, q):
    if path == '/api/panel':
        return dict(panel=_panel_detail(srv, q.get('id', '')))
    if path in ('/api/panels', '/api/inbox'):
        panels = _panels(srv)
        return dict(panels=panels) if path == '/api/panels' else _inbox(srv, panels)
    if path == '/api/runs':
        if srv.bound_run:
            data = dict(runs=[observe.run_status(srv.bound_run, light=True)], overlaps=[])
        else:
            data = observe.list_runs(srv.root, include_all=q.get('all') in ('1', 'true'))
    elif path == '/api/run':
        data = observe.run_detail(srv.resolve_run(q.get('id')), tail_n=max(5, min(100, int(q.get('tail', 40)))))
    else:
        return None
    tag = hashlib.sha1(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    if tag == q.get('etag'):
        return dict(unchanged=True, etag=tag)
    return dict(unchanged=False, etag=tag, **(data if path.endswith('runs') else dict(run=data)))

def make_handler(srv):
    exchange = Lock()
    meta = dict(writable=srv.writable, panel_control=srv.panel_control, bound_run_id=srv.bound_run_id)
    assets = {'/': 'text/html', '/styles.css': 'text/css', '/app.js': 'application/javascript',
              '/preload.js': 'application/javascript'}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # URLs may contain the bootstrap secret.

        def send(self, code, body, mime='application/json'):
            if isinstance(body, dict):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', mime + '; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def dispatch(self):
            parsed = urlparse(self.path)
            path, headers = parsed.path, self.headers
            hosts = ('127.0.0.1', 'localhost')
            ports = tuple(f'{h}:{srv.port}' for h in hosts)
            if headers.get('Host', '').strip().lower() not in hosts + ports:
                raise PermissionError('Invalid Host header')
            write = self.command == 'POST'
            if write:
                if (headers.get('Origin', '').strip().lower() not in ['http://' + h for h in ports]
                        or headers.get_content_type() != 'application/json'):
                    raise PermissionError('Invalid Origin or Content-Type')
                length = int(headers.get('Content-Length', 0))
                if not 0 < length <= 131072:
                    raise ValueError('Invalid or oversized request body')
                data = json.loads(self.rfile.read(length).decode())
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                if path == '/api/auth/exchange':
                    with exchange:
                        if srv.bootstrap_consumed or not secrets.compare_digest(str(data.get('bootstrap')), srv.bootstrap_code):
                            return self.send(401, dict(error='Invalid or already-consumed bootstrap token'))
                        srv.bootstrap_consumed = True
                    return self.send(200, dict(meta, ok=True, token=srv.session_token))
            elif path in assets:
                body = b'/* standalone */' if path == '/preload.js' else (WEB_DIR / (path[1:] or 'index.html')).read_bytes()
                return self.send(200, body, assets[path])
            elif path == '/api/meta':
                return self.send(200, dict(meta, ok=True, standalone=True, requires_auth=True))
            if not secrets.compare_digest(headers.get('X-Relay-Token', '').strip(), srv.session_token):
                return self.send(401, dict(error='Unauthorized'))
            q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            payload = _write(srv, path, data) if write else _read(srv, path, q)
            return self.send(404, dict(error='Not found')) if payload is None else self.send(200, dict(ok=True, **payload))

        def do_GET(self):
            try:
                self.dispatch()
            except store.ConflictError as exc:
                self.send(409, dict(error=str(exc), conflict=True, code=exc.code))
            except PermissionError as exc:
                self.send(403, dict(error=str(exc)))
            except (ValueError, TypeError, OSError, KeyError, AttributeError, StopIteration, RecursionError) as exc:
                self.send(400, dict(error='Panel unavailable' if self.path.startswith('/api/panel?') else str(exc)))
            except Exception:
                self.send(500, dict(error='Internal error'))
        do_POST = do_GET
    return Handler

def create_server(*, root=None, bound_run=None, writable=True, panel_control=False, port=None):
    host = "127.0.0.1"
    eff_root = (root or config.runs_root()).resolve()
    requested_default = port is None
    target_port = DEFAULT_PORT if requested_default else int(port)
    if not (0 <= target_port <= 65535):
        raise ValueError(f"Invalid port {target_port}: expected 0..65535")
    srv_state = RelayServerState(root=eff_root, bound_run=bound_run, writable=writable, panel_control=panel_control,
                                 host=host, port=target_port)
    handler_cls = make_handler(srv_state)
    fallback_from: int | None = None
    try:
        httpd = ThreadingHTTPServer((host, target_port), handler_cls)
    except OSError as exc:
        if requested_default and (exc.errno in (errno.EADDRINUSE, errno.EACCES) or exc.errno is None):
            fallback_from = target_port
            httpd = ThreadingHTTPServer((host, 0), handler_cls)
        else:
            raise
    srv_state.port = httpd.server_address[1]
    srv_state.fallback_from_port = fallback_from
    return httpd, srv_state

def serve_forever(*, open_browser=False, **options):
    httpd, srv = create_server(**options)
    port = srv.port
    mode = 'PANEL CONTROL' if srv.panel_control else 'WRITABLE' if srv.writable else 'READ-ONLY'
    url = f"http://127.0.0.1:{port}/?bootstrap={srv.bootstrap_code}"
    if srv.fallback_from_port:
        print(f"Port {srv.fallback_from_port} is in use; switched to available loopback port {port}.")
    print(f"agent-relay [{mode}] {srv.bound_run or srv.root}\nLocal browser (open once): {url}")
    print(f"Remote SSH tunnel: ssh -N -L {port}:127.0.0.1:{port} <host>", flush=True)
    local = _has_local_browser_env()
    if open_browser:
        try:
            opened = local and webbrowser.open(url)
        except Exception:
            opened = False
        if not opened:
            print("Could not open a local browser automatically. Open the URL above manually.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()

def _has_local_browser_env():
    variables = ('DISPLAY', 'WAYLAND_DISPLAY', 'BROWSER', 'WSL_DISTRO_NAME')
    return sys.platform in ('darwin', 'win32') or any(map(os.getenv, variables))
