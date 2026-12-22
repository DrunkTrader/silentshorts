import test from 'node:test';
import assert from 'node:assert/strict';
import { parseTimecode } from '../src/lib/timecode.js';

test('parseTimecode reads m:ss, h:mm:ss and plain seconds', () => {
  assert.equal(parseTimecode('2:10'), 130);
  assert.equal(parseTimecode(' 1:02:03 '), 3723);
  assert.equal(parseTimecode('90'), 90);
  assert.equal(parseTimecode('0'), 0);
});

test('parseTimecode: blank is null, junk is NaN', () => {
  assert.equal(parseTimecode(''), null);
  assert.equal(parseTimecode('  '), null);
  for (const bad of ['abc', '1:75', '-5', '1:2:3:4', '2m10s']) assert.ok(Number.isNaN(parseTimecode(bad)), bad);
});
