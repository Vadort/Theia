// Fiche média : arborescence des fichiers (asset-files.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { fileLabel, fileTree } from '../../mam/ui/static/js/asset-files.js';

test('fichiers du média : arbre, l’original en tête, forme d’onde sous le proxy', () => {
  const top = fileTree([{ id: 'original', parent: null }, { id: 'waveform', parent: 'proxy' }, { id: 'proxy', parent: 'original' },
    { id: 'x', parent: 'inconnu' }]);
  assert.equal(top.id, 'original');
  assert.deepEqual(top.children.map((c) => c.id), ['proxy', 'x']);
  assert.deepEqual(top.children[0].children.map((c) => c.id), ['waveform']);
  assert.equal(fileTree([]), null);
});

test('fichiers du média : libellés', () => {
  assert.equal(fileLabel({ kind: 'work', name: 'film.srt' }), 'Sous-titres');
  assert.equal(fileLabel({ kind: 'companion', name: 'film.xml' }), 'Fichier à côté de l’original');
  assert.equal(fileLabel({ kind: 'attachment', name: 'rapport.pdf' }), 'Pièce jointe');
  assert.equal(fileLabel({ kind: 'proxy', name: 'p.mp4' }), 'Proxy vidéo');
});
