// Fiche média : onglets au clavier ; traduction des textes composés.
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { nextTab } = await import('../../mam/ui/static/js/views/asset.js');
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

test('anglais : suite d’un nom, page d’accueil et textes auparavant oubliés', () => {
  assert.equal(translate(' · Proxy vidéo', 'en'), ' · Video proxy');
  for (const fr of ['Aller au contenu', 'Relancer le proxy', '(point d’entrée)', 'Subclips et marqueurs']) assert.notEqual(translate(fr, 'en'), fr);
});
