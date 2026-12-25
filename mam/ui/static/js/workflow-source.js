// Éditeur de workflows : quel fichier prend une brique placée après un traitement ? Fonctions pures, testées.
// Sans ce contrôle, une brique qui repart de l'original fait perdre le travail des précédentes sans rien dire.

const MAKERS = new Set(['media.transcode', 'media.convert', 'media.upscale', 'media.downscale', 'media.overlay', 'media.loudness', 'media.rewrap',
  'media.audiomap', 'media.timecode']);
const CREATORS = new Set(['asset.create', 'asset.copy', 'asset.link']);   // le job peut continuer sur un autre média : rien à deviner

/** La brique produit-elle une nouvelle version de la vidéo ? */
const makes = (n) => MAKERS.has(n.brick) || (n.brick === 'media.slate' && (n.params?.mode || 'alone') !== 'alone')
  || (n.brick === 'media.subtitles' && ['embed', 'burn'].includes(n.params?.mode || 'embed'));

/** Traitement placé avant `id` dont le résultat serait ignoré si la brique repartait de l'original, ou null. */
export function producerBefore(graph, id) {
  const seen = new Set();
  let level = [id];
  let found = null;
  while (level.length) {
    const next = [];
    for (const to of level) {
      for (const e of graph.edges) {
        if (e.to !== to || e.port === 'on_error' || seen.has(e.from)) continue;
        seen.add(e.from);
        const n = graph.nodes.find((x) => x.id === e.from);
        if (!n) continue;
        if (CREATORS.has(n.brick)) return null;
        if (!found && makes(n)) found = n;
        next.push(e.from);
      }
    }
    level = next;
  }
  return found;
}

const sourceParam = (brick) => brick?.params?.find((p) => p.key === 'source' && p.choices?.last);

/** La brique repart de l'original alors qu'un traitement est placé avant : ce traitement, sinon null. */
export function ignoredWork(graph, bricks, node) {
  const p = sourceParam(bricks[node.brick]);
  if (!p || (node.params?.source ?? p.default) !== 'original') return null;
  return producerBefore(graph, node.id);
}

/** Brique qui vient d'être reliée : elle prend le dernier fichier produit. Vrai si son réglage a changé. */
export function followProduced(graph, bricks, id) {
  const node = graph.nodes.find((n) => n.id === id);
  if (!node || !ignoredWork(graph, bricks, node)) return false;
  node.params = { ...node.params, source: 'last' };
  return true;
}
