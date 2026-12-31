// Paramètres : rubriques, recherche, conservation des jobs, destination TAMS. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { targetPayload } from '../../mam/ui/static/js/delivery-admin.js';
import { retentionLosses } from '../../mam/ui/static/js/retention-admin.js';
import { SECTIONS, findSettings, visibleSections } from '../../mam/ui/static/js/views/settings.js';

test('rubriques : identifiants uniques, cartes réservées aux administrateurs masquées', () => {
  assert.equal(new Set(SECTIONS.map((s) => s.id)).size, SECTIONS.length);
  const titles = (admin) => visibleSections(admin).flatMap((s) => s.cards.map((c) => c.title));
  assert.ok(titles(true).includes('Sauvegardes de la base') && !titles(false).includes('Sauvegardes de la base'));
  assert.equal(titles(true).length - titles(false).length, 7);
});

test('recherche : sans accents, par mot associé, tous les mots exigés', () => {
  const all = visibleSections(true);
  assert.deepEqual(findSettings(all, 'metadonnees'), [{ section: 'media', title: 'Champs de métadonnées' }]);
  assert.deepEqual(findSettings(all, 'purge'), [{ section: 'retention', title: 'Suppression des jobs' }]);
  assert.deepEqual(findSettings(all, 'sauvegarde postgres').map((x) => x.title), ['Sauvegardes de la base']);
  assert.deepEqual(findSettings(all, 'zzz'), []);
  assert.deepEqual(findSettings(all, '  '), []);
  assert.deepEqual(findSettings(all, 'backups', (x) => (x === 'Sauvegardes de la base' ? 'Database backups' : x)).map((x) => x.section), ['retention']);
});

test('conservation : conséquences annoncées seulement s’il y en a', () => {
  assert.deepEqual(retentionLosses({ jobs: 0, workflows: 0 }), []);
  assert.match(retentionLosses({ jobs: 1, workflows: 12 }).join(' '), /1 job terminé sera supprimé .*les fichiers restent\. 12 jobs de workflow/);
});

test('destination TAMS : adresse et jeton seulement', () => {
  const out = targetPayload({ id: 't', name: 'T', kind: 'tams', endpoint_url: ' https://tams.example/v8 ', base_path: 'x', host: 'y', newSecret: 'jeton' });
  assert.equal(out.endpoint_url, 'https://tams.example/v8');
  assert.equal(out.secret, 'jeton');
  assert.ok(out.base_path === null && !('host' in out) && !('bucket' in out));
});
