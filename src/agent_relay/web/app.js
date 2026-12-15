/**
 * Agent Relay unified frontend — works identically in standalone `relay serve` and Antigravity sidecar.
 */
(() => {
  const POLL_MS = 2000;
  const BENIGN_STDERR_PATTERNS = [
    /codex_models_manager::manager:\s*failed to refresh available models/i,
    /rmcp::transport::worker:.*developers\.openai\.com\/mcp/i,
  ];
  const isBenignStderr = (line) => BENIGN_STDERR_PATTERNS.some((re) => re.test(line));
  const $ = (id) => document.getElementById(id);

  const state = {
    sessionToken: '',
    writable: true,
    boundRunId: '',
    standalone: false,
    runs: [],
    overlaps: [],
    selectedId: '',
    includeAll: false,
    runsEtag: '',
    detailEtag: '',
    detail: null,
    tab: 'stream',
    diffMode: 'inc',
    confirmAction: null,
    draftAnchor: null, // { runId, revision, sha } pinned when user begins typing reply
    timer: null,
  };

  function newReqId() {
    if (crypto?.randomUUID) return crypto.randomUUID();
    return `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function syncTheme() {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #f6f7f9)';
    document.documentElement.appendChild(probe);
    const c = getComputedStyle(probe).color;
    probe.remove();
    const nums = (c.match(/[\d.]+/g) || []).map(Number);
    if (nums.length >= 3) {
      const scale = c.startsWith('color(') ? 1 : 255;
      const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
      document.documentElement.dataset.theme = (0.2126 * r + 0.7152 * g + 0.0722 * b) < 0.5 ? 'dark' : 'light';
    } else if (window.matchMedia?.('(prefers-color-scheme: dark)').matches) {
      document.documentElement.dataset.theme = 'dark';
    }
  }
  syncTheme();
  new MutationObserver(syncTheme).observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function fmtDur(sec) {
    if (sec === null || sec === undefined) return '-';
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m < 60 ? `${m}m${String(s).padStart(2, '0')}s` : `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
  }

  function fmtTok(n) {
    const v = Number(n) || 0;
    if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
    if (v >= 1e3) return `${(v / 1e3).toFixed(1)}K`;
    return String(v);
  }

  let toastTimer = null;
  function showToast(msg, isErr = false) {
    const el = $('toast');
    el.textContent = msg;
    el.className = `toast${isErr ? ' err' : ''}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 4500);
  }

  async function apiFetch(path, opts = {}) {
    if (window.sidecar?.fetch) {
      return window.sidecar.fetch(path, opts);
    }
    const headers = new Headers(opts.headers || {});
    if (state.sessionToken) {
      headers.set('X-Relay-Token', state.sessionToken);
    }
    return fetch(path, { ...opts, headers });
  }

  async function apiPost(path, payload) {
    const res = await apiFetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: newReqId(), ...payload }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 409) {
      const err = new Error(data.error || 'State changed while editing (409 Conflict)');
      err.conflict = true;
      throw err;
    }
    if (!res.ok || data.error) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function bootstrapAuth() {
    if (window.sidecar?.fetch) {
      state.writable = true;
      return true;
    }
    try {
      const metaRes = await fetch('/api/meta');
      const meta = await metaRes.json();
      state.standalone = Boolean(meta.standalone);
      state.writable = Boolean(meta.writable);
      state.boundRunId = meta.bound_run_id || '';
      const params = new URLSearchParams(window.location.search);
      const code = params.get('bootstrap');
      if (code) {
        const ex = await fetch('/api/auth/exchange', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ bootstrap: code }),
        });
        const exData = await ex.json();
        if (!ex.ok || !exData.token) {
          throw new Error(exData.error || 'Bootstrap token exchange failed');
        }
        state.sessionToken = exData.token;
        state.writable = Boolean(exData.writable);
        state.boundRunId = exData.bound_run_id || '';
        window.history.replaceState({}, '', '/');
        return true;
      }
      if (!state.sessionToken) {
        showToast('Open the one-time startup URL printed by `relay serve` to authenticate this browser tab.', true);
        return false;
      }
      return true;
    } catch (err) {
      showToast(err.message, true);
      return false;
    }
  }

  function updateTabTitle() {
    if (!window.sidecar?.ui?.setTabTitle) return;
    const waitUser = state.runs.filter((r) => r.next === 'user' || r.pending_verify_count > 0).length;
    const live = state.runs.filter((r) => r.latest_attempt?.live?.alive).length;
    if (waitUser > 0) window.sidecar.ui.setTabTitle(`Relay · Action(${waitUser})`);
    else if (live > 0) window.sidecar.ui.setTabTitle(`Relay · Live(${live})`);
    else window.sidecar.ui.setTabTitle('Agent Relay');
  }

  function renderRunSelect() {
    const sel = $('run-select');
    if (!state.runs.length) {
      sel.innerHTML = '<option value="">No runs</option>';
      return;
    }
    sel.innerHTML = state.runs.map((r) => {
      const dot = r.latest_attempt?.live?.alive ? '● ' : '';
      const tag = r.next === 'user' ? '[USER] ' : r.next === 'closed' ? '[CLOSED] ' : `[${r.next}] `;
      return `<option value="${esc(r.id)}"${r.id === state.selectedId ? ' selected' : ''}>${esc(`${dot}${tag}${r.id.slice(0, 8)} · ${r.brief || ''}`)}</option>`;
    }).join('');
    sel.disabled = Boolean(state.boundRunId);
  }

  function renderOverlaps() {
    const el = $('overlap-banner');
    if (!state.overlaps.length) {
      el.classList.add('hidden');
      return;
    }
    el.classList.remove('hidden');
    el.innerHTML = `<strong>Cross-worktree file overlap:</strong> ` +
      state.overlaps.map((o) => `<span class="mono">${esc(o.path)}</span> (${esc(o.runs.join(', '))})`).join('; ');
  }

  function renderDetail() {
    const r = state.detail;
    if (!r) {
      $('detail').classList.add('hidden');
      $('empty-state').classList.remove('hidden');
      return;
    }
    $('empty-state').classList.add('hidden');
    $('detail').classList.remove('hidden');

    // Warn if user has a draft anchored to an older gate/run
    const conflictEl = $('draft-conflict-banner');
    const draftTxt = $('user-reply-input').value.trim();
    if (draftTxt && state.draftAnchor && (state.draftAnchor.runId !== r.id || state.draftAnchor.revision !== r.revision)) {
      conflictEl.textContent = `Board moved from #${state.draftAnchor.revision} to #${r.revision}. Review the latest state before submitting your draft.`;
      conflictEl.classList.remove('hidden');
    } else {
      conflictEl.classList.add('hidden');
    }

    const att = r.latest_attempt;
    const liveStatus = att?.live?.status || 'exited';
    const isLive = liveStatus === 'alive';
    const workerLabel = r.worker || 'worker';
    const reviewerLabel = r.reviewer || 'reviewer';
    const badge = $('turn-badge');
    if (r.next === 'worker') {
      badge.className = 'badge badge-worker';
      badge.innerHTML = `${isLive ? '<span class="pulse-dot"></span>' : ''}${esc(workerLabel)} (${isLive ? 'running' : liveStatus === 'unknown' ? 'state unknown' : 'waiting'})`;
    } else if (r.next === 'reviewer') {
      badge.className = 'badge badge-reviewer';
      badge.textContent = `Waiting ${reviewerLabel}`;
    } else if (r.next === 'user') {
      badge.className = 'badge badge-user';
      badge.textContent = 'Action Needed (user)';
    } else {
      badge.className = 'badge badge-closed';
      badge.textContent = `Closed (${r.last_kind || 'closed'})`;
    }

    const metaParts = [`#${r.revision}`, `feedback ${r.used}/${r.limit}`];
    if (r.session_origin) metaParts.push(r.session_origin);
    if (r.partner?.owner_id) metaParts.push(`partner:${r.partner.owner_id}`);
    $('rev-meta').textContent = metaParts.join(' · ');
    $('brief-text').textContent = r.brief || '(no brief)';

    const issueEl = $('issue-box');
    if (r.issue) {
      issueEl.textContent = r.issue;
      issueEl.classList.remove('hidden');
    } else {
      issueEl.classList.add('hidden');
    }

    const u = r.stream?.usage || {};
    const stats = [
      ['Elapsed', fmtDur(att?.elapsed_sec)],
      ['Events/Turns', `${r.stream?.total_events || 0} / ${r.stream?.turns || 0}`],
      ['Tokens', u.input_tokens ? `${fmtTok(u.input_tokens)} / ${fmtTok(u.output_tokens || 0)}` : '-'],
      ['Changed', `${(r.workspace?.changed_files || []).length}`],
      ['Workspace', r.workspace ? `${r.workspace.mode}:${r.workspace.lifecycle}` : 'none'],
      ['Locked SHA', r.locked_sha ? r.locked_sha.slice(0, 8) : '-'],
    ];
    if (r.session_origin) {
      const src = r.forked_from_session || r.fork_from_session;
      stats.push(['Session', src ? `${r.session_origin} ← ${src.slice(0, 8)}` : r.session_origin]);
    }
    if (r.partner?.owner_id) {
      stats.push(['Partner', `${r.partner.owner_id} (${r.partner.kind || 'main'})`]);
    }
    $('stats-grid').innerHTML = stats.map(([k, v]) =>
      `<div class="stat-box"><div class="stat-k">${esc(k)}</div><div class="stat-v mono">${esc(v)}</div></div>`
    ).join('');

    const jumpBtn = $('btn-jump-reviewer');
    if (r.agy_reviewer && window.sidecar?.ui?.toggleConversation) {
      jumpBtn.classList.remove('hidden');
      jumpBtn.onclick = () => window.sidecar.ui.toggleConversation(r.agy_reviewer);
    } else {
      jumpBtn.classList.add('hidden');
    }

    const closed = r.next === 'closed';
    const canWrite = state.writable && !closed;
    $('btn-pause').disabled = !canWrite;
    $('btn-stop').disabled = !canWrite;
    $('btn-pause').textContent = state.confirmAction === 'PAUSE' ? 'Confirm Logical Pause?' : 'Pause Dispatch';
    $('btn-stop').textContent = state.confirmAction === 'STOP' ? 'Confirm Stop Run?' : 'Stop Run';

    // Verification gate card
    const verifs = r.verifications || [];
    const latestV = verifs[verifs.length - 1];
    const vCard = $('verify-card');
    if (latestV) {
      vCard.classList.remove('hidden');
      const vPill = $('verify-status-pill');
      vPill.textContent = latestV.status;
      vPill.className = `badge ${latestV.status === 'pass' || latestV.status === 'waived' ? 'badge-reviewer' : latestV.status === 'pending_approval' ? 'badge-user' : latestV.status === 'running' ? 'badge-worker' : 'badge-danger'}`;
      $('verify-meta').textContent = `${latestV.verify_id} · policy=${latestV.policy} · sha=${String(latestV.checkpoint_sha || '').slice(0, 8)} · cmd: ${latestV.cmd}`;
      const vLog = $('verify-log');
      if (latestV.log_preview?.text) {
        vLog.textContent = latestV.log_preview.text;
        vLog.classList.remove('hidden');
      } else {
        vLog.classList.add('hidden');
      }
      const canApprove = canWrite && ['pending_approval', 'unknown', 'env_error', 'timeout', 'test_failed'].includes(latestV.status) && latestV.checkpoint_sha === r.locked_sha;
      $('verify-actions').classList.toggle('hidden', !canApprove);
    } else {
      vCard.classList.add('hidden');
    }

    // Subagent helpers card
    const helpers = r.helpers || [];
    const hCard = $('helpers-card');
    if (helpers.length) {
      hCard.classList.remove('hidden');
      const runN = helpers.filter((h) => h.status === 'running').length;
      $('helpers-meta').textContent = `${runN} running / ${helpers.length} total (policy=${r.helper_policy?.mode || 'off'})`;
      $('helpers-list').innerHTML = helpers.map((h) => `
        <div class="helper-row">
          <div>
            <strong>${esc(h.name)}</strong>
            <span class="mono muted"> [${esc(h.provider)}${h.model ? ':' + esc(h.model) : ''} · ${esc(h.workspace_mode)}]</span>
            <div class="small muted">${esc(h.brief || '')}</div>
          </div>
          <div class="mono small">
            <span class="badge ${h.status === 'completed' ? 'badge-reviewer' : h.status === 'running' ? 'badge-worker' : 'badge-danger'}">${esc(h.status)}${h.landed ? ' · landed' : ''}</span>
          </div>
        </div>
      `).join('');
    } else {
      hCard.classList.add('hidden');
    }

    // Human decision gate
    const gateCard = $('user-gate-card');
    if (r.next === 'user') {
      gateCard.classList.remove('hidden');
      $('user-gate-hint').textContent = `Paused at #${r.revision} (${r.last_actor}:${r.last_kind})${r.locked_sha ? ` · sha=${r.locked_sha.slice(0, 8)}` : ''}.`;
      $('btn-user-accept').classList.toggle('hidden', r.last_kind !== 'READY_FOR_REVIEW');
      $('btn-user-answer').disabled = !state.writable;
      $('btn-user-accept').disabled = !state.writable;
      $('btn-user-stop').disabled = !state.writable;
    } else {
      gateCard.classList.add('hidden');
    }

    // Soft-steering card
    $('steer-card').classList.toggle('hidden', closed);
    const steering = r.steering || [];
    const unresolved = new Set(r.unresolved_steering_ids || []);
    $('steer-count').textContent = `${r.pending_steering_count || 0} queued / ${r.unresolved_steering_count || 0} unresolved / ${steering.length} total`;
    $('btn-steer-send').disabled = !state.writable;
    $('btn-steer-resume').disabled = !state.writable;
    $('btn-steer-resume').classList.toggle('hidden', r.next !== 'user');
    $('steer-list').innerHTML = steering.slice(-6).map((s) => {
      const clearBtn = (s.status === 'queued' || s.status === 'pending') && state.writable
        ? `<button class="btn btn-ghost small" data-clear="${esc(s.id)}" type="button">Cancel</button>`
        : '';
      const label = s.status === 'queued' ? 'queued' : unresolved.has(s.id) ? 'unresolved' : s.disposition || s.status;
      return `<div class="steer-item ${esc(label)}">
        <div><span class="steer-tag ${esc(label)}">${esc(s.id)} ${esc(label)}</span>${esc(s.body)}</div>
        ${clearBtn}
      </div>`;
    }).join('');
    $('steer-list').querySelectorAll('[data-clear]').forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiPost('/api/steer-clear', { id: r.id, target: btn.dataset.clear });
          showToast(`Cancelled steering ${btn.dataset.clear}`);
          await pollNow(true);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    });

    // Live Stream tab
    const files = r.workspace?.changed_files || [];
    $('changed-files').innerHTML = files.map((f) => `<span class="chip mono">${esc(f)}</span>`).join('');
    const recent = r.stream?.recent || [];
    $('stream-list').innerHTML = recent.length
      ? [...recent].reverse().map((ev) => {
          const cls = ['cmd', 'file', 'msg', 'error'].includes(ev.kind) ? `ev-${ev.kind}` : 'ev-other';
          return `<div class="stream-row"><span class="ev-kind ${cls}">${esc(ev.kind)}</span><span class="ev-text mono">${esc(ev.summary)}</span></div>`;
        }).join('')
      : '<div class="muted small">No JSON event stream yet.</div>';

    const stderr = r.stderr_tail || [];
    const stderrEl = $('stderr-box');
    const realErrs = stderr.filter((l) => !isBenignStderr(l));
    const noiseErrs = stderr.filter((l) => isBenignStderr(l));
    if (realErrs.length || noiseErrs.length) {
      let html = '';
      if (realErrs.length) html += `<div class="stderr-box mono">${esc(realErrs.join('\n'))}</div>`;
      if (noiseErrs.length) {
        html += `<details class="stderr-noise"><summary>Non-fatal CLI stderr noise (${noiseErrs.length} lines)</summary><pre class="mono">${esc(noiseErrs.join('\n'))}</pre></details>`;
      }
      stderrEl.innerHTML = html;
      stderrEl.classList.remove('hidden');
    } else {
      stderrEl.innerHTML = '';
      stderrEl.classList.add('hidden');
    }

    // Board tab
    $('board-list').innerHTML = [...(r.full_events || [])].reverse().map((e) => `
      <div class="board-item">
        <div class="board-head">
          <strong>#${e.seq} · ${esc(e.actor)} · ${esc(e.kind)}${e.checkpoint_sha ? ` · ${esc(e.checkpoint_sha.slice(0, 8))}` : ''}</strong>
          <span class="mono">${esc(e.time)}</span>
        </div>
        <pre class="board-body">${esc(e.body)}</pre>
      </div>
    `).join('');

    renderDiff(r);
  }

  function renderDiff(r) {
    const diff = r.diff;
    const view = $('diff-view');
    const meta = $('diff-meta');
    if (!diff) {
      meta.textContent = 'No checkpoint yet.';
      view.textContent = '';
      return;
    }
    let src = null;
    if (state.diffMode === 'inc') {
      src = diff.incremental_patch || diff.changes_patch;
      meta.textContent = `Checkpoint rev=${diff.rev} · sha=${String(diff.commit || '').slice(0, 8)} · ${diff.incremental_patch ? 'incremental' : 'full'} (${src?.size || 0} B)`;
    } else if (state.diffMode === 'full') {
      src = diff.changes_patch;
      meta.textContent = `Checkpoint rev=${diff.rev} · sha=${String(diff.commit || '').slice(0, 8)} · full (${src?.size || 0} B${src?.truncated ? ', truncated' : ''})`;
    } else {
      src = diff.review_md;
      meta.textContent = `Checkpoint rev=${diff.rev} · REVIEW.md`;
    }
    const text = src?.text || '(empty)';
    if (state.diffMode === 'review') {
      view.textContent = text;
      return;
    }
    view.innerHTML = text.split('\n').map((line) => {
      const safe = esc(line);
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff --git')) return `<span class="dl-hdr">${safe}</span>`;
      if (line.startsWith('@@')) return `<span class="dl-hunk">${safe}</span>`;
      if (line.startsWith('+')) return `<span class="dl-add">${safe}</span>`;
      if (line.startsWith('-')) return `<span class="dl-del">${safe}</span>`;
      return safe;
    }).join('\n');
  }

  async function pollNow(force = false) {
    try {
      const q = new URLSearchParams({ all: state.includeAll ? '1' : '0' });
      if (!force && state.runsEtag) q.set('etag', state.runsEtag);
      const res = await apiFetch(`/api/runs?${q}`);
      if (res.status === 401) {
        $('mode-badge').textContent = '● Auth required';
        return;
      }
      const data = await res.json();
      if (data.ok && !data.unchanged) {
        state.runsEtag = data.etag;
        state.runs = data.runs || [];
        state.overlaps = data.overlaps || [];
        if (!state.selectedId || !state.runs.some((x) => x.id === state.selectedId)) {
          state.selectedId = state.boundRunId || state.runs[0]?.id || '';
          state.detailEtag = '';
        }
        renderRunSelect();
        renderOverlaps();
        updateTabTitle();
      }
      if (state.selectedId) {
        const reqId = state.selectedId;
        const dq = new URLSearchParams({ id: reqId, tail: '40' });
        if (!force && state.detailEtag) dq.set('etag', state.detailEtag);
        const dres = await apiFetch(`/api/run?${dq}`);
        const ddata = await dres.json();
        // Verify selected run did not change while response was in flight
        if (ddata.ok && !ddata.unchanged && reqId === state.selectedId) {
          state.detailEtag = ddata.etag;
          state.detail = ddata.run;
          renderDetail();
        }
      } else {
        state.detail = null;
        renderDetail();
      }
      $('mode-badge').textContent = `● 2s live · ${state.writable ? 'writable' : 'read-only'}`;
    } catch {
      $('mode-badge').textContent = '● disconnected';
    }
  }

  // Event listeners
  $('run-select').onchange = (e) => {
    state.selectedId = e.target.value;
    state.detailEtag = '';
    state.confirmAction = null;
    pollNow(true);
  };
  $('chk-all').onchange = (e) => {
    state.includeAll = e.target.checked;
    state.runsEtag = '';
    pollNow(true);
  };
  $('btn-refresh').onclick = () => pollNow(true);

  $('user-reply-input').oninput = () => {
    if (state.detail && !state.draftAnchor) {
      state.draftAnchor = { runId: state.detail.id, revision: state.detail.revision, sha: state.detail.locked_sha || null };
    }
    if (!$('user-reply-input').value.trim()) state.draftAnchor = null;
  };

  document.querySelectorAll('.tab').forEach((btn) => {
    btn.onclick = () => {
      state.tab = btn.dataset.tab;
      document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('on', b === btn));
      ['stream', 'board', 'diff'].forEach((t) => $('pane-' + t).classList.toggle('hidden', t !== state.tab));
    };
  });

  [['diff-mode-inc', 'inc'], ['diff-mode-full', 'full'], ['diff-mode-review', 'review']].forEach(([id, mode]) => {
    $(id).onclick = () => {
      state.diffMode = mode;
      ['diff-mode-inc', 'diff-mode-full', 'diff-mode-review'].forEach((x) => $(x).classList.toggle('on', x === id));
      if (state.detail) renderDiff(state.detail);
    };
  });

  async function doSteer(resume) {
    const txt = $('steer-input').value.trim();
    if (!txt || !state.detail) return;
    try {
      await apiPost('/api/steer', {
        id: state.detail.id,
        body: txt,
        resume,
        expected_revision: state.detail.revision,
      });
      $('steer-input').value = '';
      showToast(resume ? 'Steering queued and turn handed back to worker' : 'Soft-steering queued for next turn');
      await pollNow(true);
    } catch (err) {
      showToast(err.message, true);
      if (err.conflict) await pollNow(true);
    }
  }
  $('btn-steer-send').onclick = () => doSteer(false);
  $('btn-steer-resume').onclick = () => doSteer(true);

  async function doPause(action) {
    if (!state.selectedId) return;
    if (state.confirmAction !== action) {
      state.confirmAction = action;
      renderDetail();
      return;
    }
    state.confirmAction = null;
    try {
      await apiPost('/api/pause', { id: state.selectedId, action });
      showToast(`${action} recorded (dispatch stopped; use CLI 'relay cancel' for OS process-tree hard-kill)`);
      await pollNow(true);
    } catch (err) {
      showToast(err.message, true);
    }
  }
  $('btn-pause').onclick = () => doPause('PAUSE');
  $('btn-stop').onclick = () => doPause('STOP');

  async function doUserReply(kind) {
    if (!state.detail) return;
    const body = $('user-reply-input').value.trim() || (kind === 'ACCEPT' ? 'Accepted from dashboard' : kind === 'STOP' ? 'Stopped from dashboard' : '');
    if (!body) {
      showToast('Reply body is required', true);
      return;
    }
    const anchor = state.draftAnchor || { runId: state.detail.id, revision: state.detail.revision, sha: state.detail.locked_sha || null };
    try {
      await apiPost('/api/user-reply', {
        id: anchor.runId,
        at: anchor.revision,
        expected_sha: anchor.sha,
        kind,
        body,
      });
      $('user-reply-input').value = '';
      state.draftAnchor = null;
      showToast(`Posted ${kind}`);
      await pollNow(true);
    } catch (err) {
      showToast(err.message, true);
      if (err.conflict) await pollNow(true);
    }
  }
  $('btn-user-answer').onclick = () => doUserReply('ANSWER');
  $('btn-user-accept').onclick = () => doUserReply('ACCEPT');
  $('btn-user-stop').onclick = () => doUserReply('STOP');

  $('btn-verify-approve').onclick = async () => {
    const v = state.detail?.verifications?.slice(-1)[0];
    if (!v) return;
    try {
      await apiPost('/api/verify-approve', {
        id: state.detail.id,
        verify_id: v.verify_id,
        expected_sha: v.checkpoint_sha,
        run_now: true,
      });
      showToast(`Approved ${v.verify_id} — running out-of-lock on ${v.checkpoint_sha.slice(0, 8)}`);
      await pollNow(true);
    } catch (err) {
      showToast(err.message, true);
      if (err.conflict) await pollNow(true);
    }
  };

  $('btn-verify-waive').onclick = async () => {
    const v = state.detail?.verifications?.slice(-1)[0];
    if (!v) return;
    const reason = $('verify-waive-reason').value.trim();
    if (!reason) {
      showToast('Enter a reason before waiving verification', true);
      return;
    }
    try {
      await apiPost('/api/verify-waive', {
        id: state.detail.id,
        verify_id: v.verify_id,
        expected_sha: v.checkpoint_sha,
        reason,
      });
      $('verify-waive-reason').value = '';
      showToast(`Waived ${v.verify_id}`);
      await pollNow(true);
    } catch (err) {
      showToast(err.message, true);
    }
  };

  (async () => {
    if (await bootstrapAuth()) {
      await pollNow(true);
      state.timer = setInterval(() => pollNow(false), POLL_MS);
    }
  })();
})();
