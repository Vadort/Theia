// Éditeur de workflows : choix dépendants et profils du transcodage (views/workflows.js). node --test tests/ui/
// La brique vient de tests/ui/fixtures/transcode-brick.json, gardé identique au catalogue par tests/test_workflow_media.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { paramChoices, paramVisible, setParam } from '../../mam/ui/static/js/views/workflows.js';

const brick = JSON.parse(readFileSync(new URL('./fixtures/transcode-brick.json', import.meta.url)));
const param = (key) => brick.params.find((p) => p.key === key);
const defaults = Object.fromEntries(brick.params.filter((p) => p.default !== undefined).map((p) => [p.key, p.default]));
const keys = (p, params) => paramChoices(param(p), params).map(([k]) => k);

test('codecs proposés selon le conteneur, réglages selon le codec', () => {
  assert.deepEqual(keys('video_codec', { container: 'webm' }), ['vp9', 'av1', 'none']);
  assert.ok(!keys('video_codec', { container: 'mxf' }).includes('h264'));
  assert.ok(keys('audio_codec', { container: 'mxf' })[0] === 'pcm_s24le');
  assert.deepEqual(keys('pix_fmt', { video_codec: 'vp9' }), ['auto', 'yuv420p', 'yuv420p10le']);
  assert.deepEqual(keys('channels', { audio_codec: 'mp3' }), ['keep', '1', '2']);
  assert.ok(paramVisible(param('prores_profile'), { video_codec: 'prores' }));
  assert.ok(!paramVisible(param('prores_profile'), { video_codec: 'h264' }));
});

test('un profil remplit tout ; modifier un réglage repasse en « Personnalisé »', () => {
  let p = setParam(brick, { ...defaults, crf: 30 }, 'profile', 'prores_hq');
  assert.equal(p.container, 'mov');
  assert.equal(p.video_codec, 'prores');
  assert.equal(p.prores_profile, 'hq');
  assert.equal(p.audio_codec, 'pcm_s24le');
  assert.equal(p.crf, defaults.crf);                             // les autres reprennent leur valeur par défaut
  p = setParam(brick, p, 'prores_profile', 'hq');                // même valeur que le profil : il reste
  assert.equal(p.profile, 'prores_hq');
  p = setParam(brick, p, 'prores_profile', 'lt');
  assert.equal(p.profile, 'custom');
});

test('un choix devenu impossible prend le premier choix permis', () => {
  let p = setParam(brick, { ...defaults, video_codec: 'h264', pix_fmt: 'yuv422p10le' }, 'container', 'webm');
  assert.equal(p.video_codec, 'vp9');
  assert.equal(p.pix_fmt, 'auto');                               // 4:2:2 impossible en VP9
  assert.equal(p.audio_codec, 'opus');
  p = setParam(brick, { ...defaults, container: 'mp3', channels: '6' }, 'audio_codec', 'mp3');
  assert.equal(p.channels, 'keep');
});
