// Paramètres → Intégrité des médias (fixity-admin.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { progressText } from '../../mam/ui/static/js/fixity-admin.js';

test('avancement en clair', () => {
  assert.match(progressText({ total: 0, ok: 0, problems: 0 }), /Aucun fichier/);
  assert.match(progressText({ total: 10, ok: 4, problems: 0 }), /^4 fichiers contrôlés sur 10\. Aucun problème/);
  assert.match(progressText({ total: 10, ok: 9, problems: 1 }), /^Les 10 fichiers ont été contrôlés\.$/);
});
