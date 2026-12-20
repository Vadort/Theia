// Paramètres → Outils : adresse des outils tiers (tools.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { toolHref } from '../../mam/ui/static/js/tools.js';

const loc = { protocol: 'http:', hostname: '10.0.0.7' };

test('outil publié sur un port : même hôte que l’interface', () => {
  const grafana = { url: null, port: 3000, path: '/' };
  assert.equal(toolHref(grafana, loc), 'http://10.0.0.7:3000/');
  assert.equal(toolHref(grafana, loc, '/d/mam-overview'), 'http://10.0.0.7:3000/d/mam-overview');
  assert.equal(toolHref(grafana, { protocol: 'https:', hostname: 'fe80::1' }), 'https://[fe80::1]:3000/');
});

test('adresse publique prioritaire (barre finale retirée)', () => {
  assert.equal(toolHref({ url: 'https://grafana.example.fr/', port: null, path: '/' }, loc, '/alerting/list'),
    'https://grafana.example.fr/alerting/list');
});

test('outil servi par l’API elle-même : chemin relatif', () => {
  assert.equal(toolHref({ url: null, port: null, path: '/docs' }, loc), '/docs');
});

test('interface consultée par adresse IP : outil sur son port de cette adresse (production)', () => {
  const traefik = { url: 'https://traefik.theia.av', port: null, ip_port: 8443, path: '/dashboard/' };
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: '10.0.0.7' }), 'https://10.0.0.7:8443/dashboard/');
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: 'theia.av' }), 'https://traefik.theia.av/dashboard/');
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: '10.0.0.7' }, '/dashboard/#/http/routers'),
    'https://10.0.0.7:8443/dashboard/#/http/routers');
});

test('workflows : résumé des briques, durées, erreurs par brique', async () => {
  const { brickSummary, durationLabel, errorsByPlace } = await import('../../mam/ui/static/js/views/workflows.js');
  const ready = { key: 'asset.ready', params: [{ key: 'media_kind', choices: { any: 'Tous les médias', video: 'Vidéos' } }] };
  const folderLabel = (id) => ({ f1: 'Rushes', f2: 'Prêts' })[id];
  assert.equal(brickSummary(ready, { folder_id: 'f1', include_subfolders: true, media_kind: 'video' }, { folderLabel }), 'Rushes et sous-dossiers · Vidéos');
  assert.equal(brickSummary(ready, { folder_id: 'f1', include_subfolders: false }, { folderLabel }), 'Rushes · Tous les médias');
  assert.equal(brickSummary({ key: 'asset.move' }, { folder_id: 'f2' }, { folderLabel }), 'vers Prêts');
  assert.equal(brickSummary({ key: 'metadata.set' }, { fields: { programme: 'J', zz: 1 } }, { fieldDefs: [{ key: 'programme', label: 'Programme' }] }), 'Programme, zz');
  assert.equal(brickSummary({ key: 'send.to' }, { storage_id: 's', storage_subdir: 'JT', overwrite: true }, { storages: [{ id: 's', name: 'Playout' }] }), 'Playout / JT (remplace)');
  assert.equal(brickSummary({ key: 'wait' }, { seconds: 120 }), '2 min');
  assert.deepEqual([durationLabel(45), durationLabel(60), durationLabel(7200), durationLabel(90)], ['45 s', '1 min', '2 h', '90 s']);
  assert.deepEqual(errorsByPlace([
    { loc: ['body', 'trigger', 'params', 'folder_id'], msg: 'a' },
    { loc: ['body', 'steps', 1, 'params', 'fields'], msg: 'b' },
    { loc: ['body', 'steps', 2, 'brick'], msg: 'c' },
    { loc: ['body', 'name'], msg: 'd' }]), { 'trigger.folder_id': 'a', 'steps.1.fields': 'b', 'steps.2.brick': 'c', name: 'd' });
});
