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
  assert.equal(brickSummary({ key: 'send.to' }, { storage_id: 's', storage_subdir: 'JT', overwrite: true }, { storages: [{ id: 's', name: 'Playout' }] }), 'Playout / JT (remplace) · original · PAD');
  assert.equal(brickSummary({ key: 'send.to' }, { storage_id: 's', pad: false, source: 'last' }, { storages: [{ id: 's', name: 'Playout' }] }), 'Playout · dernier fichier produit · sans PAD');
  assert.equal(brickSummary({ key: 'asset.copy' }, { target: 'storage', storage_id: 'n', subdir: 'copies' }, { copyStorages: [{ id: 'n', name: 'NAS' }] }), 'NAS / copies');
  assert.equal(brickSummary({ key: 'tags.remove' }, { uncheck_field: 'pad' }, { fieldDefs: [{ key: 'pad', label: 'PAD' }] }), 'décoche PAD');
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
  const { progressLabel } = await import('../../mam/ui/static/js/format.js');
  assert.equal(progressLabel({ steps_left: 3, steps_done: 1, status: 'running' }), '3 étapes avant la fin');
  assert.equal(progressLabel({ steps_left: 1, steps_done: 2, status: 'running' }), '1 étape avant la fin');
  assert.equal(progressLabel({ steps_left: 0, steps_done: 4, status: 'succeeded' }), '4 étapes faites');
  assert.equal(progressLabel({ steps_left: 0, steps_done: 1, status: 'failed' }), 'arrêté après 1 étape');
  assert.equal(progressLabel({ steps_left: 0, steps_done: 2, status: 'running' }), '2 étapes faites');
  const { statusLabel } = await import('../../mam/ui/static/js/format.js');
  assert.deepEqual(['succeeded', 'failed', 'cancelled'].map(statusLabel), ['Réussi', 'En échec', 'Abandonné']);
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
  assert.equal(workflowMenuItem({ api: {}, asset: { ...asset, filename: 'film.DRP' }, host: null, me: { is_admin: true, capabilities: [] } }), null);
  assert.equal(workflowMenuItem({ api: {}, asset, host: null, me: { is_admin: true, capabilities: [] } }).label, 'Envoyer vers un workflow…');
  assert.ok(workflowMenuItem({ api: {}, asset, host: null, me: { is_admin: false, capabilities: ['workflows.run'] } }));
  assert.equal(workflowMenuItem({ api: {}, asset, host: null, me: { is_admin: false, capabilities: ['workflows.view'] } }), null);
  assert.equal(workflowOptionLabel({ name: 'JT', enabled: false, active_jobs: 2 }), 'JT (désactivé) · 2 job(s) en cours');
  assert.equal(workflowOptionLabel({ name: 'JT', enabled: true, active_jobs: 0 }), 'JT');
});

test('lot 2 : conventions de nommage, recherches enregistrées, résumés des nouvelles briques', async () => {
  const { conventionId, previewPattern } = await import('../../mam/ui/static/js/naming-admin.js');
  assert.equal(conventionId('Journal télévisé 20h'), 'journal-televise-20h');
  assert.equal(conventionId('JT', ['jt', 'jt-2']), 'jt-3');
  assert.equal(previewPattern('{asset.fields.programme}_{asset.code}_{x}', { 'asset.code': 'K5L5WP', fields: { programme: 'JT' } }), 'JT_K5L5WP_{x}');
  assert.equal(previewPattern('{asset.fields.zz}', { fields: {} }), '‹zz›');
  const { sameCriteria, searchCriteria } = await import('../../mam/ui/static/js/saved-searches.js');
  assert.deepEqual(searchCriteria({ q: 'rush', page: '2', view: 'grid', sort: 'title', type: '', programme: 'JT' }), { q: 'rush', programme: 'JT' });
  assert.equal(sameCriteria({ q: 'rush', programme: 'JT' }, { programme: 'JT', q: 'rush', page: '3' }), true);
  assert.equal(sameCriteria({ q: 'rush' }, { q: 'rush', type: 'video' }), false);
  const { brickSummary } = await import('../../mam/ui/static/js/views/workflows.js');
  const read = { key: 'metadata.read', params: [{ key: 'condition', choices: { equals: 'est égal à', not_empty: 'est renseigné' } }] };
  const fieldDefs = [{ key: 'programme', label: 'Émission' }];
  assert.equal(brickSummary(read, { field: 'programme', condition: 'equals', value: 'JT' }, { fieldDefs }), 'Émission est égal à « JT »');
  assert.equal(brickSummary({ ...read, key: 'metadata.wait' }, { field: 'programme', timeout_hours: 4 }, { fieldDefs }), 'Émission est renseigné · 4 h max');
  assert.equal(brickSummary({ key: 'search.match' }, { saved_search_id: 's1', tag: 'wf-a' }, { savedSearches: [{ id: 's1', name: 'JT' }] }), '« JT » · mot-clé wf-a');
  assert.equal(brickSummary({ key: 'derivatives.regenerate' }, { waveform: true }), 'proxy, forme d’onde');
  assert.equal(brickSummary({ key: 'asset.delete' }, { mode: 'media' }), 'asset et fichiers');
  assert.equal(brickSummary({ key: 'folder.move' }, { source: 'media', target_id: 'f' }, { folderLabel: () => 'Archives' }), 'dossier du média → Archives');
});

test('workflows : sorties personnalisées, sortie « échec », variables du graphe', async () => {
  const { nodeOutputs, ERROR_PORT, pasteNodes } = await import('../../mam/ui/static/js/workflow-canvas.js');
  const { graphVariables, freeAlias, brickSummary } = await import('../../mam/ui/static/js/views/workflows.js');
  const qc = { key: 'media.qc', kind: 'action', label: 'Contrôle qualité', outputs: [{ key: 'pass', label: 'conforme' }, { key: 'fail', label: 'non conforme' }],
    produces: [{ key: 'loudness', label: 'sonie' }] };
  const node = { id: 'q', brick: 'media.qc', alias: 'qc', routes: [{ key: 'r1', label: 'trop fort' }] };
  assert.deepEqual(nodeOutputs(qc, node).map((o) => o.key), ['pass', 'fail', 'r1', ERROR_PORT]);
  assert.deepEqual(nodeOutputs({ kind: 'action', outputs: [] }, {}).map((o) => o.key), []);              // « Fin »
  assert.deepEqual(nodeOutputs({ kind: 'trigger', outputs: [{ key: 'out' }] }, {}).map((o) => o.key), ['out']);
  const graph = { nodes: [node, { id: 'v', brick: 'var.set', params: { name: 'client' } }], edges: [] };
  assert.deepEqual(graphVariables(graph, { 'media.qc': qc }).map((v) => v.name), ['{var.qc.loudness}', '{var.client}']);
  assert.equal(freeAlias(graph, 'qc'), 'qc2');
  assert.equal(freeAlias(graph, 'Électrique'), 'electrique');
  pasteNodes(graph, { nodes: [{ ...node, id: 'z' }], edges: [] });
  assert.equal(graph.nodes[2].alias, undefined);                                    // nom déjà pris : retiré au collage
  assert.equal(brickSummary({ key: 'var.set' }, { name: 'client', value: '{asset.title}' }), '{var.client} = {asset.title}');
});

test('workflow : export JSON puis import en brouillon désactivé', async () => {
  const { workflowExport, parseWorkflowImport, inputsText } = await import('../../mam/ui/static/js/views/workflows.js');
  const wf = { name: 'Livraison', description: 'PAD', graph: { nodes: [{ id: 't', brick: 'manual', params: {}, x: 1, y: 2 },
    { id: 'a', brick: 'log', params: { message: 'ok' }, alias: 'journal', retry: { attempts: 2, delay: 5, factor: 1 }, x: 3, y: 4 }],
  edges: [{ from: 't', port: 'out', to: 'a' }] } };
  const doc = workflowExport(wf, '2026-12-20T00:00:00Z');
  assert.equal(doc.format, 'theia-workflow');
  const draft = parseWorkflowImport(JSON.stringify(doc));
  assert.equal(draft.name, 'Livraison (importé)');
  assert.equal(draft.enabled, false);
  assert.deepEqual(draft.graph, wf.graph);
  doc.graph.nodes[0].x = 99;
  assert.equal(wf.graph.nodes[0].x, 1);                       // copie, pas une référence
  assert.throws(() => parseWorkflowImport('{'), /JSON invalide/);
  assert.throws(() => parseWorkflowImport('{"format":"autre"}'), /workflow Theia/);
  assert.throws(() => parseWorkflowImport('{"format":"theia-workflow","version":1,"graph":{"nodes":[],"edges":[]}}'), /vide/);
  assert.equal(inputsText([{ name: 'client', value: 'ACME' }]), 'client = ACME');
});
