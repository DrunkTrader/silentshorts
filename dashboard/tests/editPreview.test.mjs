import test from 'node:test';
import assert from 'node:assert/strict';
import { captionSeams, captionsFor, focusAt, focusWithin, frameBox, planSpans, previewSize } from '../src/lib/editPreview.js';

const range = { start: 10, end: 40 };
const plan = (segments, extra) => planSpans({ segments, range, hasClean: true, framing: 'auto', ...extra });

test('a cut inside the original range plays the clean clip only', () => {
  assert.deepEqual(plan([{ start: 12, end: 20 }, { start: 30, end: 35 }]), [
    { from: 0, frames: 240, clean: true, start: 12, at: 2 },
    { from: 240, frames: 150, clean: true, start: 30, at: 20 },
  ]);
});

test('only the part outside the range comes from the source, on its own clock', () => {
  assert.deepEqual(plan([{ start: 5, end: 45 }], { sourceOffset: 2 }), [
    { from: 0, frames: 150, clean: false, start: 5, at: 3 },
    { from: 150, frames: 900, clean: true, start: 10, at: 0 },
    { from: 1050, frames: 150, clean: false, start: 40, at: 38 },
  ]);
});

test('an edge within the server tolerance stays on the clean clip', () => {
  assert.deepEqual(plan([{ start: 9.96, end: 40.04 }]).map((s) => s.clean), [true]);
});

test('a framing choice, or no clean file, uses the source throughout', () => {
  for (const extra of [{ framing: 'full' }, { framing: 'track' }, { hasClean: false }]) {
    assert.deepEqual(plan([{ start: 12, end: 20 }], extra).map((s) => s.clean), [false]);
  }
});

test('segments keep their order, and a split without a gap is one span', () => {
  assert.deepEqual(plan([{ start: 30, end: 32 }, { start: 12, end: 14 }]).map((s) => s.at), [20, 2]);
  assert.equal(plan([{ start: 12, end: 14.7 }, { start: 14.7, end: 20 }]).length, 1);
});

test('rounding never adds up: spans touch and end on the clip length', () => {
  const segments = Array.from({ length: 12 }, (_, i) => ({ start: 11 + i * 2, end: 12.017 + i * 2 }));
  const spans = plan(segments);
  spans.slice(1).forEach((s, i) => assert.equal(s.from, spans[i].from + spans[i].frames));
  assert.equal(spans.at(-1).from + spans.at(-1).frames, Math.round(12 * 1.017 * 30));
});

test('captions follow the cut, clip at its edges and use the caption spelling', () => {
  const words = [{ w: 'a', s: 11.5, e: 12.5 }, { w: 'b', c: 'B*', s: 13, e: 13.4 }, { w: 'c', s: 30, e: 30.5 }];
  assert.deepEqual(captionsFor(words, [{ start: 30, end: 32 }, { start: 12, end: 14 }]), [
    { text: 'c', startMs: 0, endMs: 500 },
    { text: 'a', startMs: 2000, endMs: 2500 },
    { text: 'B*', startMs: 3000, endMs: 3400 },
  ]);
});

test('stacked stretches move with the cut', () => {
  const spans = plan([{ start: 15, end: 20 }]);
  assert.deepEqual(captionSeams([{ start: 6, end: 8, layout: 'split' }, { start: 0, end: 9, layout: 'track' }], spans),
    [{ startMs: 1000, endMs: 3000, at: 0.5 }]);
});

test('frameBox: the crop follows the subject and never leaves the picture', () => {
  const source = { width: 1920, height: 1080 };
  const out = previewSize('auto', source);
  const mid = frameBox('track', source, out, 0.5);
  assert.equal(mid.height, 1920);
  assert.ok(Math.abs(mid.left - (1080 - mid.width) / 2) < 1e-6);
  assert.equal(frameBox('track', source, out, 0).left, 0);
  assert.equal(frameBox('track', source, out, 1).left, 1080 - mid.width);
  assert.equal(frameBox('wide', source, out).width, 1080);
  assert.ok(Math.abs(frameBox('general', source, out).height - 1920 * 0.42) < 1e-6);
  // A vertical source is already the output.
  assert.deepEqual(frameBox('track', { width: 1080, height: 1920 }, out, 0.9), { left: 0, top: 0, width: 1080, height: 1920 });
});

test('focusAt holds the last sample, and centres without any', () => {
  const points = [{ t: 1, x: 0.2 }, { t: 2, x: 0.8 }];
  assert.equal(focusAt(points, 0).x, 0.2);
  assert.equal(focusAt(points, 1.9).x, 0.2);
  assert.equal(focusAt(points, 9).x, 0.8);
  assert.equal(focusAt([], 3).x, 0.5);
});

test('a span starts on its own first sample, not on the last one of an earlier span', () => {
  const points = [{ t: 8.5, x: 0.2 }, { t: 11.5, x: 0.2 }, { t: 32.5, x: 0.8 }, { t: 39.5, x: 0.8 }];
  assert.equal(focusAt(focusWithin(points, 32, 40), 32).x, 0.8);
  assert.equal(focusAt(focusWithin(points, 8, 12), 8).x, 0.2);
});
