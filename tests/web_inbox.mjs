// Run with node --test tests/web_inbox.mjs. Exercise the deployed script with a minimal DOM.
import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';

function dashboard(fetch) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      dataset: {}, style: {}, value: '', classList: { toggle() {}, add() {}, remove() {} },
      appendChild() {}, remove() {}, replaceChildren() {}, querySelectorAll: () => [],
    });
    return elements.get(id);
  }
  const document = { documentElement: element('root'), getElementById: element,
    createElement: element, querySelectorAll: () => [] };
  const script = readFileSync(new URL('../src/agent_relay/web/app.js', import.meta.url), 'utf8');
  const sandbox = {
    document, window: {sidecar: {fetch}}, crypto: {randomUUID}, URLSearchParams,
    setInterval() {}, setTimeout() {}, clearTimeout() {}, getComputedStyle: () => ({color:'rgb(0,0,0)'}),
    MutationObserver: class { observe() {} },
  };
  vm.runInNewContext(script.replace('  (async () => {\n    if (await bootstrapAuth())',
    '  globalThis.ui = { state, pollNow };\n  (async () => {\n    if (await bootstrapAuth())'), sandbox);
  return { element, ...sandbox.ui };
}

test('pause confirmation is scoped to run, action, attempt and revision, including late polls', async () => {
  const runs = [{id: 'one'}, {id: 'two'}];
  const posts = [];
  let current = { revision: 1, attempt_id: 'first', next: 'worker' };
  let delay;
  const response = data => ({ok: true, status: 200, json: async () => ({ok: true, ...data})});
  async function fetch(path, opts) {
    if (path.startsWith('/api/runs?')) return response({runs});
    if (path.startsWith('/api/run?')) {
      const id = new URLSearchParams(path.split('?')[1]).get('id');
      const result = response({run: { id, ...current }});
      if (delay) await delay;
      return result;
    }
    assert.equal(path, '/api/pause');
    posts.push(JSON.parse(opts.body));
    if (posts.length === 1) throw new Error('Lost receipt');
    return response({});
  }
  const { element } = dashboard(fetch);
  const tick = () => new Promise(resolve => setImmediate(resolve));
  await tick();
  const pause = element('btn-pause').onclick;
  const refresh = element('btn-refresh').onclick;
  await pause();
  let release;
  delay = new Promise(resolve => { release = resolve; });
  const oldPoll = refresh();
  await tick();
  delay = null;
  current = {...current, attempt_id: 'second'};
  await refresh();
  release();
  await oldPoll;
  await pause();
  current.revision++;
  await refresh();
  await pause();
  element('run-select').onchange({target: {value: 'two'}});
  await tick();
  await pause();
  await element('btn-stop').onclick();
  await pause();
  assert.equal(posts.length, 0);
  await pause();
  await pause();
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[1], posts[0]);
  assert.ok(posts[0].request_id);
  assert.equal(posts[0].id, 'two');
  assert.equal(posts[0].expected_revision, 2);
  assert.equal(posts[0].expected_attempt_id, 'second');
});

test('active view clears closed runs and stale panel commands but keeps failed sync', async () => {
  const old = {id: 'old', next: 'closed', workspace: {lifecycle: 'accepted'}};
  const live = {id: 'live', next: 'reviewer'};
  const failed = {id: 'failed', next: 'closed', workspace: {sync_status: 'failed'}};
  let runs = [old, live, failed];
  const panels = [
    ...['launch_failed', 'failed', 'completed', 'landed', 'archived'].map(status => ({status, panel_id: 'end-' + status})),
    {panel_id: 'past', status: 'spec_locked', run_id: 'old', command: 'old command'},
    {panel_id: 'current', status: 'spec_locked', run_path: '/runs/live'},
    {panel_id: 'pending', status: 'spec_locked'},
  ];
  const {element, state, pollNow} = dashboard(async url => ({ok: true, json: async () => {
    if (url.startsWith('/api/runs?')) return {ok: true, runs};
    if (url === '/api/inbox') return {ok: true, review: [], panels,
      human: [old, failed].map(r => ({...r, sync_status: r.workspace.sync_status,
        reasons: ['steering'], unresolved_steering_ids: []}))};
    return {ok: true, run: runs.find(r => r.id === state.selectedId)};
  }}));
  await new Promise(resolve => setImmediate(resolve));
  state.standalone = true;
  const toggle = checked => element('chk-all').onchange({target: {checked}});
  toggle(true);
  element('run-select').onchange({target: {value: 'old'}});
  state.panelId = 'past';
  await pollNow(true);
  assert.equal(state.detail.id, 'old');
  assert.equal(element('panel-command').textContent, 'old command');
  state.confirmAction = {action: 'STOP'};
  toggle(false);
  await pollNow(true);
  assert.equal(state.detail.id, 'live');
  assert.equal(state.confirmAction, null);
  assert.equal(element('panel-command').textContent, '');
  assert.doesNotMatch(element('run-select').innerHTML, /old/);
  assert.match(element('run-select').innerHTML, /failed/);
  assert.doesNotMatch(element('inbox-list').innerHTML, /past|end-|old/);
  assert.match(element('inbox-list').innerHTML, /failed.*current.*pending/s);
  runs = [old];
  await pollNow(true);
  assert.equal(state.selectedId, '');
  assert.equal(state.detail, null);
  assert.match(element('run-select').innerHTML, /No runs/);
  assert.doesNotMatch(element('inbox-list').innerHTML, /data-panel="current"|failed/);
});

test('debate opens from inbox, refreshes safely and hides archived panels', async () => {
  const panel = {panel_id: 'study', status: 'collecting_round', current_round: 2,
    analysts: [{role_id: 'a', model: 'Peer <model>', initial_weight: .5, effective_weight: .6,
      source: 'scores', unranked: true}],
    rounds: [{round: 1, entries: [{role_id: 'a', stance_summary: '<script>unsafe</script>',
      evidence: [{verified: true, checked_by: 'auditor', claim: 'fact'}]}]}]};
  let requests = 0;
  const {state, element, pollNow} = dashboard(async url => ({ok: true, json: async () => {
    if (url.startsWith('/api/runs?')) return {ok: true, runs: []};
    if (url === '/api/inbox') return {ok: true, panels: [panel], human: [], review: []};
    assert.equal(url, '/api/panel?id=study');
    requests++;
    return {ok: true, panel};
  }}));
  await new Promise(resolve => setImmediate(resolve));
  state.standalone = true;
  state.includeAll = false;
  await pollNow(true);
  await element('inbox-list').onclick({target: {closest: () => ({dataset: {panel: 'study'}})}});
  const body = element('debate-body');
  assert.match(body.innerHTML, /50.0% → .*60.0%.*scores/s);
  assert.match(body.innerHTML, /unranked.*&lt;script&gt;.*Checked by auditor/s);
  assert.doesNotMatch(body.innerHTML, /<script>|<model>/);
  panel.rounds.push({round: 3, entries: [{role_id: 'a', responses: ['rebuttal']}]});
  panel.arbitration = {decision: 'consensus', unresolved: ['sample size']};
  panel.spec_summary = 'locked plan';
  await pollNow();
  assert.match(body.innerHTML, /Round 3.*rebuttal.*consensus.*sample size.*locked plan/s);
  panel.status = 'archived';
  await pollNow();
  assert.equal(requests, 2);
  assert.equal(state.panelId, '');
  assert.equal(body.textContent, '');
});

test('panel control retains the draft and displays attributed answers safely', async () => {
  const panel = {panel_id: 'active', status: 'collecting_round', current_round: 3, revision: 'v1',
    analysts: [{role_id: 'a', model: 'A', initial_weight: .5, effective_weight: .5}],
    rounds: [{round: 1, entries: [{role_id: 'a', approach_id: 'first', stance_summary: 'baseline'}]},
      {round: 2, entries: []}, {round: 3, entries: []}]};
  const requests = [];
  const {state, element, pollNow} = dashboard(async (url, opts) => {
    const response = data => ({ok: true, status: 200, json: async () => ({ok: true, ...data})});
    if (url.startsWith('/api/runs?')) return response({runs: []});
    if (url === '/api/inbox') return response({panels: [panel], human: [], review: []});
    if (url === '/api/panel/control') {
      requests.push(JSON.parse(opts.body));
      panel.interventions = [{id: 'q1', action: 'ask', round: 3, text: '<b>why?</b>', target: 'a'}];
      return response({panel_id: 'active'});
    }
    return response({panel});
  });
  await new Promise(resolve => setImmediate(resolve));
  state.standalone = state.panelControl = true;
  await pollNow(true);
  const input = element('panel-question');
  input.value = '<b>why?</b>';
  element('question-target').value = 'a';
  input.oninput();
  await pollNow(true);
  assert.equal(input.value, '<b>why?</b>');
  await element('debate-controls').onclick({target: {closest: () => ({dataset: {control: 'ask'}})}});
  assert.equal(requests[0].revision, 'v1');
  assert.equal(requests[0].target, 'a');
  assert.equal(input.value, '');
  panel.rounds[2].entries = [{role_id: 'a', approach_id: 'new', stance_summary: 'revised',
    user_answers: {q1: 'new evidence'}, responding_to: ['b: point'], responses: ['yes'], dispositions: ['accepted']}];
  await pollNow(true);
  assert.match(element('debate-body').innerHTML, /&lt;b&gt;why.*new evidence.*观点演化追踪.*改为 new.*采纳/s);
});
