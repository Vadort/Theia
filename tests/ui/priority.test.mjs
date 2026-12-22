import assert from 'node:assert/strict';
import test from 'node:test';
import { PRIORITIES, priorityLabel } from '../../mam/ui/static/js/priority.js';

test('libellés de priorité', () => {
  assert.deepEqual(PRIORITIES.map(([v]) => v), ['urgent', 'high', 'medium', '']);
  assert.equal(priorityLabel('urgent'), 'Urgente');
  assert.equal(priorityLabel(null), 'Aucune');
  assert.equal(priorityLabel('inconnue'), 'Aucune');
});
