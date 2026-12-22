// Fiche média : onglets au clavier, résumé des traitements replié ; traduction des textes composés.
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { nextTab, processingSummary } = await import('../../mam/ui/static/js/views/asset.js');
const { translate } = await import('../../mam/ui/static/js/i18n.js');

test('onglets : flèches en boucle, début et fin, autres touches sans effet', () => {
  const ids = ['meta', 'files', 'history'];
  assert.equal(nextTab(ids, 'meta', 'ArrowRight'), 'files');
  assert.equal(nextTab(ids, 'history', 'ArrowRight'), 'meta');
  assert.equal(nextTab(ids, 'meta', 'ArrowLeft'), 'history');
  assert.equal(nextTab(ids, 'files', 'Home'), 'meta');
  assert.equal(nextTab(ids, 'files', 'End'), 'history');
  assert.equal(nextTab(ids, 'files', 'i'), null);
});

test('traitements : un échec l’emporte, sinon en cours, sinon prêt', () => {
  const asset = (status, ...d) => ({ status, media_metadata: { detected_kind: 'video' }, derivatives: d.map(([kind, s]) => ({ kind, status: s })) });
  const all = [['thumbnail', 'ready'], ['proxy', 'ready'], ['waveform', 'ready']];
  assert.equal(processingSummary(asset('indexed', ...all)), 'ready');
  assert.equal(processingSummary(asset('indexed', ['thumbnail', 'ready'], ['proxy', 'processing'])), 'processing');
  assert.equal(processingSummary(asset('indexed', ['thumbnail', 'processing'], ['proxy', 'failed'])), 'failed');
  assert.equal(processingSummary(asset('failed')), 'failed');
});

test('anglais : suite d’un nom, page d’accueil et textes auparavant oubliés', () => {
  assert.equal(translate(' · Proxy vidéo', 'en'), ' · Video proxy');
  for (const fr of ['Aller au contenu', 'Relancer le proxy', '(point d’entrée)', 'Subclips et marqueurs']) assert.notEqual(translate(fr, 'en'), fr);
});
