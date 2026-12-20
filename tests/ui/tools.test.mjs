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
    { loc: ['body', 'graph', 'nodes', 0, 'folder_id'], msg: 'a' },
    { loc: ['body', 'graph', 'nodes', 2, 'fields'], msg: 'b' },
    { loc: ['body', 'graph', 'nodes', 3, 'brick'], msg: 'c' },
    { loc: ['body', 'graph', 'edges', 1], msg: 'sortie inconnue' },
    { loc: ['body', 'graph', 'graph'], msg: 'boucle' },
    { loc: ['body', 'name'], msg: 'd' }]),
  { nodes: { 0: { folder_id: 'a' }, 2: { fields: 'b' }, 3: { brick: 'c' } }, general: ['Lien 2 : sortie inconnue', 'boucle'], name: 'd' });
  const { progressLabel } = await import('../../mam/ui/static/js/views/workflows.js');
  assert.equal(progressLabel({ steps_left: 3, steps_done: 1, status: 'running' }), '3 étapes avant la fin');
  assert.equal(progressLabel({ steps_left: 1, steps_done: 2, status: 'running' }), '1 étape avant la fin');
  assert.equal(progressLabel({ steps_left: 0, steps_done: 4, status: 'succeeded' }), 'terminé');
});

test('canevas des workflows : ports, liens courbes, liens refusés (boucle, déclencheur, doublon)', async () => {
  const { canLink, edgePath, NODE_W, newNodeId, portPos, PORT_STEP, PORT_Y } = await import('../../mam/ui/static/js/workflow-canvas.js');
  const n = { x: 100, y: 50 };
  assert.deepEqual(portPos(n, 'in'), { x: 100, y: 50 + PORT_Y });
  assert.deepEqual(portPos(n, 'out', 1), { x: 100 + NODE_W, y: 50 + PORT_Y + PORT_STEP });
  assert.equal(edgePath({ x: 0, y: 0 }, { x: 200, y: 100 }), 'M 0 0 C 100 0, 100 100, 200 100');   // tangentes horizontales
  assert.match(edgePath({ x: 300, y: 0 }, { x: 0, y: 0 }), /^M 300 0 C 480 0, -180 0, 0 0$/);    // vers l'arrière : boucle arrondie
  const g = { nodes: [{ id: 't' }, { id: 'a' }, { id: 'b' }], edges: [{ from: 't', port: 'out', to: 'a' }, { from: 'a', port: 'out', to: 'b' }] };
  const isTrigger = (id) => id === 't';
  assert.equal(canLink(g, 'b', 'out', 'a', isTrigger), false);       // boucle
  assert.equal(canLink(g, 'a', 'out', 't', isTrigger), false);       // vers le déclencheur
  assert.equal(canLink(g, 'a', 'out', 'b', isTrigger), false);       // doublon
  assert.equal(canLink(g, 'a', 'out', 'a', isTrigger), false);       // sur elle-même
  assert.equal(canLink(g, 't', 'out', 'b', isTrigger), true);
  assert.match(newNodeId(g), /^n[a-z0-9]{1,6}$/);
});

test('menu des médias : « Envoyer vers un workflow… » seulement avec le droit de lancer', async () => {
  const { workflowMenuItem, workflowOptionLabel } = await import('../../mam/ui/static/js/workflow-send.js');
  const asset = { id: 'a', title: 'Rush' };
  assert.equal(workflowMenuItem({ api: {}, asset, host: null, me: { is_admin: false, capabilities: [] } }), null);
  assert.equal(workflowMenuItem({ api: {}, asset, host: null, me: null }), null);
  assert.equal(workflowMenuItem({ api: {}, asset, host: null, me: { is_admin: true, capabilities: [] } }).label, 'Envoyer vers un workflow…');
  assert.equal(workflowOptionLabel({ name: 'JT', enabled: false, active_jobs: 2 }), 'JT (désactivé) · 2 job(s) en cours');
  assert.equal(workflowOptionLabel({ name: 'JT', enabled: true, active_jobs: 0 }), 'JT');
});
