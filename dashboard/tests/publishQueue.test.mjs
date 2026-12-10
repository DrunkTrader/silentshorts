import test from 'node:test';
import assert from 'node:assert/strict';
import {
  allowedActions, blockedReason, canEdit, draftFor, editPatch, fromLocalInput, parseTags,
  runPlan, scheduleAllPlan, toLocalInput, driveLine,
} from '../src/lib/publishQueue.js';

const item = (over = {}) => ({
  id: 'j:0', title: 'T', description: 'D', tags: ['a'], privacy: null, publish_at: null, state: 'pending', ...over,
});

test('state machine table', () => {
  assert.deepEqual(allowedActions('pending'), ['schedule', 'upload_now', 'skip']);
  assert.deepEqual(allowedActions('scheduled'), ['schedule', 'upload_now', 'skip', 'unschedule']);
  assert.deepEqual(allowedActions('failed'), ['retry', 'upload_now', 'skip']);
  for (const s of ['uploading', 'uploaded', 'skipped', 'bogus']) assert.deepEqual(allowedActions(s), []);
  assert.ok(canEdit('pending') && canEdit('scheduled') && canEdit('failed'));
  assert.ok(!canEdit('uploading') && !canEdit('uploaded') && !canEdit('skipped'));
});

test('blockedReason', () => {
  assert.match(blockedReason(item({ state: 'uploaded' }), 'skip'), /uploaded/);
  assert.match(blockedReason(item(), 'schedule'), /publish time/);
  assert.equal(blockedReason(item({ publish_at: '2030-01-01T00:00:00Z' }), 'schedule'), null);
  assert.match(blockedReason(item(), 'upload_now', { daily_cap: 6, uploads_today: 6 }), /cap of 6/);
  assert.equal(blockedReason(item(), 'upload_now', { daily_cap: 6, uploads_today: 5 }), null);
  assert.equal(blockedReason(item({ state: 'failed' }), 'retry'), null);
});

test('local input round trip', () => {
  const iso = '2030-06-15T09:30:00.000Z';
  const local = toLocalInput(iso);
  assert.match(local, /^\d{4}-\d\d-\d\dT\d\d:\d\d$/);
  assert.equal(fromLocalInput(local), iso);
  assert.equal(fromLocalInput(''), null);
  assert.equal(fromLocalInput('garbage'), null);
  assert.equal(toLocalInput(null), '');
});

test('scheduleAllPlan spaces pending items only, in order', () => {
  const items = [item({ id: 'a' }), item({ id: 'b', state: 'uploaded' }), item({ id: 'c' }), item({ id: 'd', state: 'failed' }), item({ id: 'e' })];
  const start = '2030-01-01T10:00';
  const r = scheduleAllPlan(items, start, '6', Date.UTC(2020, 0, 1));
  assert.deepEqual(r.plan.map((p) => p.id), ['a', 'c', 'e']);
  const t0 = new Date(start).getTime();
  assert.deepEqual(r.plan.map((p) => new Date(p.publish_at).getTime() - t0), [0, 6 * 3600e3, 12 * 3600e3]);
});

test('scheduleAllPlan fractional hours and rejections', () => {
  const items = [item({ id: 'a' }), item({ id: 'b' })];
  const r = scheduleAllPlan(items, '2030-01-01T10:00', '1.5', 0);
  assert.equal(new Date(r.plan[1].publish_at) - new Date(r.plan[0].publish_at), 5400e3);
  assert.match(scheduleAllPlan(items, '2030-01-01T10:00', '0', 0).error, /Interval/);
  assert.match(scheduleAllPlan(items, '2030-01-01T10:00', 'x', 0).error, /Interval/);
  assert.match(scheduleAllPlan(items, '2030-01-01T10:00', '1000', 0).error, /Interval/);
  assert.match(scheduleAllPlan(items, '', '1', 0).error, /start/);
  assert.match(scheduleAllPlan(items, '2020-01-01T10:00', '1', Date.UTC(2025, 0, 1)).error, /past/);
  assert.match(scheduleAllPlan([item({ state: 'skipped' })], '2030-01-01T10:00', '1', 0).error, /No pending/);
});

test('runPlan keeps going past a failure and reports it', async () => {
  const calls = [];
  const patch = async (id, body) => {
    calls.push([id, body]);
    if (id === 'b') throw Object.assign(new Error('409: x'), { detail: 'bad transition' });
  };
  const plan = [{ id: 'a', publish_at: 'T1' }, { id: 'b', publish_at: 'T2' }, { id: 'c', publish_at: 'T3' }];
  const r = await runPlan(plan, patch);
  assert.equal(r.done, 2);
  assert.deepEqual(r.failed, [{ id: 'b', message: 'bad transition' }]);
  assert.deepEqual(calls.map((c) => c[0]), ['a', 'b', 'c']);
  assert.deepEqual(calls[0][1], { publish_at: 'T1', action: 'schedule' });
});

test('editPatch sends only what changed', () => {
  const it = item({ publish_at: '2030-01-01T10:00:00.000Z', privacy: 'public' });
  const d = draftFor(it);
  assert.deepEqual(editPatch(it, d), {});
  assert.deepEqual(editPatch(it, { ...d, title: ' New ' }), { title: 'New' });
  assert.deepEqual(editPatch(it, { ...d, tags: 'a, b ,' }), { tags: ['a', 'b'] });
  assert.deepEqual(editPatch(it, { ...d, privacy: '' }), { privacy: null });
  assert.deepEqual(editPatch(it, { ...d, publish_at: '2031-02-03T04:05' }), { publish_at: fromLocalInput('2031-02-03T04:05') });
  assert.deepEqual(parseTags(' x,, y '), ['x', 'y']);
});

test('driveLine', () => {
  assert.equal(driveLine(null), 'Drive sync is off');
  assert.equal(driveLine({ enabled: false }), 'Drive sync is off');
  assert.match(driveLine({ enabled: true, state: 'processing', current: 'a.mp4', last_sync: null }), /processing · a\.mp4/);
});
