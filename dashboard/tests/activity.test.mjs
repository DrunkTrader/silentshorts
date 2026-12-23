import test from 'node:test';
import assert from 'node:assert/strict';
import { clock, jobRow, otherWork } from '../src/lib/activity.js';

const job = (over = {}) => ({ job_id: '12345678-aaaa', status: 'processing', source: 'a.mp4', origin: 'telegram', started_at: 100, ...over });

test('clock', () => {
  assert.equal(clock(65), '1:05');
  assert.equal(clock(3725), '1:02:05');
  assert.equal(clock(-5), '0:00');
});

test('a running job shows origin, stage, percent and time', () => {
  const row = jobRow(job(), { logs: ['Transcribing… 50%'] }, 165);
  assert.deepEqual([row.origin, row.stage, row.pct, row.elapsed], ['Telegram', 'transcribing', 50, '1:05']);
});

test('a download shows how far it is, until the transcription has its own percent', () => {
  const logs = ['Download attempt 1'];
  assert.equal(jobRow(job(), { logs, download: { what: 'video', bytes: 43, total: 100 } }, 1).detail, 'Downloading the video 43%');
  assert.equal(jobRow(job(), { logs, download: { what: 'parts', have: 1, of: 4 } }, 1).pct, 25);
  assert.equal(jobRow(job(), { logs, download: { asking: true } }, 1).detail, 'Downloading the video');
  const both = { logs: [...logs, 'Transcribing… 10%'], download: { what: 'video', bytes: 43, total: 100 } };
  assert.equal(jobRow(job(), both, 1).detail, 'Transcribing 10%');
  assert.equal(jobRow(job(), both, 1).label, undefined);
  assert.equal(jobRow(job(), { logs, download: { asking: true } }, 1).label, 'Downloading');
});

test('a queued job shows its place and wait, also before its status loads', () => {
  const queued = job({ status: 'queued', position: 2, started_at: null, origin: 'drive' });
  assert.equal(jobRow(queued, null, 1).detail, '#2 in line');
  const row = jobRow(queued, { logs: [], queue: { position: 2, ahead: 1, eta_seconds: 600 } }, 1);
  assert.deepEqual([row.detail, row.elapsed, row.fromDrive], ['#2 in line, about 10 min', '', true]);
});

test('rendering counts clips; a job without a name shows its id', () => {
  const row = jobRow(job({ source: null, origin: undefined }), { logs: ['Found 4 clips', 'Clip 1 ready'] }, 1);
  assert.deepEqual([row.name, row.origin, row.pct], ['Job 12345678', 'Web app', 25]);
});

test('work that is not a job', () => {
  const texts = (a) => otherWork(a).map((w) => w.text);
  assert.deepEqual(texts({}), []);
  assert.deepEqual(texts({ drive: { name: 'v', step: 'fetching' }, edits: ['x'], uploads: ['y'] }),
    ['Copying from Google Drive', 'Re-rendering a clip', 'Uploading to YouTube']);
  assert.deepEqual(texts({ drive: { name: 'v', step: 'saving', error: 'no sign-in' } }), ['Waiting: no sign-in']);
});
