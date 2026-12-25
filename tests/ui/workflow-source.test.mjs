import test from 'node:test';
import assert from 'node:assert/strict';
import { followProduced, ignoredWork, producerBefore } from '../../mam/ui/static/js/workflow-source.js';

const src = { key: 'source', default: 'original', choices: { original: 'L’original', last: 'Le dernier' } };
const bricks = { manual: { kind: 'trigger' }, 'media.transcode': { params: [src] }, 'media.overlay': { params: [src] }, 'media.pse': { params: [src] }, 'media.slate': { params: [src] },
  'send.to': { params: [{ ...src, default: 'last' }] }, 'asset.create': { params: [{ ...src, default: 'last' }] }, 'asset.move': { params: [] } };
const graph = (...list) => ({ nodes: list.map(([brick, params = {}], i) => ({ id: `n${i}`, brick, params })),
  edges: list.slice(1).map((_, i) => ({ from: `n${i}`, port: 'out', to: `n${i + 1}` })) });

test('brique reliée après un traitement : elle prend le dernier fichier produit, même avec une analyse entre les deux', () => {
  const g = graph(['manual'], ['media.transcode'], ['media.pse', { source: 'last' }], ['media.overlay'], ['send.to', { source: 'original' }]);
  assert.equal(followProduced(g, bricks, 'n1'), false);                 // rien avant : l'original
  assert.equal(ignoredWork(g, bricks, g.nodes[3]).brick, 'media.transcode');
  assert.equal(followProduced(g, bricks, 'n3'), true);
  assert.equal(g.nodes[3].params.source, 'last');
  assert.equal(ignoredWork(g, bricks, g.nodes[3]), null);
  assert.equal(ignoredWork(g, bricks, g.nodes[4]).brick, 'media.overlay');
});

test('aucun avertissement sans traitement avant, après un nouvel asset, ou par la sortie « échec »', () => {
  assert.equal(producerBefore(graph(['manual'], ['media.pse'], ['send.to']), 'n2'), null);
  assert.equal(producerBefore(graph(['manual'], ['media.transcode'], ['asset.create'], ['media.overlay']), 'n3'), null);
  assert.equal(producerBefore(graph(['manual'], ['media.slate'], ['media.overlay']), 'n2'), null);                     // carton seul
  assert.equal(producerBefore(graph(['manual'], ['media.slate', { mode: 'prepend' }], ['media.overlay']), 'n2').brick, 'media.slate');
  const g = graph(['manual'], ['media.transcode'], ['send.to', { source: 'original' }]);
  g.edges[1].port = 'on_error';
  assert.equal(ignoredWork(g, bricks, g.nodes[2]), null);
  const proxy = graph(['manual'], ['media.transcode'], ['media.overlay', { source: 'proxy' }]);
  assert.equal(followProduced(proxy, bricks, 'n2'), false);             // choix explicite gardé
});
