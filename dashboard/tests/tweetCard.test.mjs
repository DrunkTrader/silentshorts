import test from 'node:test';
import assert from 'node:assert/strict';
import { countError, fontFamily, getIn, normaliseCount, normaliseHandle, setFontFamily, setIn, validate } from '../src/lib/tweetCard.js';

test('setIn is immutable and prunes empty sections', () => {
  const a = { profile: { name: 'N' } };
  const b = setIn(a, ['stats', 'likes'], '5K');
  assert.deepEqual(b, { profile: { name: 'N' }, stats: { likes: '5K' } });
  assert.deepEqual(a, { profile: { name: 'N' } });
  assert.deepEqual(setIn(b, ['stats', 'likes'], undefined), { profile: { name: 'N' } });
  assert.equal(getIn(b, ['stats', 'likes']), '5K');
  assert.equal(getIn(b, ['nope', 'x']), undefined);
});

test('fonts: shorthand read, family written, blank clears', () => {
  assert.equal(fontFamily({ footer: { font: 'Figtree' } }, ['footer', 'font']), 'Figtree');
  assert.equal(fontFamily({ footer: { font: { family: 'Figtree' } } }, ['footer', 'font']), 'Figtree');
  assert.equal(fontFamily({}, ['footer', 'font']), '');
  const c = setFontFamily({ footer: { text: 'x' } }, ['footer', 'font'], ' Archivo Black ');
  assert.deepEqual(c, { footer: { text: 'x', font: { family: 'Archivo Black' } } });
  assert.deepEqual(setFontFamily(c, ['footer', 'font'], ''), { footer: { text: 'x' } });
});

test('count validation mirrors the API', () => {
  for (const ok of ['random', 'RANDOM', '792', '54.5K', '2.5M', '1,234', '3b']) assert.equal(countError(ok), '', ok);
  for (const bad of ['', 'abc', '1.2.3', '-5', '12345678901234']) assert.notEqual(countError(bad), '', bad);
  assert.equal(normaliseCount('54.5k'), '54.5K');
  assert.equal(normaliseCount(' Random '), 'random');
  assert.equal(normaliseHandle('chan'), '@chan');
  assert.equal(normaliseHandle('@chan'), '@chan');
});

test('validate falls back to effective values and flags bad fields', () => {
  const eff = { profile: { name: 'Your Channel', handle: '@y' }, headline: { text: 'auto' }, date: { text: 'x' }, footer: { text: 'f' },
    stats: { likes: 'random', retweets: 'random', quote_tweets: 'random' } };
  assert.deepEqual(validate({}, eff), {});
  const bad = validate({ profile: { name: '' }, stats: { likes: 'lots' }, footer: { font: { family: 'x'.repeat(61) } } }, eff);
  assert.ok(bad.name && bad.likes && bad.font_footer);
});
