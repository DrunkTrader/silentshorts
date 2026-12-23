import test from 'node:test';
import assert from 'node:assert/strict';
import {
    clampVolume, clipMusicBody, hasServerLayers, musicFields, previewGain,
    stripBurns, stripMusic, stripMusicFromUrl,
} from '../src/lib/music.js';

const music = 'music_1700000000000_';

test('the music prefix comes off a file and a url, and only with its 13 digits', () => {
    assert.equal(stripMusic(`${music}a_clip_1.mp4`), 'a_clip_1.mp4');
    assert.equal(stripMusicFromUrl(`/videos/j/${music}a_clip_1.mp4`), '/videos/j/a_clip_1.mp4');
    assert.equal(stripMusic('music_12_a_clip_1.mp4'), 'music_12_a_clip_1.mp4');
    assert.equal(stripMusic('my_music_1700000000000_clip_1.mp4'), 'my_music_1700000000000_clip_1.mp4');
});

test('the clean clip is under music, captions and hooks in any order', () => {
    assert.equal(stripBurns(`${music}subtitled_1_hooked_2_a_clip_1.mp4`), 'a_clip_1.mp4');
    assert.equal(stripBurns(`subtitled_1_${music}hook_a_clip_1.mp4`), 'a_clip_1.mp4');
});

test('a clip with only music still needs the server render', () => {
    assert.equal(hasServerLayers(`${music}a_clip_1.mp4`), true);
    assert.equal(hasServerLayers('subtitled_1_a_clip_1.mp4'), true);
    assert.equal(hasServerLayers('a_music_video_clip_1.mp4'), false);
});

test('the preview loudness follows the track gain and never passes full', () => {
    assert.equal(previewGain(0, 10), 0.1);
    assert.ok(Math.abs(previewGain(-20, 50) - 0.05) < 1e-9);
    assert.equal(previewGain(30, 100), 1);
});

test('a volume stays in 1 to 100, and nothing typed is the default', () => {
    assert.deepEqual(['', 'x', 0, 250, '42'].map(clampVolume), [10, 10, 1, 100, 42]);
});

test('a job carries music only when a track is chosen', () => {
    assert.deepEqual(musicFields({ musicId: '', musicVolume: 30 }), { music_id: null, music_volume: null });
    assert.deepEqual(musicFields({ musicId: 'a', musicVolume: '30' }), { music_id: 'a', music_volume: 30 });
});

test('a clip request adds, replaces, changes the volume or removes', () => {
    const base = { job_id: 'j', clip_index: 2 };
    assert.deepEqual(clipMusicBody('j', 2, null, 'a', 15), { ...base, music_id: 'a', volume: 15 });
    assert.deepEqual(clipMusicBody('j', 2, { id: 'b' }, 'a', 15), { ...base, music_id: 'a', volume: 15 });
    assert.deepEqual(clipMusicBody('j', 2, { id: 'a' }, 'a', 15), { ...base, volume: 15 });
    assert.deepEqual(clipMusicBody('j', 2, { id: 'a' }, '', 15), base);
});
