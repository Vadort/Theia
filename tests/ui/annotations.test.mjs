// Fiche média : marqueurs et rapports joints (annotations.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { markerSummary, reportsOf } from '../../mam/ui/static/js/annotations.js';

test('rapports : PDF et HTML seulement, le plus récent d’abord, PDF avant HTML', () => {
  const files = [
    { id: 'a', name: 'old.pdf', mime_type: 'application/pdf', created_at: '2026-12-20T10:00:00Z' },
    { id: 'b', name: 'new.html', mime_type: 'text/html', created_at: '2026-12-21T10:00:00Z' },
    { id: 'c', name: 'new.pdf', mime_type: 'application/pdf', created_at: '2026-12-21T10:00:00Z' },
    { id: 'd', name: 'notes.txt', mime_type: 'text/plain', created_at: '2026-12-22T10:00:00Z' },
  ];
  assert.deepEqual(reportsOf(files).map((f) => f.id), ['c', 'b', 'a']);
  assert.deepEqual(reportsOf([]), []);
});

test('résumé des marqueurs par type', () => {
  assert.equal(markerSummary([{ kind: 'black' }, { kind: 'black' }, { kind: 'pse' }]), '2 noirs, 1 pse');
});
