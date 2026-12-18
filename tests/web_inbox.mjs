// Run with node --test tests/web_inbox.mjs. Exercise the deployed script with a minimal DOM.
import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';

test('pause confirmation is scoped to run, action, attempt and revision, including late polls', async () => {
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
  const script = readFileSync(new URL('../src/agent_relay/web/app.js', import.meta.url), 'utf8');
  vm.runInNewContext(script, {
    document, window: {sidecar: {fetch}}, crypto: {randomUUID}, URLSearchParams,
    setInterval() {}, setTimeout() {}, clearTimeout() {}, getComputedStyle: () => ({color:'rgb(0,0,0)'}),
    MutationObserver: class { observe() {} },
  });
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
