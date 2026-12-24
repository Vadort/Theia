import assert from 'node:assert/strict';
import test from 'node:test';

import { followPlayback, SAVE_EVERY_MS } from '../../mam/ui/static/js/playback.js';
import { barHeights, resumeHref, runningLabel, statusLine } from '../../mam/ui/static/js/views/dashboard.js';

test('reprise : lien vers l’instant où la lecture s’est arrêtée', () => {
  assert.equal(resumeHref({ id: 'x', position_seconds: 252.7 }), '#/assets/x?t=252');
  assert.equal(resumeHref({ id: 'x', position_seconds: null }), '#/assets/x');
});

test('dépôts : barres relatives à la plus grande journée, jamais invisibles', () => {
  assert.deepEqual(barHeights([{ count: 0 }, { count: 1 }, { count: 100 }, { count: 50 }]), [0, 6, 100, 50]);
  assert.deepEqual(barHeights([{ count: 0 }]), [0]);
});

test('ligne d’état : états vides omis, sauf « en cours »', () => {
  assert.deepEqual(statusLine({ failed: 0, processing: 0, pending: 0, done_today: 0 }).map((s) => s.text), ['en cours']);
  assert.deepEqual(statusLine({ failed: 2, processing: 1, pending: 3, done_today: 1 }).map((s) => `${s.n} ${s.text}`),
    ['2 échecs', '1 en cours', '3 en attente', '1 terminé aujourd’hui']);
});

test('traitements : noms lisibles', () => {
  assert.equal(runningLabel({ kind: 'send', label: 'Playout A' }), 'Envoi vers Playout A');
  assert.equal(runningLabel({ kind: 'proxy' }), 'Proxy vidéo');
  assert.equal(runningLabel({ kind: 'workflow', label: null }), 'Workflow');
});

function follow(startAt = 0) {
  const video = { readyState: 1, paused: true, currentTime: 0 };
  const saved = [];
  const clock = { t: 0 };
  const f = followPlayback({ getVideo: () => video, startAt, save: (p) => saved.push(p), now: () => clock.t, repeat: () => 1, cancel: () => {} });
  return { video, saved, clock, f };
}

test('lecture : position demandée appliquée une fois, rien enregistré sans lecture', () => {
  const { video, saved, f } = follow(42);
  f.tick();
  assert.equal(video.currentTime, 42);
  video.currentTime = 10;
  f.tick();
  assert.equal(video.currentTime, 10);
  f.stop();
  assert.deepEqual(saved, []);
});

test('lecture : enregistrée toutes les 20 s, à la pause et en quittant', () => {
  const { video, saved, clock, f } = follow();
  video.paused = false;
  video.currentTime = 5.9;
  f.tick();
  assert.deepEqual(saved, []);
  clock.t = SAVE_EVERY_MS;
  video.currentTime = 25.2;
  f.tick();
  video.paused = true;
  video.currentTime = 30;
  f.tick();
  f.tick();
  assert.deepEqual(saved, [25, 30]);
  video.paused = false;
  video.currentTime = 33;
  f.tick();
  f.stop();
  assert.deepEqual(saved, [25, 30, 33]);
});

test('workflows d’un média : origine et durée des jobs ; état court du direct', async () => {
  const { runTime, triggerLabel } = await import('../../mam/ui/static/js/asset-workflows.js');
  const { shortLiveText } = await import('../../mam/ui/static/js/livepanel.js');
  assert.equal(triggerLabel('manual'), 'lancé à la main');
  assert.equal(triggerLabel('inconnu'), 'inconnu');
  const t = '2026-12-24T10:00:00Z';
  assert.equal(runTime({ status: 'succeeded', created_at: t, finished_at: '2026-12-24T10:00:42Z' }), '42 s');
  assert.match(runTime({ status: 'running', created_at: t }, Date.parse('2026-12-24T10:05:00Z')), /^depuis 5 min/);
  assert.equal(runTime({ status: 'cancelled', created_at: t }), '');
  assert.equal(shortLiveText({ latency: 0.2 }), 'En direct · retard d’environ 1 s');
  assert.equal(shortLiveText({ latency: null }), 'En direct');
});
