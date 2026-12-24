// Projets liés : reconnaissance du logiciel et type de fichier d'une nouvelle version. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { byFolder, folderFiles, versionMismatch } = await import('../../mam/ui/static/js/linked.js');
const { projectKind } = await import('../../mam/ui/static/js/projectlogo.js');

test('logiciel reconnu par l’extension', () => {
  assert.deepEqual(['a.PRPROJ', 'b.aep', 'c.drp', 'd.mov', 'e.fcpxml', 'f.cube', 'sans', ''].map(projectKind), ['Premiere Pro', 'After Effects', 'DaVinci Resolve', null, null, null, null, null]);
});
test('une nouvelle version garde le type du projet', () => {
  assert.equal(versionMismatch('jt.prproj', 'jt_v2 (1).PRPROJ'), null);
  assert.match(versionMismatch('jt.prproj', 'jt.aep'), /\.prproj/);
});
test('dossier de projet : chemins gardés, caches et fichiers cachés écartés', () => {
  const f = (webkitRelativePath, size = 1) => ({ webkitRelativePath, name: webkitRelativePath.split('/').pop(), size });
  const kept = folderFiles([f('Film/film.prproj'), f('Film/Audio/voix.wav'), f('Film/.DS_Store'), f('Film/vide.txt', 0), f('Film/Media Cache/x.cfa')]);
  assert.deepEqual(kept.map((k) => k.path), ['film.prproj', 'Audio/voix.wav']);
});
test('assets rangés par dossier du projet', () => {
  const groups = byFolder([{ id: 1, path: 'Son/a.wav' }, { id: 2, path: null }, { id: 3, path: 'Son/b.wav' }]);
  assert.deepEqual(groups.map(([d, g]) => [d, g.map((i) => i.id)]), [['', [2]], ['Son', [1, 3]]]);
});
