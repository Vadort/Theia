// Éditeur de workflows : choix dépendants et profils du transcodage (views/workflows.js). node --test tests/ui/
// La brique vient de tests/ui/fixtures/transcode-brick.json, gardé identique au catalogue par tests/test_workflow_media.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { brickGroups, filterBricks, filterWorkflows, moveWorkflow, openingWorkflow, paramChoices, paramVisible, setParam, withoutExit } from '../../mam/ui/static/js/views/workflows.js';

const brick = JSON.parse(readFileSync(new URL('./fixtures/transcode-brick.json', import.meta.url)));
const param = (key) => brick.params.find((p) => p.key === key);
const defaults = Object.fromEntries(brick.params.filter((p) => p.default !== undefined).map((p) => [p.key, p.default]));
const keys = (p, params) => paramChoices(param(p), params).map(([k]) => k);

test('message d’étape : la sortie déjà affichée à côté du statut n’est pas répétée', () => {
  assert.equal(withoutExit('niveau = -18 → trop fort', { key: 'r1', label: 'trop fort' }), 'niveau = -18');
  assert.equal(withoutExit('a → b', { key: 'fail', label: 'non conforme' }), 'a → b');
  assert.equal(withoutExit('a → b', null), 'a → b');
});

test('ouverture de la page : workflow de l’adresse, sinon le dernier affiché, sinon le premier', () => {
  const list = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];
  assert.equal(openingWorkflow(list, 'c', 'b'), 'c');
  assert.equal(openingWorkflow(list, undefined, 'b'), 'b');
  assert.equal(openingWorkflow(list, 'supprimé', 'b'), 'b');
  assert.equal(openingWorkflow(list, undefined, 'supprimé'), 'a');
  assert.equal(openingWorkflow(list, undefined, null), 'a');
  assert.equal(openingWorkflow([], undefined, 'b'), null);
});

test('recherche de briques : nom, catégorie ou description, sans accents', () => {
  const bricks = [{ key: 'a', label: 'Réduire', category: 'Vidéo', description: 'Diminue la résolution' },
    { key: 'b', label: 'Transcription', category: 'Son', description: 'Texte des paroles' }];
  const found = (q) => filterBricks(bricks, q).map((b) => b.key);
  assert.deepEqual(found(''), ['a', 'b']);
  assert.deepEqual(found('  REDUIRE '), ['a']);
  assert.deepEqual(found('video resolution'), ['a']);
  assert.deepEqual(found('son texte'), ['b']);
  assert.deepEqual(found('video texte'), []);
});

test('palette : les briques pointues sont réunies en bas, dans « Avancé »', () => {
  const bricks = [{ key: 'a', category: 'Conversion' }, { key: 'b', category: 'Conversion', advanced: true }, { key: 'c', category: 'Logique', advanced: true },
    { key: 'd', category: 'Livraison' }];
  const groups = (list) => brickGroups(list, ['Conversion', 'Logique', 'Livraison']).map(([cat, items]) => [cat, items.map((b) => b.key).join('')]);
  assert.deepEqual(groups(bricks), [['Conversion', 'a'], ['Livraison', 'd'], ['Avancé', 'bc']]);
  assert.deepEqual(groups(bricks.slice(0, 1)), [['Conversion', 'a']]);
  assert.deepEqual(filterBricks(bricks, 'avance').map((b) => b.key), ['b', 'c']);
});

test('codecs proposés selon le conteneur, réglages selon le codec', () => {
  assert.deepEqual(keys('video_codec', { container: 'webm' }), ['vp9', 'av1', 'none']);
  assert.ok(!keys('video_codec', { container: 'mxf' }).includes('h264'));
  assert.ok(keys('audio_codec', { container: 'mxf' })[0] === 'pcm_s24le');
  assert.deepEqual(keys('pix_fmt', { video_codec: 'vp9' }), ['auto', 'yuv420p', 'yuv420p10le']);
  assert.deepEqual(keys('channels', { audio_codec: 'mp3' }), ['keep', '1', '2']);
  assert.ok(paramVisible(param('prores_profile'), { video_codec: 'prores' }));
  assert.ok(!paramVisible(param('prores_profile'), { video_codec: 'h264' }));
});

test('un profil remplit tout ; modifier un réglage repasse en « Personnalisé »', () => {
  let p = setParam(brick, { ...defaults, crf: 30 }, 'profile', 'prores_hq');
  assert.equal(p.container, 'mov');
  assert.equal(p.video_codec, 'prores');
  assert.equal(p.prores_profile, 'hq');
  assert.equal(p.audio_codec, 'pcm_s24le');
  assert.equal(p.crf, defaults.crf);                             // les autres reprennent leur valeur par défaut
  p = setParam(brick, p, 'prores_profile', 'hq');                // même valeur que le profil : il reste
  assert.equal(p.profile, 'prores_hq');
  p = setParam(brick, p, 'prores_profile', 'lt');
  assert.equal(p.profile, 'custom');
});

test('un choix devenu impossible prend le premier choix permis', () => {
  let p = setParam(brick, { ...defaults, video_codec: 'h264', pix_fmt: 'yuv422p10le' }, 'container', 'webm');
  assert.equal(p.video_codec, 'vp9');
  assert.equal(p.pix_fmt, 'auto');                               // 4:2:2 impossible en VP9
  assert.equal(p.audio_codec, 'opus');
  p = setParam(brick, { ...defaults, container: 'mp3', channels: '6' }, 'audio_codec', 'mp3');
  assert.equal(p.channels, 'keep');
});

import { copyNodes, pasteNodes } from '../../mam/ui/static/js/workflow-canvas.js';

test('copier-coller de briques : nouveaux ids, liens internes seulement, déclencheur exclu', () => {
  const graph = {
    nodes: [{ id: 't', brick: 'trigger.tag', params: {}, x: 0, y: 0 },
      { id: 'a', brick: 'log', params: { message: 'x' }, x: 100, y: 50 },
      { id: 'b', brick: 'wait', params: { seconds: 5 }, x: 400, y: 50 },
      { id: 'c', brick: 'end', params: {}, x: 700, y: 50 }],
    edges: [{ from: 't', port: 'out', to: 'a' }, { from: 'a', port: 'out', to: 'b' }, { from: 'b', port: 'out', to: 'c' }],
  };
  const clip = copyNodes(graph, ['t', 'a', 'b'], (id) => id === 't');
  assert.deepEqual(clip.nodes.map((n) => n.id), ['a', 'b']);
  assert.deepEqual(clip.edges, [{ from: 'a', port: 'out', to: 'b' }]);
  clip.nodes[0].params.message = 'modifié';                     // copie indépendante
  assert.equal(graph.nodes[1].params.message, 'x');
  const ids = pasteNodes(graph, clip, null, 40);
  assert.equal(ids.length, 2);
  assert.ok(ids.every((id) => !['t', 'a', 'b', 'c'].includes(id)));
  const pasted = graph.nodes.filter((n) => ids.includes(n.id));
  assert.deepEqual(pasted.map((n) => [n.x, n.y]), [[140, 90], [440, 90]]);
  assert.ok(graph.edges.some((e) => e.from === ids[0] && e.to === ids[1]));
  assert.equal(graph.edges.length, 4);
  const at = pasteNodes(graph, clip, { x: 1000, y: 300 });       // sous la souris : coin haut-gauche à cette position
  assert.deepEqual(graph.nodes.filter((n) => at.includes(n.id)).map((n) => [n.x, n.y]), [[1000, 300], [1300, 300]]);
  assert.deepEqual(pasteNodes(graph, clip, null, 40, () => false), []);   // briques inconnues ignorées
  assert.equal(copyNodes(graph, ['t'], (id) => id === 't'), null);
});

import { shortDuration, workflowAlerts } from '../../mam/ui/static/js/views/activity.js';
import { formatFieldValue, validateFields } from '../../mam/ui/static/js/fields.js';
import { sendTitle } from '../../mam/ui/static/js/workflow-send.js';

test('activité : alertes des workflows et durées courtes', () => {
  const stats = { oldest_ready_seconds: 0, awaiting_approval: 0 };
  assert.deepEqual(workflowAlerts(stats, true), []);
  assert.match(workflowAlerts(stats, false)[0], /arrêté/);
  assert.match(workflowAlerts({ oldest_ready_seconds: 300, awaiting_approval: 2 }, true).join(' '), /5 min.*2 validation/);
  assert.equal(shortDuration(42), '42 s');
  assert.equal(shortDuration(190), '3 min 10 s');
  assert.equal(shortDuration(7500), '2 h 05');
  assert.equal(shortDuration(null), '—');
});

test('champ Oui / non : affichage et saisie (« non » est une valeur)', () => {
  const pad = { key: 'pad', label: 'PAD', type: 'bool', required: true };
  assert.equal(formatFieldValue(pad, true), 'Oui');
  assert.equal(formatFieldValue(pad, false), 'Non');
  assert.deepEqual(validateFields([pad], { pad: 'false' }), { values: { pad: false }, errors: {} });
  assert.deepEqual(validateFields([pad], { pad: 'true' }).values, { pad: true });
  assert.ok(validateFields([pad], { pad: '' }).errors.pad);
  assert.deepEqual(validateFields([pad], { pad: false }).values, { pad: false });   // case décochée : « non »
  assert.deepEqual(validateFields([pad], { pad: true }).values, { pad: true });
});

test('envoi vers un workflow : un ou plusieurs médias', () => {
  assert.equal(sendTitle([{ title: 'Rush' }]), 'Envoyer « Rush » vers un workflow');
  assert.equal(sendTitle([{ title: 'a' }, { title: 'b' }, { title: 'c' }]), 'Envoyer 3 médias vers un workflow');
});

test('liste des workflows : recherche et déplacement', () => {
  const list = [{ id: 'a', name: 'Livraison JT', description: 'vers la régie' }, { id: 'b', name: 'Archivage', description: null }, { id: 'c', name: 'Météo', description: 'Livré à 19 h' }];
  const ids = (l) => l.map((w) => w.id).join('');
  assert.equal(ids(filterWorkflows(list, 'livr')), 'ac');
  assert.equal(ids(filterWorkflows(list, 'METEO')), 'c');
  assert.equal(ids(filterWorkflows(list, 'regie jt')), 'a');
  assert.equal(ids(filterWorkflows(list, '')), 'abc');
  assert.equal(ids(moveWorkflow(list, 'c', 'a')), 'cab');
  assert.equal(ids(moveWorkflow(list, 'a', 'b', true)), 'bac');
  assert.equal(ids(moveWorkflow(list, 'a', 'c', true)), 'bca');
  assert.equal(moveWorkflow(list, 'a', 'a'), list);
  assert.equal(moveWorkflow(list, 'z', 'a'), list);
});

test('Entrée dans la recherche de briques : le nom qui commence par la recherche passe avant', async () => {
  const { firstBrick } = await import('../../mam/ui/static/js/views/workflows.js');
  const found = [{ key: 'transcribe', label: 'Transcription' }, { key: 'script', label: 'Script' }];
  assert.equal(firstBrick(found, 'script').key, 'script');
  assert.equal(firstBrick(found, 'crip').key, 'transcribe');
  assert.equal(firstBrick(found, ' '), null);
  assert.equal(firstBrick([], 'x'), null);
});
