// Actualisation automatique (polling.js) : un élément supprimé n'est plus redemandé, une panne espace les essais.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { test } from 'node:test';

import { isGone, retryDelay, startPolling } from '../../mam/ui/static/js/polling.js';

const http = (status) => Object.assign(new Error(String(status)), { status });
/** Horloge simulée : `step()` déclenche le prochain essai et attend sa fin. */
function clock() {
  const c = { next: null, delays: [], cancelled: 0 };
  c.later = (fn, ms) => { c.next = fn; c.delays.push(ms); return 1; };
  c.cancel = () => { c.next = null; c.cancelled += 1; };
  c.step = async () => { const fn = c.next; c.next = null; await fn(); };
  return c;
}
const start = (c, run, extra = {}) => startPolling(run, { every: 2500, hidden: () => false, later: c.later, cancel: c.cancel, ...extra });

test('élément disparu : 404 et 410 seulement', () => {
  assert.ok(isGone(http(404)) && isGone(http(410)));
  assert.ok(![http(403), http(500), http(0), new Error('réseau'), null].some(isGone));
});

test('workflow supprimé : une seule requête perdue, puis plus rien', async () => {
  const c = clock();
  let calls = 0;
  start(c, async () => { calls += 1; throw http(404); });
  await c.step();
  assert.equal(calls, 1);
  assert.equal(c.next, null);
});

test('un autre élément est suivi si onGone en choisit un', async () => {
  const c = clock();
  let id = 'supprimé';
  const seen = [];
  start(c, async () => { seen.push(id); if (id === 'supprimé') throw http(404); }, { onGone: async () => { id = 'autre'; } });
  await c.step(); await c.step(); await c.step();
  assert.deepEqual(seen, ['supprimé', 'autre', 'autre']);
  assert.deepEqual(c.delays, [2500, 2500, 2500, 2500]);
});

test('serveur en panne : essais espacés jusqu’à 30 s, rythme normal au retour', async () => {
  const c = clock();
  let down = true;
  start(c, async () => { if (down) throw http(503); });
  for (let i = 0; i < 5; i += 1) await c.step();
  assert.deepEqual(c.delays, [2500, 5000, 10000, 20000, 30000, 30000]);
  down = false;
  await c.step();
  assert.equal(c.delays.at(-1), 2500);
  assert.equal(retryDelay(60000, 3), 60000);                     // jamais plus rapide que le rythme demandé
});

test('onGone en échec : nouvel essai plus tard, pas d’arrêt', async () => {
  const c = clock();
  start(c, async () => { throw http(404); }, { onGone: async () => { throw http(503); } });
  await c.step();
  assert.ok(c.next);
  assert.equal(c.delays.at(-1), 5000);
});

test('onglet masqué : aucune requête ; vue quittée : arrêt', async () => {
  const c = clock();
  const ctrl = new AbortController();
  let calls = 0;
  let hidden = true;
  start(c, async () => { calls += 1; }, { hidden: () => hidden, signal: ctrl.signal });
  await c.step();
  assert.equal(calls, 0);
  hidden = false;
  await c.step();
  assert.equal(calls, 1);
  ctrl.abort();
  assert.equal(c.next, null);
});

test('aucune vue ne réessaie sans fin en ignorant l’erreur', () => {
  const root = new URL('../../mam/ui/static/js/', import.meta.url);
  const files = readdirSync(root, { recursive: true }).filter((f) => f.endsWith('.js') && !f.includes('locales'));
  const silent = /catch\s*\{\s*\/\*[^*]*(prochain|nouvel) (essai|tour)[^*]*\*\//;
  const found = files.filter((f) => f !== 'polling.js' && silent.test(readFileSync(new URL(f, root), 'utf8')));
  assert.deepEqual(found, [], 'utiliser startPolling ou isGone (polling.js)');
});
