import assert from 'node:assert/strict';
import test from 'node:test';
import { PRIORITIES, priorityLabel } from '../../mam/ui/static/js/priority.js';
import { progressText } from '../../mam/ui/static/js/views/jobs.js';

test('libellés de priorité', () => {
  assert.deepEqual(PRIORITIES.map(([v]) => v), ['urgent', 'high', 'medium', '']);
  assert.equal(priorityLabel('urgent'), 'Urgent');
  assert.equal(priorityLabel(null), 'Aucun');
  assert.equal(priorityLabel('inconnue'), 'Aucun');
});

test('proxy sans place FFmpeg : attente affichée au lieu de « 0 % »', () => {
  assert.equal(progressText({ status: 'processing', progress: 0, waiting: true }), 'En attente d’une place FFmpeg');
  assert.equal(progressText({ status: 'processing', progress: 0, waiting: false }), '0 %');
});
