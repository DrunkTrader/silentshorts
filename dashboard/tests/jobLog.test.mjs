import test from 'node:test';
import assert from 'node:assert/strict';
import { logLines } from '../src/lib/jobLog.js';
import { deriveStage } from '../src/lib/jobStage.js';

const one = (text) => logLines([text])[0];

test('debug lines are marked, also when they mention an error', () => {
  assert.deepEqual([one('[debug] Encodings: error utf-8').debug, one('[debug] Encodings: error utf-8').error], [true, false]);
  assert.ok(one('TIMING clip=- step=transcribe').debug);
  assert.ok(!one('✅ Video downloaded in 28.30s').debug);
});

test('errors are marked, speech is not', () => {
  assert.ok(one('ERROR: [youtube] Sign in to confirm').error && one('❌ no clips').error && one('Attempt failed').error);
  assert.ok(!one('[3.34s -> 7.50s]  the mission failed').error);
});

test('a redrawn progress line shows its last state', () => {
  assert.equal(one('10%\r50%\r100%').text, '100%');
});

const stage = (logs, download) => deriveStage({ status: 'processing', logs, download });

test('the download shows its own progress and stops saying so when it is over', () => {
  const logs = ['📥 Download attempt: fallback'];
  assert.equal(stage(logs).detail, 'Fetching the source');
  const s = stage(logs, { what: 'video', bytes: 43, total: 100 });
  assert.deepEqual([s.detail, s.pct, s.label], ['Downloading the video 43%', 43, 'Downloading']);
  assert.equal(stage(logs, { what: 'parts', have: 1, of: 4 }).pct, 25);
  assert.equal(stage(logs, { asking: true }).detail, 'Downloading the video');
  const done = stage([...logs, '✅ Video downloaded in 28s', 'Transcribing video...'], { what: 'video', done: true });
  assert.deepEqual([done.detail, done.label], ['Transcribing the speech', undefined]);
});
