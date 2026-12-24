// Transcription cliquable : phrase en cours et recherche. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { matchSegments, segmentAt } = await import('../../mam/ui/static/js/transcript.js');
const S = [[0, 2, 'Bonjour à tous'], [2.5, 4, 'La réunion commence'], [4, 9, 'Merci']];

test('phrase en cours : silences et bornes', () => {
  assert.deepEqual([0, 1.9, 2.2, 2.5, 4, 8.9, 9].map((t) => segmentAt(S, t)), [0, 0, -1, 1, 2, 2, -1]);
  assert.equal(segmentAt([], 1), -1);
});
test('recherche : accents et majuscules indifférents, tous les mots', () => {
  assert.deepEqual(matchSegments(S, 'REUNION la'), [1]);
  assert.deepEqual(matchSegments(S, ''), [0, 1, 2]);
  assert.deepEqual(matchSegments(S, 'absent'), []);
});
