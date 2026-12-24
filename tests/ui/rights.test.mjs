// Droits par outil (niveaux) et page Activité regroupée. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { groupCapabilities, levelKeys, toolLevels } = await import('../../mam/ui/static/js/capabilities.js');
const { capabilityRows } = await import('../../mam/ui/static/js/perm.js');
const { tabForKey } = await import('../../mam/ui/static/js/tabs.js');
const { allAlerts, systemRows } = await import('../../mam/ui/static/js/views/activity.js');

const cap = (key, category, kind = 'tool') => ({ key, label: key, description: '', category, kind });
const catalog = [cap('ingest.view', 'Ingest'), cap('ingest.manage', 'Ingest'), cap('ingest.record', 'Ingest'), cap('settings.manage', 'Paramètres'),
  cap('assets.send', 'Actions', 'action')];
const ingest = (opts) => toolLevels(capabilityRows(catalog, opts))[0];

test('niveaux : aucun, voir, gérer', () => {
  const row = ingest({ selected: ['ingest.view'] });
  assert.equal(row.current, 1);
  assert.deepEqual(row.extras.map((x) => x.key), ['ingest.record']);
  assert.deepEqual(levelKeys(row, 0), []);
  assert.deepEqual(levelKeys(row, 2), ['ingest.view', 'ingest.manage']);
  assert.equal(toolLevels(capabilityRows(catalog))[1].levels, null);        // un seul droit : simple case
});

test('niveau inchangé : droits d’origine, même « gérer » sans « voir »', () => {
  const row = ingest({ selected: ['ingest.manage'] });
  assert.equal(row.current, 2);
  assert.deepEqual(levelKeys(row, 2), ['ingest.manage']);
});

test('droit d’un groupe : ne peut pas être retiré ici, ni enregistré comme droit direct', () => {
  const row = ingest({ inherited: { 'ingest.view': 'le groupe « Régie »' } });
  assert.deepEqual(row.levels.map((l) => l.disabled), [true, false, false]);
  assert.deepEqual(levelKeys(row, 1), []);
  assert.deepEqual(levelKeys(row, 2), ['ingest.manage']);
  assert.deepEqual(ingest({ inherited: { 'ingest.manage': 'g' } }).levels.map((l) => l.disabled), [true, true, false]);
});

test('droit que la personne qui édite n’a pas : niveau qui le changerait désactivé', () => {
  assert.deepEqual(ingest({ selected: ['ingest.view'], editable: ['ingest.view'] }).levels.map((l) => l.disabled), [false, false, true]);
  assert.deepEqual(ingest({ selected: ['ingest.view', 'ingest.manage'], editable: ['ingest.view'] }).levels.map((l) => l.disabled), [true, true, false]);
});

test('droits effectifs regroupés par outil et par origine', () => {
  const direct = [{ type: 'direct' }];
  assert.deepEqual(groupCapabilities(catalog, [{ key: 'ingest.view', sources: direct }, { key: 'ingest.manage', sources: direct },
    { key: 'ingest.record', sources: [{ type: 'group', name: 'Régie' }] }]),
  [{ category: 'Ingest', parts: [{ from: 'attribué directement', labels: ['ingest.view', 'ingest.manage'] }, { from: 'groupe « Régie »', labels: ['ingest.record'] }] }]);
});

test('onglets au clavier', () => {
  assert.equal(tabForKey(['a', 'b', 'c'], 'c', 'ArrowRight'), 'a');
  assert.equal(tabForKey(['a', 'b', 'c'], 'a', 'ArrowLeft'), 'c');
  assert.equal(tabForKey(['a', 'b', 'c'], 'b', 'Home'), 'a');
  assert.equal(tabForKey(['a', 'b', 'c'], 'b', 'x'), null);
});

test('Activité : services regroupés et alertes réunies', () => {
  const ready = { checks: { postgres: 'ok', redis: 'error' } };
  const system = { workers: [], services: [{ service: 'ingest', online: false }, { service: 'workflow', online: true }] };
  assert.deepEqual([...new Set(systemRows(ready, system, false).map((r) => r.group))], ['Base technique', 'Traitement des médias', 'Entrées et stockages']);
  const alerts = allAlerts({ ready, system, stats: null, searchDegraded: false });
  assert.equal(alerts.length, 2);
  assert.match(alerts[1], /hors ligne/);
  assert.deepEqual(allAlerts({ ready: { checks: { postgres: 'ok' } }, system: { workers: [], services: [] }, stats: null, searchDegraded: false }), []);
});

test('journal : détails lisibles, identifiants abrégés', async () => {
  const { auditDetails } = await import('../../mam/ui/static/js/views/activity.js');
  assert.equal(auditDetails(null), '—');
  assert.equal(auditDetails({ group_id: 'cfc27971-d796-41f3-99a2-850bb8a6f60e', old_role: null, new_role: 'editor' }), 'group id : cfc27971 · new role : editor');
});
