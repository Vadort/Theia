// Fiche média : historique des actions (history.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { author, describe } from '../../mam/ui/static/js/history.js';

const bob = { id: '1', username: 'bob' };

test('historique : libellés des actions courantes (proxy, Send to, métadonnées, workflow)', () => {
  assert.deepEqual(describe({ action: 'derivative_regenerated', details: { kind: 'proxy' } }), ['Génération relancée : Proxy vidéo']);
  assert.deepEqual(describe({ action: 'job_retried', details: { kind: 'thumbnail' } }), ['Job relancé : Vignette']);
  assert.equal(describe({ action: 'asset_send_requested', details: { storage: 'Playout A' } })[0], 'Send to vers « Playout A »');
  assert.equal(describe({ action: 'asset_metadata_updated', details: { items: 3 } })[0], 'Métadonnées personnalisées modifiées');
  assert.equal(describe({ action: 'workflow_run', details: { workflow: 'Enrichir', manual: true } })[0], 'Workflow « Enrichir » lancé');
  assert.equal(describe({ action: 'workflow_run', details: { workflow: 'Enrichir', manual: false } })[0],
    'Workflow « Enrichir » déclenché automatiquement');
  assert.deepEqual(describe({ action: 'asset_moved', details: {} }), ['Déplacé vers un autre dossier', null]);
  assert.deepEqual(describe({ action: 'action_inconnue', details: {} }), ['action_inconnue']);
});

test('historique : auteur affiché (compte, token, automatique, compte supprimé)', () => {
  assert.equal(author({ action: 'asset_renamed', user: bob }), 'bob');
  assert.equal(author({ action: 'asset_renamed', user: bob, via_token: true }), 'bob (token d’API)');
  assert.equal(author({ action: 'workflow_run', user: null, details: { manual: false } }), 'Automatique');
  assert.equal(author({ action: 'asset_renamed', user: null }), 'Compte supprimé');
});
