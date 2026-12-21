// Paramètres → Variables : nom proposé (constants-admin.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { constantName } from '../../mam/ui/static/js/constants-admin.js';

test('nom de variable : minuscules sans accent, unique, commence par une lettre', () => {
  assert.equal(constantName('Chemin de livraison'), 'chemin_de_livraison');
  assert.equal(constantName('Client', ['client']), 'client_2');
  assert.equal(constantName('2025 Été'), 'v_2025_ete');
  assert.equal(constantName(''), 'variable');
});
