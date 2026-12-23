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
    pendingPause: null,
    pollVersion: 0,
    polling: false,
    panelId: '',
    panelControl: false,
    panelOpened: false,
    inbox: null,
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
      state.panelControl = Boolean(meta.panel_control);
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

  function selectRun(id) {
    state.selectedId = id;
    state.detailEtag = '';
    state.detail = state.confirmAction = state.pendingPause = state.draftAnchor = null;
    for (const key of ['user-reply-input', 'steer-input', 'verify-waive-reason']) $(key).value = '';
    $('dispositions').replaceChildren();
    delete $('dispositions').dataset.signature;
    renderDetail();
  }

  function visibleRun(run) {
    return state.includeAll || run.next !== 'closed' || run.workspace?.sync_status === 'failed';
  }

  function showRuns(runs) {
    state.runs = runs.filter(visibleRun);
    if (!state.runs.some(r => r.id === state.selectedId)) selectRun(state.runs[0]?.id || '');
    renderRunSelect();
    renderOverlaps();
    updateTabTitle();
    if (state.inbox) renderInbox(state.inbox);
  }

  const terminalPanels = new Set(['launch_failed', 'failed', 'completed', 'accepted', 'landed',
    'archived', 'closed', 'cancelled', 'stopped']);

  const interventionNames = {ask: '提问', pause: '暂停', resume: '继续', extend: '追加一轮',
    weights: '重新加权', stop: '结束辩论', decide: '人工裁决', followup: '新面板追问'};
  const drafts = new Map();
  const posting = new Set();

  function evolution(panel, analyst, list) {
    const rows = panel.rounds.flatMap(r => r.entries.filter(x => x.role_id === analyst.role_id)
      .map(x => ({...x, n: r.round})));
    if (!rows.length) return '<p class="muted">等待首轮观点</p>';
    const first = rows[0], last = rows.at(-1);
    const labels = {accepted: '采纳', partial: '部分采纳', rejected: '反驳', open: '保留分歧'};
    const replies = rows.flatMap(row => (row.responses || []).map((answer, i) => {
      const question = row.responding_to?.[i] || '';
      const label = labels[row.dispositions?.[i]];
      const explicit = answer.trim().match(/^(接受|采纳|修正|撤回|部分接受|部分采纳|不同意|反驳|拒绝)/);
      const tag = label || (explicit ? '原文称「' + explicit[1] + '」' : '未标注');
      const peer = panel.analysts.find(a => question.startsWith(a.role_id + ': '));
      const prompt = peer ? question.slice(peer.role_id.length + 2) : question;
      return `<details class="exchange" data-exchange="${esc(analyst.role_id)}-${Number(row.n)}-${i}"><summary><b>${esc(tag)}</b> R${Number(row.n)} · ${esc(peer?.model || '对方质疑')}<p>${esc(prompt)}</p></summary><p>${esc(answer)}</p></details>`;
    }));
    const route = last.n === 1 ? '首轮立场' : !last.approach_id ? '最新观点 · 方案编号未标注'
      : last.approach_id === first.approach_id ? '保留原方案' : '改为 ' + last.approach_id;
    return `<div class="position"><small>R1 · 起点 · ${esc(first.approach_id)}</small><p>${esc(first.stance_summary)}</p></div>` +
      rows.slice(1, -1).map(row => `<details class="middle-round" data-exchange="${esc(analyst.role_id)}-${Number(row.n)}"><summary>R${Number(row.n)} · ${esc(row.approach_id || '中间观点')}</summary><p>${esc(row.stance_summary)}</p></details>`).join('') +
      (last.n === 1 ? '' : `<div class="position latest"><b>R${Number(last.n)} · ${esc(route)}</b><p>${esc(last.stance_summary)}</p></div>`) +
      (replies.length ? `<strong>对方质疑与回应 · ${replies.length}</strong><small>　展开查看理由</small>${replies.join('')}` : '') +
      list('仍有分歧', last.unresolved);
  }

  function interventionLog(panel) {
    const events = panel.interventions || [];
    if (!events.length) return '';
    return '<h3>干预记录</h3>' + events.map(event => {
      const round = panel.rounds.find(r => r.round === event.round);
      const recipients = panel.analysts.filter(a => event.target === '*' || event.target === a.role_id);
      const answers = round ? recipients.map(a => {
        const reply = round.entries.find(r => r.role_id === a.role_id)?.user_answers?.[event.id];
        return `<p><b>${esc(a.model || a.role_id)}</b> · ${esc(reply || (panel.status === 'stopped' ? '未作答' : '等待作答'))}</p>`;
      }).join('') : '';
      const weights = event.weights ? panel.analysts.map(a => (a.model || a.role_id) + ' ' + event.weights[a.role_id] + '%').join(' · ') : '';
      return `<div class="history-item"><small>${esc(event.time)}</small> <b>${esc(interventionNames[event.action])}${round ? ' · R' + Number(event.round) : ''}</b>
        ${esc(event.target === '*' ? '所有模型' : event.target)} ${esc(weights)} ${esc(event.text)}${answers}</div>`;
    }).join('');
  }

  function renderControls(panel) {
    const box = $('debate-controls');
    const id = panel.panel_id;
    const locked = panel.status === 'spec_locked';
    const paused = panel.status === 'paused';
    const n = panel.rounds.length;
    const canDecide = ['ready_to_lock', 'escalate_to_user'].includes(panel.status);
    if (!state.panelControl || !panel.revision || terminalPanels.has(panel.status) || (locked && n >= 5)) {
      box.textContent = !state.panelControl ? '只读视图 · 实时干预请用 relay serve --panel-control --open 启动。' : '本场已结束，保留历史记录。';
      box.dataset.layout = '';
      return;
    }
    const draft = drafts.get(id) || {text: '', target: '*'};
    drafts.set(id, draft);
    const layout = [id, panel.status, n, panel.current_round, panel.analysts.map(a => a.effective_weight)].join('|');
    if (box.dataset.layout !== layout) {
      box.dataset.layout = layout;
      const options = panel.analysts.map(a => `<option value="${esc(a.role_id)}">${esc(a.model || a.role_id)}</option>`).join('');
      const button = (key, title, style = 'ghost') => `<button type="button" class="btn btn-${style}" data-control="${key}">${title}</button>`;
      const fields = panel.analysts.map(a => `<label>${esc(a.model || a.role_id)}
        <input type="number" min="0.01" max="100" step="0.01" data-rid="${esc(a.role_id)}" value="${(100 * a.effective_weight).toFixed(2)}"> %</label>`).join('');
      box.innerHTML = `<div class="control-line"><strong>实时干预</strong><span class="muted">${locked ? '已锁定 · 追问会保留原记录并创建新面板' : paused ? '已暂停' : panel.current_round ? 'R' + Number(panel.current_round) + ' / ' + n : esc(panel.status)}</span>
        <select id="question-target" aria-label="提问或裁决对象"><option value="*">所有模型</option>${options}</select></div>
        <textarea id="panel-question" maxlength="3000" rows="2" aria-label="补充问题或裁决理由" placeholder="输入补充问题、证据、研究方向或裁决理由…"></textarea>
        <div class="control-line">${locked ? button('followup', '在新面板追问', 'primary') :
          button('ask', '下一轮加入', 'primary') +
          (paused ? button('resume', '继续辩论', 'ok') : button('pause', '暂停并提问', 'warn')) +
          (n < 5 ? button('extend', '追加一轮') : '') +
          (canDecide ? button('decide', '人工裁决', 'warn') : '') +
          button('stop', '结束辩论', 'danger')}</div>
        ${locked ? '' : `<details id="adjust-weights"><summary>重新加权</summary><div class="control-line">${fields}${button('weights', '应用权重')}</div></details>`}
        <div class="muted small" id="control-hint"></div>`;
      $('panel-question').value = draft.text;
      $('question-target').value = draft.target;
    }
    const note = $('panel-question'), who = $('question-target');
    const hint = () => {
      const current = panel.current_round || ((panel.paused_from || panel.status) === 'collecting_r1' ? 2 : 0);
      const already = panel.rounds.find(r => r.round === current)?.entries.some(e => who.value === '*' || e.role_id === who.value);
      const deliver = current + (already ? 1 : 0);
      const actionable = deliver && deliver <= n;
      const ask = box.querySelector?.('[data-control=ask]');
      if (ask) ask.disabled = !actionable;
      const destination = locked ? '追问进入 R' + (n + 1) : deliver && deliver <= n ? '投递至 R' + deliver : '暂无可投递轮次' + (n < 5 ? '，可带问题追加一轮' : '');
      $('control-hint').textContent = destination + ' · 由主持端继续派发，网页不会自动调用模型。定向回答在后续轮次共享。';
    };
    const capture = () => {
      draft.text = note.value;
      draft.target = who.value;
      hint();
    };
    note.oninput = who.onchange = capture;
    hint();
    box.onclick = async e => {
      const action = e.target.closest('[data-control]')?.dataset.control;
      if (!action || posting.has(id) || id !== state.panelId) return;
      const payload = {id, revision: panel.revision, action};
      if (['ask', 'pause', 'extend', 'followup', 'decide'].includes(action)) {
        payload.text = note.value.trim();
        payload.target = who.value;
        if (!payload.text && !['pause', 'extend'].includes(action)) return showToast('请先填写内容。', true);
      }
      if (action === 'weights') payload.weights = Object.fromEntries(Array.from(box.querySelectorAll('[data-rid]'), el => [el.dataset.rid, Number(el.value)]));
      if (action === 'decide' && who.value === '*') return showToast('请指定要采纳的模型。', true);
      if (action === 'stop' && !window.confirm('结束本场辩论？记录将保留，不能继续提交。')) return;
      if (action === 'decide' && !window.confirm('采纳 ' + who.value + ' 的最新方案并保存裁决理由？')) return;
      posting.add(id);
      try {
        const result = await apiPost('/api/panel/control', payload);
        if (payload.text && draft.text.trim() === payload.text) draft.text = '';
        if (id === state.panelId) {
          if (payload.text) note.value = draft.text;
          if (action === 'followup') {
            state.inbox = null;
            state.panelId = result.panel_id;
            clearDebate();
            $('debate').scrollIntoView?.({block: 'start'});
          }
          box.dataset.layout = '';
        }
        showToast(action === 'stop' ? '辩论已结束，勾选 Include closed 可查看历史。' : interventionNames[action] + '已记录');
      } catch (err) {
        showToast(err.message, true);
      } finally {
        posting.delete(id);
        await pollNow(true);
      }
    };
  }

  function renderDebate(panel) {
    renderControls(panel);
    const target = $('debate-body');
    const pct = value => (100 * value).toFixed(1) + '%';
    const list = (title, items) => items?.length
      ? `<strong>${title}</strong><ul>${items.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : '';
    function stance(row) {
      if (!row) return '<p class="muted">Awaiting submission</p>';
      const evidence = (row.evidence || []).map(e => {
        const checked = e.verified && e.checked_by && e.checked_by !== e.submitted_by;
        const label = checked ? 'Checked by ' + e.checked_by : e.verified ? 'Self-reported' : 'Unverified';
        return `<li><b>${esc(label)}</b> · ${esc(e.claim)} <small>${esc(e.type)} · ${esc(e.ref)}</small></li>`;
      }).join('');
      const replies = row.responses?.map((answer, i) => {
        const point = row.responding_to?.[i];
        return point ? point + ' → ' + answer : answer;
      });
      return `<p>${esc(row.stance_summary)}</p>` +
        list('Plan', row.recommended_plan) + list('Risks', row.risks) +
        list('Challenges', row.challenges) + list('Responses', replies) +
        list('Open points', row.unresolved) + (evidence ? `<strong>Evidence</strong><ul>${evidence}</ul>` : '');
    }
    const cards = render => '<div class="debate-grid">' + panel.analysts.map(a =>
      `<article><strong>${esc(a.model || a.provider)}</strong> <small>${esc(a.role_id)}</small>${render(a)}</article>`
    ).join('') + '</div>';
    const arb = panel.arbitration || {};
    const html = `<p>${esc(panel.status)} · ${esc(panel.focus || 'profile weights')} ${esc(panel.snapshot_date)}</p>` +
      cards(a => `<p>${pct(a.initial_weight)} → <b>${pct(a.effective_weight)}</b> · ${esc(a.source)}
        ${a.unranked ? '<mark>unranked</mark>' : ''}</p><progress max="1" value="${Number(a.effective_weight)}"></progress>`) +
      (panel.parent_panel ? `<p>延续自 ${esc(panel.parent_panel)}</p>` : '') +
      interventionLog(panel) +
      '<h3>观点演化追踪</h3>' + cards(a => evolution(panel, a, list)) +
      panel.rounds.map(r => `<h3>Round ${Number(r.round)}${r.round === panel.current_round ? ' · Live' : ''}</h3>` +
        cards(a => stance(r.entries.find(e => e.role_id === a.role_id)))).join('') +
      (arb.decision ? `<h3>Decision · ${esc(arb.decision)}</h3><p>${esc(arb.adopted_approach)} ${esc(arb.rationale)}</p>` : '') +
      list('Adopted plan', arb.adopted_plan) + list('Unresolved', arb.unresolved) +
      list('Minority opinions', arb.minority_dissent?.map(d => d.role_id + ' · ' + d.stance_summary)) +
      (panel.spec_summary ? `<h3>Locked spec.md</h3><p>${esc(panel.spec_summary)}</p>` : '');
    if (target.dataset.html !== html) {
      const open = new Set(Array.from(target.querySelectorAll('details[open]'), el => el.dataset.exchange));
      target.innerHTML = html;
      for (const el of target.querySelectorAll('details')) el.open = open.has(el.dataset.exchange);
      target.dataset.html = html;
    }
  }

  function clearDebate(message = '') {
    const target = $('debate-body');
    $('debate-controls').textContent = '';
    $('debate-controls').dataset.layout = '';
    target.dataset.html = '';
    target.textContent = message;
  }

  async function pollDebate(version) {
    const id = state.panelId;
    if (!id) return;
    try {
      const data = await (await apiFetch('/api/panel?' + new URLSearchParams({id}))).json();
      if (version !== state.pollVersion || id !== state.panelId) return;
      if (!data.ok || data.panel?.panel_id !== id) throw new Error();
      renderDebate(data.panel);
    } catch {
      if (version === state.pollVersion && id === state.panelId) clearDebate('Panel unavailable');
    }
  }

  function renderInbox(data) {
    const ids = new Set(state.runs.map(r => r.id));
    const visible = item => state.includeAll || (ids.has(item.id) && (item.next !== 'closed' || item.sync_status === 'failed'));
    const visiblePanel = p => {
      const id = p.run_id || p.run_path?.split('/').filter(Boolean).pop();
      return state.includeAll || (!terminalPanels.has(p.status) && (p.status !== 'spec_locked' || !id || ids.has(id)));
    };
    const choices = (data.all_panels || data.panels).filter(visiblePanel);
    data = {human: data.human.filter(visible), review: data.review.filter(visible), panels: data.panels.filter(visiblePanel)};
    if (state.panelControl && !state.panelOpened && choices.length) {
      state.panelOpened = true;
      state.panelId ||= choices.reduce((a, b) => a.updated_at > b.updated_at ? a : b).panel_id;
    }
    if (!choices.some(p => p.panel_id === state.panelId)) {
      state.panelId = '';
      clearDebate();
    }
    $('debate').classList.toggle('hidden', !choices.length);
    const picker = $('debate-select');
    const options = '<option value="">Select a panel</option>' + choices.map(p =>
      `<option value="${esc(p.panel_id)}">${esc(p.panel_id)} · ${esc(p.status)}</option>`).join('');
    if (picker.dataset.html !== options) {
      picker.innerHTML = options;
      picker.dataset.html = options;
    }
    picker.value = state.panelId;
    picker.onchange = event => {
      state.panelId = event.target.value;
      clearDebate();
      pollNow(true);
    };
    const groups = [['human', 'Human decision'], ['review', 'Review'], ['panels', 'Advance panel']];
    const count = groups.reduce((n, [key]) => n + data[key].length, 0);
    $('inbox').classList.remove('hidden');
    $('inbox-count').textContent = count ? String(count) : 'All clear';
    const html = groups.map(([key, title]) => {
      if (!data[key].length) return '';
      const buttons = data[key].map(item => {
        const id = item.panel_id || item.id;
        const label = item.panel_id
          ? `${id} · ${item.action} · R1 ${item.r1_received}/${item.r1_total}`
          : `${id.slice(0, 8)} · ${item.reasons.join(', ')} ${item.unresolved_steering_ids.join(', ')}`;
        return `<button class="btn btn-ghost small" data-${item.panel_id ? 'panel' : 'run'}="${esc(id)}"
          aria-current="${id === state.selectedId}">${esc(label)}</button>`;
      }).join('');
      return `<div class="inbox-group inbox-${key}"><strong>${title} (${data[key].length})</strong>${buttons}</div>`;
    }).join('');
    const list = $('inbox-list');
    if (list.dataset.html !== html) {
      list.innerHTML = html;
      list.dataset.html = html;
    }
    const hint = () => {
      $('panel-command').textContent = data.panels.find(p => p.panel_id === state.panelId)?.command || '';
    };
    hint();
    list.onclick = event => {
      const button = event.target.closest('button');
      if (!button) return;
      clearDebate();
      state.panelId = button.dataset.panel || '';
      hint();
      if (state.panelId) {
        picker.value = state.panelId;
        $('debate').scrollIntoView?.({block: 'nearest'});
        return pollNow(true);
      }
      if (button.dataset.run) {
        if (button.dataset.run !== state.selectedId) selectRun(button.dataset.run);
        renderRunSelect();
        pollNow(true);
        $('detail').scrollIntoView({ block: 'nearest' });
      }
    };
  }

  function pauseKey(run, action) {
    return JSON.stringify([run.id, run.revision, run.attempt_id ?? null, action]);
  }

  function renderDispositions(r, unresolved) {
    const box = $('dispositions');
    const eligible = (r.steering || []).filter(s => unresolved.has(s.id) &&
      ['injected', 'addressed', 'delivered'].includes(s.status));
    if (!state.writable || r.next !== 'user' || r.last_kind !== 'READY_FOR_REVIEW') eligible.length = 0;
    const signature = JSON.stringify([r.id, r.revision, eligible.map(s => [s.id, s.disposition])]);
    if (box.dataset.signature === signature) return;
    box.dataset.signature = signature;
    box.innerHTML = eligible.map(s => `<label class="disposition" data-id="${esc(s.id)}">
      ${esc(s.id)}
      <select class="run-select" aria-label="Decision for ${esc(s.id)}">
        <option value="">Unresolved</option>
        ${['rejected', 'deferred'].includes(s.disposition) ? '<option value="confirmed">Confirm decision</option>' : ''}
        <option value="waived">Waive</option>
      </select>
      <input class="input-area" placeholder="Reason required on acceptance" aria-label="Reason for ${esc(s.id)}">
    </label>`).join('');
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
    if (r.attempt_id || att?.attempt_id) metaParts.push(`${r.attempt_id ? 'attempt' : 'last attempt'} ${r.attempt_id || att.attempt_id}`);
    if (r.sync_status) metaParts.push(`sync ${r.sync_status}`);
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
    if (state.confirmAction && state.confirmAction.key !== pauseKey(r, state.confirmAction.action)) {
      state.confirmAction = null;
    }
    const canWrite = state.writable && !closed && !state.pendingPause;
    $('btn-pause').disabled = !canWrite;
    $('btn-stop').disabled = !canWrite;
    $('btn-pause').textContent = state.confirmAction?.action === 'PAUSE' ? 'Confirm Logical Pause?' : 'Pause Dispatch';
    $('btn-stop').textContent = state.confirmAction?.action === 'STOP' ? 'Confirm Stop Run?' : 'Stop Run';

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
    $('unresolved').textContent = unresolved.size ? `Unresolved · ${[...unresolved].join(', ')}` : '';
    renderDispositions(r, unresolved);
    const ordered = [...steering].reverse().sort((a, b) => Number(unresolved.has(b.id)) - Number(unresolved.has(a.id)));
    $('steer-list').innerHTML = ordered.slice(0, Math.max(6, unresolved.size)).map((s) => {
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
    if (state.polling && !force) return;
    const version = ++state.pollVersion;
    state.polling = true;
    try {
      const q = new URLSearchParams({ all: state.includeAll ? '1' : '0' });
      if (!force && state.runsEtag) q.set('etag', state.runsEtag);
      const res = await apiFetch(`/api/runs?${q}`);
      if (version !== state.pollVersion) return;
      if (res.status === 401) {
        $('mode-badge').textContent = '● Auth required';
        return;
      }
      const data = await res.json();
      if (version !== state.pollVersion) return;
      if (data.ok && !data.unchanged) {
        state.runsEtag = data.etag;
        state.overlaps = data.overlaps || [];
        showRuns(data.runs || []);
      }
      if (state.selectedId) {
        const reqId = state.selectedId;
        const dq = new URLSearchParams({ id: reqId, tail: '40' });
        if (!force && state.detailEtag) dq.set('etag', state.detailEtag);
        const dres = await apiFetch(`/api/run?${dq}`);
        const ddata = await dres.json();
        if (version !== state.pollVersion) return;
        if (!ddata.ok || (!ddata.unchanged && ddata.run?.id !== reqId)) {
          selectRun(reqId);
          throw new Error('Run unavailable');
        }
        // Verify selected run did not change while response was in flight
        if (ddata.ok && !ddata.unchanged && reqId === state.selectedId) {
          if (visibleRun(ddata.run)) {
            state.detailEtag = ddata.etag;
            state.detail = ddata.run;
            renderDetail();
          } else {
            state.runsEtag = '';
            showRuns(state.runs.filter(r => r.id !== reqId));
          }
        }
      } else {
        state.detail = null;
        renderDetail();
      }
      if (state.standalone) {
        const inbox = await (await apiFetch('/api/inbox')).json();
        if (version !== state.pollVersion) return;
        if (!inbox.ok) throw new Error('Inbox unavailable');
        state.inbox = inbox;
        renderInbox(inbox);
        await pollDebate(version);
        if (version !== state.pollVersion) return;
      }
      $('mode-badge').textContent = `● 2s live · ${state.panelControl ? '辩论可干预' : state.writable ? 'writable' : 'read-only'}`;
    } catch {
      if (version !== state.pollVersion) return;
      state.confirmAction = null;
      renderDetail();
      $('mode-badge').textContent = '● disconnected';
    } finally {
      if (version === state.pollVersion) state.polling = false;
    }
  }

  // Event listeners
  $('run-select').onchange = (e) => {
    selectRun(e.target.value);
    pollNow(true);
  };
  $('chk-all').onchange = (e) => {
    state.includeAll = e.target.checked;
    showRuns(state.runs);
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
    const r = state.detail;
    if (!r || r.id !== state.selectedId || !state.writable || state.pendingPause) return;
    const key = pauseKey(r, action);
    if (state.confirmAction?.key !== key) {
      state.confirmAction = { key, action, request_id: newReqId() };
      renderDetail();
      return;
    }
    const intent = state.confirmAction;
    state.pendingPause = intent;
    state.confirmAction = null;
    renderDetail();
    try {
      await apiPost('/api/pause', { id: r.id, action, expected_revision: r.revision,
        expected_attempt_id: r.attempt_id ?? null, request_id: intent.request_id });
      if (state.pendingPause !== intent || !state.detail || pauseKey(state.detail, action) !== key) return;
      showToast(`${action} recorded. Dispatch stopped. Running processes require relay cancel.`);
    } catch (err) {
      if (state.pendingPause !== intent || !state.detail || pauseKey(state.detail, action) !== key) return;
      if (!err.conflict) state.confirmAction = intent;
      showToast(err.message, true);
    } finally {
      if (state.pendingPause === intent) {
        state.pendingPause = null;
        renderDetail();
        await pollNow(true);
      }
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
      if (anchor.runId !== state.selectedId || anchor.revision !== state.detail.revision) {
        throw new Error('Gate changed. Clear your draft and review the new gate.');
      }
      const decisions = [];
      if (kind === 'ACCEPT') {
        for (const row of $('dispositions').querySelectorAll('.disposition')) {
          const disposition = row.querySelector('select').value;
          if (!disposition) continue;
          const reason = row.querySelector('input').value.trim();
          if (!reason) throw new Error(`Enter a reason for ${row.dataset.id}`);
          decisions.push({ id: row.dataset.id, disposition, reason });
        }
      }
      await apiPost('/api/user-reply', {
        ...(decisions.length ? { steer_dispositions: decisions } : {}),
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
