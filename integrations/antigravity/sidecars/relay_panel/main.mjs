/**
 * Portable Antigravity Sidecar adapter for agent-relay (shares unified web/ assets).
 */
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const { SidecarApp, Response } = await import('sidecar_sdk').catch(() =>
  import(join(homedir(), '.gemini/antigravity/lib/node_modules/sidecar_sdk/index.mjs'))
);

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '../../../..');
const WEB_DIR = process.env.RELAY_WEB_DIR || join(REPO_ROOT, 'src/agent_relay/web');
const RELAY_HOME = process.env.RELAY_HOME || join(homedir(), '.agent-relay');
const RELAY_ROOT = process.env.RELAY_ROOT || join(RELAY_HOME, 'runs');
const PYTHON_BIN = process.env.RELAY_PYTHON || 'python3';
const RUN_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const NO_STORE = { 'Cache-Control': 'no-store' };

function runPath(id) {
  if (typeof id !== 'string' || !RUN_ID_RE.test(id)) throw new Error('Invalid run ID');
  return join(RELAY_ROOT, id);
}

function execRelay(args, { stdinText = null, timeoutMs = 15000 } = {}) {
  const env = { ...process.env };
  const srcDir = join(REPO_ROOT, 'src');
  if (existsSync(srcDir)) {
    env.PYTHONPATH = env.PYTHONPATH ? `${srcDir}:${env.PYTHONPATH}` : srcDir;
  }
  return new Promise((resolveP, rejectP) => {
    const child = spawn(PYTHON_BIN, ['-m', 'agent_relay.cli', ...args], { stdio: ['pipe', 'pipe', 'pipe'], env });
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; child.kill('SIGTERM'); }, timeoutMs);
    child.stdout.setEncoding('utf-8');
    child.stderr.setEncoding('utf-8');
    child.stdout.on('data', (c) => { stdout += c; });
    child.stderr.on('data', (c) => { stderr += c; });
    child.on('error', (err) => { clearTimeout(timer); rejectP(err); });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (timedOut) return rejectP(new Error('relay timed out'));
      if (code !== 0) return rejectP(new Error((stderr || stdout || `relay exited ${code}`).trim()));
      resolveP(stdout.trim());
    });
    if (stdinText !== null) child.stdin.write(stdinText);
    child.stdin.end();
  });
}

const hashOf = (s) => createHash('sha1').update(s).digest('hex').slice(0, 16);
const app = new SidecarApp();

app.page('/', () => new Response(readFileSync(join(WEB_DIR, 'index.html'), 'utf-8'), {
  contentType: 'text/html; charset=utf-8', headers: NO_STORE,
}));
for (const [route, [file, ct]] of Object.entries({
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'],
})) {
  app.api(route, () => new Response(readFileSync(join(WEB_DIR, file), 'utf-8'), { contentType: ct, headers: NO_STORE }), 'GET');
}

app.api('/api/runs', async (data) => {
  const args = ['ls', '--json'];
  if (data.all === '1' || data.all === 'true') args.push('--all');
  const raw = await execRelay(args);
  const etag = hashOf(raw);
  if (data.etag && data.etag === etag) return { ok: true, unchanged: true, etag };
  return { ok: true, unchanged: false, etag, ...JSON.parse(raw) };
}, 'GET');

app.api('/api/run', async (data) => {
  const rp = runPath(data.id);
  const tailN = Math.max(5, Math.min(100, parseInt(data.tail, 10) || 40));
  const raw = await execRelay(['status', rp, '--detail', '--tail', String(tailN)]);
  const etag = hashOf(raw);
  if (data.etag && data.etag === etag) return { ok: true, unchanged: true, etag };
  return { ok: true, unchanged: false, etag, run: JSON.parse(raw) };
}, 'GET');

app.api('/api/steer', async (data) => {
  const rp = runPath(data.id);
  const args = ['steer', rp];
  if (data.resume) args.push('--resume');
  const raw = await execRelay(args, { stdinText: String(data.body || '').trim() });
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.api('/api/steer-clear', async (data) => {
  const rp = runPath(data.id);
  const target = String(data.target || 'all').trim();
  const raw = await execRelay(['steer', rp, '--clear', target]);
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.api('/api/pause', async (data) => {
  const rp = runPath(data.id);
  const action = data.action === 'STOP' ? 'STOP' : 'PAUSE';
  const raw = await execRelay(['cancel', rp, '--action', action, '--logical-only']);
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.api('/api/user-reply', async (data) => {
  const rp = runPath(data.id);
  const at = parseInt(data.at, 10);
  const kind = String(data.kind || '');
  const args = ['post', rp, '--as', 'user', '--at', String(at)];
  if (data.expected_sha) args.push('--sha', String(data.expected_sha));
  args.push(kind);
  const raw = await execRelay(args, { stdinText: String(data.body || '').trim() });
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.api('/api/verify-approve', async (data) => {
  const rp = runPath(data.id);
  const raw = await execRelay(['verify', 'approve', rp, String(data.verify_id), '--sha', String(data.expected_sha)]);
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.api('/api/verify-waive', async (data) => {
  const rp = runPath(data.id);
  const raw = await execRelay(['verify', 'waive', rp, String(data.verify_id), '--sha', String(data.expected_sha), '--reason', String(data.reason || '')]);
  return { ok: true, result: JSON.parse(raw) };
}, 'POST');

app.run();
