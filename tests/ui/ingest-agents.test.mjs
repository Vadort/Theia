// Paramètres → Postes d'ingest : résumé d'un déchargement. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { offloadText } from '../../mam/ui/static/js/ingest-agents-admin.js';

test('déchargement en une ligne', () => {
  const o = { percent: 40, clips: 3, clips_sent: 1, error: null };
  assert.equal(offloadText({ ...o, state: 'copying' }), 'Copie de la carte : 40 %');
  assert.equal(offloadText({ ...o, state: 'sending' }), 'Envoi vers Theia : 1 / 3 (40 %)');
  assert.equal(offloadText({ ...o, state: 'failed', error: 'carte retirée' }), 'En échec : carte retirée');
  assert.equal(offloadText({ ...o, state: 'failed' }), 'En échec');
});
