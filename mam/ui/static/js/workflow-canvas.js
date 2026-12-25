// Canevas des workflows : briques posées librement, reliées par des liens courbes (courbes de Bézier, comme Node-RED),
// déplacement à la souris, zoom à la molette, déplacement de la vue en tirant le fond. En direct : nombre de jobs
// sur chaque brique (en attente, en action, en pause, en échec) et jobs qui glissent le long des liens quand ils
// passent d'une brique à l'autre. Sélection multiple : Maj ou Ctrl + clic, Maj + glisser sur le fond (rectangle),
// Ctrl+A. Clavier : Tab pour aller de brique en brique, flèches pour déplacer la sélection, Suppr pour la retirer,
// Ctrl+C / Ctrl+X / Ctrl+V pour copier, couper et coller des briques (avec leurs liens internes, aussi d'un workflow à
// l'autre dans le même onglet) ; les liens se créent aussi depuis le panneau de la brique (sans souris).
import { h, replace } from './dom.js';
import { icon } from './icons.js';

export const NODE_W = 236;
export const PORT_Y = 26;          // centre des ports sous le haut de la brique (milieu de l'en-tête)
export const PORT_STEP = 24;       // écart entre deux sorties d'une même brique
const SVG = 'http://www.w3.org/2000/svg';
const ZOOM_MIN = 0.3;
const ZOOM_MAX = 1.6;
const SNAP = 10;
const FIT_MIN = 0.6;

export const LIVE_LABELS = { ready: 'en attente', running: 'en action', on_hold: 'en pause', failed: 'en échec' };

/** Position d'un port : entrée à gauche, sorties à droite (une ligne par sortie). */
export function portPos(node, kind, index = 0) {
  return kind === 'in' ? { x: node.x, y: node.y + PORT_Y } : { x: node.x + NODE_W, y: node.y + PORT_Y + index * PORT_STEP };
}

/** Lien courbe d'une sortie vers une entrée : tangentes horizontales, arrondi plus marqué vers l'arrière. */
export function edgePath(a, b) {
  const dx = b.x >= a.x ? Math.max(40, (b.x - a.x) * 0.5) : Math.max(90, (a.x - b.x) * 0.6);
  return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
}

export function newNodeId(graph) {
  const used = new Set(graph.nodes.map((n) => n.id));
  let id;
  do { id = `n${Math.random().toString(36).slice(2, 8)}`; } while (used.has(id));
  return id;
}

export const ERROR_PORT = 'on_error';

/** Sorties d'une brique du graphe : celles de la brique, les sorties personnalisées, puis « échec » (briques d'action). */
export function nodeOutputs(brick, node) {
  if (!brick) return [{ key: 'out', label: '' }];
  const outs = [...(brick.outputs || [])];
  if (brick.kind === 'action' && outs.length) {
    for (const r of node?.routes || []) if (r.key) outs.push({ key: r.key, label: r.label || r.key, custom: true });
    outs.push({ key: ERROR_PORT, label: 'échec', error: true });
  }
  return outs;
}

/** Peut-on relier `from` (sortie `port`) à `to` sans doublon, sans boucle et pas vers le déclencheur ? */
export function canLink(graph, from, port, to, isTrigger) {
  if (from === to || isTrigger(to)) return false;
  if (graph.edges.some((e) => e.from === from && e.port === port && e.to === to)) return false;
  const seen = new Set();
  const reaches = (n) => n === from || (!seen.has(n) && (seen.add(n), graph.edges.some((e) => e.from === n && reaches(e.to))));
  return !reaches(to);
}

// --- Presse-papiers des briques ---------------------------------------------------------------------------------
const CLIP_KEY = 'theia.workflows.clipboard';
const PASTE_STEP = 40;

/** Copie des briques `ids` (sans le déclencheur) et des liens entre elles : objet autonome, réglages copiés. */
export function copyNodes(graph, ids, isTrigger = () => false) {
  const keep = new Set(ids.filter((id) => !isTrigger(id)));
  const nodes = graph.nodes.filter((n) => keep.has(n.id)).map((n) => JSON.parse(JSON.stringify(n)));
  if (!nodes.length) return null;
  return { nodes, edges: graph.edges.filter((e) => keep.has(e.from) && keep.has(e.to)).map((e) => ({ ...e })) };
}

/**
 * Colle une copie dans `graph` : nouveaux identifiants, briques inconnues ignorées, liens internes recréés.
 * `at` : position du coin haut-gauche de l'ensemble (sinon décalé de la copie d'origine). Renvoie les nouveaux ids.
 */
export function pasteNodes(graph, clip, at = null, offset = PASTE_STEP, known = () => true) {
  const nodes = (clip?.nodes || []).filter((n) => n && known(n.brick));
  if (!nodes.length) return [];
  const minX = Math.min(...nodes.map((n) => n.x));
  const minY = Math.min(...nodes.map((n) => n.y));
  const dx = at ? at.x - minX : offset;
  const dy = at ? at.y - minY : offset;
  const ids = new Map();
  for (const n of nodes) {
    const id = newNodeId(graph);
    ids.set(n.id, id);
    const copy = { ...JSON.parse(JSON.stringify(n)), id, x: Math.round((n.x + dx) / SNAP) * SNAP, y: Math.round((n.y + dy) / SNAP) * SNAP };
    if (copy.alias && graph.nodes.some((x) => x.alias === copy.alias)) delete copy.alias;   // nom déjà pris : à renommer
    graph.nodes.push(copy);
  }
  for (const e of clip.edges || []) {
    if (ids.has(e.from) && ids.has(e.to)) graph.edges.push({ from: ids.get(e.from), port: e.port, to: ids.get(e.to) });
  }
  return [...ids.values()];
}

let clipboard = null;                         // partagé entre canevas (copier dans un workflow, coller dans un autre)
const readClip = () => {
  try { return clipboard || JSON.parse(sessionStorage.getItem(CLIP_KEY) || 'null'); } catch { return clipboard; }
};
const writeClip = (clip) => {
  clipboard = clip;
  try { sessionStorage.setItem(CLIP_KEY, JSON.stringify(clip)); } catch { /* stockage plein : mémoire seule */ }
};

/** Départ et durée des billes : [{ move, start, duration }]. Un passage attend que la bille du même job soit arrivée sur la brique de
 *  départ ; les branches parties d'une même brique avancent ensemble ; des jobs différents sont décalés. Une longue suite de
 *  briques rapides est accélérée. `moves` : dans l'ordre des passages ; `arrivals` est mis à jour. Fonction pure (testée). */
export function planMoves(moves, arrivals, now) {
  for (const [key, at] of arrivals) if (at <= now) arrivals.delete(key);
  const perRun = new Map();
  for (const m of moves) perRun.set(m.run, (perRun.get(m.run) || 0) + 1);
  const runs = [...perRun.keys()];
  return moves.map((move) => {
    const duration = Math.round(Math.min(900, Math.max(300, 2700 / perRun.get(move.run))));
    const start = arrivals.get(`${move.run}|${move.from}`) ?? now + runs.indexOf(move.run) * 140;
    const to = `${move.run}|${move.to}`;
    arrivals.set(to, Math.max(arrivals.get(to) || 0, start + duration));
    return { move, start, duration };
  });
}

export function createCanvas({ graph, bricks, editable, summary, note = () => null, onSelect = () => {}, onChange = () => {} }) {
  const outputs = (n) => nodeOutputs(bricks[n.brick], n);
  const isTrigger = (id) => bricks[graph.nodes.find((n) => n.id === id)?.brick]?.kind === 'trigger';
  let pan = { x: 40, y: 30 };
  let zoom = 1;
  let selected = null;            // { type: 'node' | 'edge', id } ou { type: 'nodes', ids } (plusieurs briques)
  let picked = new Set();         // briques sélectionnées
  let pastes = 0;                 // collages successifs de la même copie : décalés à chaque fois
  let lastPointer = null;         // position de la souris sur le canevas (collage sous la souris)
  let live = null;
  let runSteps = null;
  let errors = {};
  const seenMoves = new Set();
  const arrivals = new Map();          // job et brique → fin de la dernière animation arrivée là
  let liveStarted = false;

  const links = document.createElementNS(SVG, 'svg');
  links.setAttribute('class', 'wf-links');
  links.setAttribute('aria-hidden', 'true');
  const nodesLayer = h('div', { class: 'wf-nodes' });
  const viewport = h('div', { class: 'wf-viewport' }, links, nodesLayer);
  const zoomLabel = h('span', { class: 'wf-zoom-label' }, '100 %');
  const tools = h('div', { class: 'wf-canvas-tools' },
    h('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Zoom arrière', onclick: () => zoomBy(1 / 1.2) }, '−'),
    zoomLabel,
    h('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Zoom avant', onclick: () => zoomBy(1.2) }, '+'),
    h('button', { type: 'button', class: 'btn btn-small', onclick: () => fit() }, 'Ajuster'));
  const band = h('div', { class: 'wf-band', hidden: true });
  const el = h('div', { class: `flow-canvas${editable ? ' wf-editable' : ''}`, role: 'application', tabindex: '-1',
    'aria-label': editable ? 'Canevas du workflow (modification)' : 'Canevas du workflow' }, viewport, band, tools);

  const applyView = () => {
    viewport.style.transform = `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`;
    zoomLabel.textContent = `${Math.round(zoom * 100)} %`;
  };
  const zoomBy = (f, cx = el.clientWidth / 2, cy = el.clientHeight / 2) => {
    const z = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, zoom * f));
    pan = { x: cx - (cx - pan.x) * (z / zoom), y: cy - (cy - pan.y) * (z / zoom) };
    zoom = z;
    applyView();
  };
  const fit = () => {
    if (!graph.nodes.length || !el.clientWidth) return;
    const xs = graph.nodes.map((n) => n.x);
    const ys = graph.nodes.map((n) => n.y);
    const w = Math.max(...xs) + NODE_W - Math.min(...xs);
    const hgt = Math.max(...ys) + 130 - Math.min(...ys);
    zoom = Math.min(1, Math.max(FIT_MIN, Math.min((el.clientWidth - 80) / w, (el.clientHeight - 80) / hgt)));   // lisible d'abord
    const left = w * zoom > el.clientWidth - 40 ? 30 : (el.clientWidth - w * zoom) / 2;          // trop large : calé à gauche
    pan = { x: left - Math.min(...xs) * zoom, y: Math.max(20, (el.clientHeight - hgt * zoom) / 2) - Math.min(...ys) * zoom };
    applyView();
  };
  const toCanvas = (e) => {
    const r = el.getBoundingClientRect();
    return { x: (e.clientX - r.left - pan.x) / zoom, y: (e.clientY - r.top - pan.y) / zoom };
  };

  // --- Dessin ---------------------------------------------------------------------------------------------------
  const nodeEls = new Map();
  const nodeEl = (n) => {
    const b = bricks[n.brick];
    const outs = outputs(n);
    const st = runSteps?.[n.id];
    const err = errors[n.id];
    const sel = picked.has(n.id);
    const div = h('div', {
      class: `wf-node wf-node-${b ? b.kind : 'action'} ${b?.tone || ''}${sel ? ' wf-selected' : ''}${err ? ' wf-node-invalid' : ''}${st ? ` wf-st-${st}` : ''}`,
      'data-id': n.id, tabindex: '0', role: 'group',
      'aria-label': `${b ? b.label : n.brick}${summary(n) ? ` : ${summary(n)}` : ''}${err ? ` — erreur : ${err}` : ''}` },
    h('div', { class: 'wf-node-head' },
      h('span', { class: 'wf-node-icon', 'aria-hidden': 'true' }, icon(b ? b.icon : 'info', { size: 16 })),
      h('span', { class: 'wf-node-title' }, b ? b.label : n.brick),
      n.alias ? h('span', { class: 'wf-node-alias', title: `Variables : {var.${n.alias}.…}` }, n.alias) : null,
      st ? h('span', { class: `badge badge-${st} wf-node-state` }, LIVE_STATE[st] || st) : null),
    summary(n) ? h('div', { class: 'wf-node-body' }, summary(n)) : null,
    err ? h('div', { class: 'wf-node-error' }, err) : null,
    note(n) ? h('div', { class: 'wf-node-note' }, note(n)) : null,
    h('div', { class: 'wf-node-live', 'aria-live': 'off' }),
    b?.kind !== 'trigger' ? h('span', { class: 'wf-port wf-port-in', 'data-port': 'in', title: 'Entrée' }) : null,
    outs.map((o, i) => {
      const port = h('span', { class: `wf-port wf-port-out${o.error ? ' wf-port-error' : ''}${o.custom ? ' wf-port-custom' : ''}`, 'data-port': o.key, title: o.label ? `Sortie : ${o.label}` : 'Sortie' },
        o.label ? h('span', { class: 'wf-port-label' }, o.label) : null);
      port.style.top = `${PORT_Y + i * PORT_STEP - 9}px`;          // CSSOM : permis par la CSP (pas d'attribut style)
      return port;
    }));
    div.style.left = `${n.x}px`;
    div.style.top = `${n.y}px`;
    div.style.minHeight = `${Math.max(64, PORT_Y * 2 + (outs.length - 1) * PORT_STEP)}px`;
    return div;
  };
  const LIVE_STATE = { succeeded: 'faite', failed: 'en échec', cancelled: 'abandonnée', ready: 'en attente', running: 'en action', on_hold: 'en pause' };

  const drawEdges = () => {
    while (links.firstChild) links.removeChild(links.firstChild);
    const litPaths = [];
    graph.edges.forEach((e, i) => {
      const a = graph.nodes.find((n) => n.id === e.from);
      const b = graph.nodes.find((n) => n.id === e.to);
      if (!a || !b) return;
      const idx = Math.max(0, outputs(a).findIndex((o) => o.key === e.port));
      const d = edgePath(portPos(a, 'out', idx), portPos(b, 'in'));
      const sel = selected?.type === 'edge' && selected.id === i;
      const walked = runSteps && runSteps[e.to] && runSteps[e.from] === 'succeeded';
      const path = document.createElementNS(SVG, 'path');
      path.setAttribute('d', d);
      // Brique(s) choisie(s) : liens d'entrée et de sortie en surbrillance, dessinés au-dessus des autres.
      const lit = picked.has(e.from) ? ' wf-link-lit wf-link-out' : picked.has(e.to) ? ' wf-link-lit wf-link-in' : '';
      path.setAttribute('class', `wf-link${e.port === ERROR_PORT ? ' wf-link-error' : ''}${sel ? ' wf-selected' : ''}${walked ? ' wf-link-walked' : ''}${lit}`);
      if (lit) litPaths.push(path);
      path.dataset.key = `${e.from}>${e.to}`;
      links.append(path);
      if (editable) {
        const hit = document.createElementNS(SVG, 'path');
        hit.setAttribute('d', d);
        hit.setAttribute('class', 'wf-link-hit');
        hit.dataset.index = String(i);
        links.append(hit);
      }
    });
    // Sortie « échec » : petit anneau discret, plein seulement si elle est reliée.
    for (const [id, div] of nodeEls) div.querySelector('.wf-port-error')?.classList.toggle('is-linked', graph.edges.some((e) => e.from === id && e.port === ERROR_PORT));
    links.append(...litPaths);                 // au premier plan (sans capter les clics : zones .wf-link-hit dessous)
  };
  const drawLive = () => {
    for (const [id, div] of nodeEls) {
      const box = div.querySelector('.wf-node-live');
      const c = live?.nodes?.[id];
      replace(box, ...(c ? Object.entries(LIVE_LABELS).filter(([k]) => c[k]).map(([k, label]) =>
        h('span', { class: `wf-chip wf-chip-${k}`, title: 'Choisir la brique pour voir ses médias' }, `${c[k]} ${label}`)) : []));
      div.classList.toggle('wf-node-busy', Boolean(c && (c.ready || c.running || c.on_hold)));
    }
  };
  const draw = () => {
    // Le focus clavier reste dans le canevas (sur la même brique si elle existe encore) : sinon, après un collage ou
    // une suppression, Suppr et Ctrl+V n'arrivent plus au canevas.
    const active = el.contains(document.activeElement) ? document.activeElement.closest?.('.wf-node')?.dataset.id || '' : null;
    nodeEls.clear();
    replace(nodesLayer, ...graph.nodes.map((n) => { const d = nodeEl(n); nodeEls.set(n.id, d); return d; }));
    drawEdges();
    drawLive();
    if (active !== null && !el.contains(document.activeElement)) ((picked.has(active) && nodeEls.get(active)) || el).focus({ preventScroll: true });
  };

  // --- Jobs qui passent d'une brique à l'autre -------------------------------------------------------------------
  // Une seule bille par job : les passages d'un même job se suivent (planMoves), même reçus ensemble.
  const animate = (move, delay, duration) => {
    setTimeout(() => {
      const path = links.querySelector(`path.wf-link[data-key="${CSS.escape(`${move.from}>${move.to}`)}"]`);
      if (!path) return;
      const dot = document.createElementNS(SVG, 'circle');
      dot.setAttribute('r', '6');
      dot.setAttribute('class', 'wf-token');
      const anim = document.createElementNS(SVG, 'animateMotion');
      anim.setAttribute('dur', `${duration}ms`);
      anim.setAttribute('fill', 'freeze');
      anim.setAttribute('begin', 'indefinite');
      anim.setAttribute('path', path.getAttribute('d'));
      dot.append(anim);
      links.append(dot);
      try { anim.beginElement(); } catch { /* navigateur sans SMIL : pas d'animation */ }
      setTimeout(() => dot.remove(), duration);
    }, delay);
  };
  const setLive = (data) => {
    live = data;
    drawLive();
    const fresh = (data?.moves || []).filter((m) => !seenMoves.has(m.id));
    fresh.forEach((m) => seenMoves.add(m.id));
    if (liveStarted && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      const now = performance.now();
      planMoves(fresh.slice(-20), arrivals, now).forEach((p) => animate(p.move, p.start - now, p.duration));
    }
    liveStarted = true;
  };

  // --- Interactions ---------------------------------------------------------------------------------------------
  const select = (sel, notify = true) => {
    if (sel?.type === 'nodes' && sel.ids.length === 1) sel = { type: 'node', id: sel.ids[0] };
    if (sel?.type === 'nodes' && !sel.ids.length) sel = null;
    selected = sel;
    picked = new Set(sel?.type === 'node' ? [sel.id] : sel?.type === 'nodes' ? sel.ids : []);
    for (const [id, div] of nodeEls) div.classList.toggle('wf-selected', picked.has(id));
    drawEdges();
    if (notify) onSelect(sel);
  };
  const selectIds = (ids, notify = true) => select({ type: 'nodes', ids: [...new Set(ids)] }, notify);
  const pickedNodes = () => graph.nodes.filter((n) => picked.has(n.id));

  // --- Copier, couper, coller, supprimer la sélection -------------------------------------------------------------
  const copy = () => {
    const clip = copyNodes(graph, [...picked], isTrigger);
    if (!clip) return 0;
    writeClip(clip);
    pastes = 0;
    return clip.nodes.length;
  };
  const removeSelected = () => {
    const ids = new Set([...picked].filter((id) => !isTrigger(id)));
    if (!ids.size) return 0;
    graph.nodes = graph.nodes.filter((n) => !ids.has(n.id));
    graph.edges = graph.edges.filter((e) => !ids.has(e.from) && !ids.has(e.to));
    selected = null;
    picked = new Set();
    draw();
    onSelect(null);
    onChange('remove');
    return ids.size;
  };
  const paste = () => {
    const clip = readClip();
    if (!editable || !clip) return 0;
    pastes += 1;
    const inside = lastPointer && lastPointer.x >= 0;      // souris sur le canevas : collé dessous
    const ids = pasteNodes(graph, clip, inside ? { x: lastPointer.cx + (pastes - 1) * PASTE_STEP / 2, y: lastPointer.cy + (pastes - 1) * PASTE_STEP / 2 } : null,
      pastes * PASTE_STEP, (key) => Boolean(bricks[key]) && bricks[key].kind !== 'trigger');
    if (!ids.length) return 0;
    draw();
    selectIds(ids);
    onChange('add');
    return ids.length;
  };
  let drag = null;
  el.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || e.target.closest('.wf-canvas-tools')) return;
    const nodeDiv = e.target.closest('.wf-node');
    const out = editable && e.target.closest('.wf-port-out');
    const p = toCanvas(e);
    if (out && nodeDiv) {
      const temp = document.createElementNS(SVG, 'path');
      temp.setAttribute('class', 'wf-link wf-link-temp');
      links.append(temp);
      const from = graph.nodes.find((n) => n.id === nodeDiv.dataset.id);
      drag = { kind: 'link', from, port: out.dataset.port, temp, idx: outputs(from).findIndex((o) => o.key === out.dataset.port) };
    } else if (nodeDiv) {
      const n = graph.nodes.find((x) => x.id === nodeDiv.dataset.id);
      const additive = e.shiftKey || e.ctrlKey || e.metaKey;
      if (additive) {                                         // Maj / Ctrl + clic : ajoute ou retire de la sélection
        const ids = new Set(picked);
        if (ids.has(n.id)) ids.delete(n.id); else ids.add(n.id);
        selectIds([...ids]);
      } else if (!picked.has(n.id)) {
        select({ type: 'node', id: n.id });
      }
      nodeDiv.focus({ preventScroll: true });
      if (editable && picked.has(n.id)) {
        drag = { kind: 'node', n, start: p, origin: pickedNodes().map((x) => ({ n: x, x: x.x, y: x.y })), moved: false,
          single: !additive && picked.size > 1 };          // clic sans glisser dans un groupe : ne garder que celle-ci
      }
    } else if (editable && e.target.closest('.wf-link-hit')) {
      select({ type: 'edge', id: Number(e.target.closest('.wf-link-hit').dataset.index) });
      el.focus({ preventScroll: true });
    } else if (e.shiftKey || e.ctrlKey || e.metaKey) {      // rectangle de sélection
      drag = { kind: 'band', start: p, base: e.ctrlKey || e.metaKey ? [...picked] : [] };
      el.focus({ preventScroll: true });
    } else {
      drag = { kind: 'pan', sx: e.clientX - pan.x, sy: e.clientY - pan.y, moved: false };
      el.focus({ preventScroll: true });
    }
    if (drag) { el.setPointerCapture(e.pointerId); e.preventDefault(); }
  });
  el.addEventListener('pointermove', (e) => {
    const r = el.getBoundingClientRect();
    const q = toCanvas(e);
    lastPointer = { x: e.clientX - r.left, cx: q.x, cy: q.y };
    if (!drag) return;
    const p = q;
    if (drag.kind === 'node') {
      const dx = Math.round((p.x - drag.start.x) / SNAP) * SNAP;
      const dy = Math.round((p.y - drag.start.y) / SNAP) * SNAP;
      if (!dx && !dy && !drag.moved) return;
      for (const o of drag.origin) {                          // toute la sélection bouge ensemble
        o.n.x = o.x + dx;
        o.n.y = o.y + dy;
        const div = nodeEls.get(o.n.id);
        div.style.left = `${o.n.x}px`;
        div.style.top = `${o.n.y}px`;
      }
      drag.moved = true;
      drawEdges();
    } else if (drag.kind === 'band') {
      const x1 = Math.min(drag.start.x, p.x); const y1 = Math.min(drag.start.y, p.y);
      const x2 = Math.max(drag.start.x, p.x); const y2 = Math.max(drag.start.y, p.y);
      band.hidden = false;
      band.style.left = `${x1 * zoom + pan.x}px`;
      band.style.top = `${y1 * zoom + pan.y}px`;
      band.style.width = `${(x2 - x1) * zoom}px`;
      band.style.height = `${(y2 - y1) * zoom}px`;
      drag.rect = [x1, y1, x2, y2];
    } else if (drag.kind === 'link') {
      drag.temp.setAttribute('d', edgePath(portPos(drag.from, 'out', Math.max(0, drag.idx)), p));
    } else {
      pan = { x: e.clientX - drag.sx, y: e.clientY - drag.sy };
      drag.moved = true;
      applyView();
    }
  });
  el.addEventListener('pointerleave', () => { if (!drag) lastPointer = null; });
  el.addEventListener('pointerup', (e) => {
    if (!drag) return;
    const d = drag;
    drag = null;
    if (d.kind === 'band') {
      band.hidden = true;
      const [x1, y1, x2, y2] = d.rect || [0, 0, -1, -1];
      const inside = graph.nodes.filter((n) => n.x < x2 && n.x + NODE_W > x1 && n.y < y2 && n.y + 60 > y1).map((n) => n.id);
      selectIds([...d.base, ...inside]);
      return;
    }
    if (d.kind === 'node' && !d.moved && d.single) { select({ type: 'node', id: d.n.id }); return; }
    if (d.kind === 'link') {
      d.temp.remove();
      const target = document.elementFromPoint(e.clientX, e.clientY)?.closest('.wf-node');
      const to = target?.dataset.id;
      if (to && canLink(graph, d.from.id, d.port, to, isTrigger)) {
        graph.edges.push({ from: d.from.id, port: d.port, to });
        drawEdges();
        onChange('link', to);
      }
    } else if (d.kind === 'node' && d.moved) {
      onChange('move');
    } else if (d.kind === 'pan' && !d.moved) {
      select(null);
    }
  });
  el.addEventListener('wheel', (e) => {
    e.preventDefault();
    const r = el.getBoundingClientRect();
    zoomBy(e.deltaY < 0 ? 1.1 : 1 / 1.1, e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });
  el.addEventListener('focusin', (e) => {
    const div = e.target.closest?.('.wf-node');
    if (div && !picked.has(div.dataset.id)) select({ type: 'node', id: div.dataset.id });   // Tab : brique suivante
  });
  el.addEventListener('keydown', (e) => {
    if (e.target.closest('input, textarea, select')) return;
    const mod = e.ctrlKey || e.metaKey;
    const key = e.key.toLowerCase();
    if (mod && key === 'c') { if (copy()) e.preventDefault(); return; }
    if (mod && key === 'a') { e.preventDefault(); selectIds(graph.nodes.map((n) => n.id)); return; }
    if (!editable) return;
    if (mod && key === 'v') { e.preventDefault(); paste(); return; }
    if (mod && key === 'x') { if (copy()) { e.preventDefault(); removeSelected(); } return; }
    if (e.key === 'Escape') { select(null); return; }
    if (!selected) return;
    if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      if (selected.type === 'edge') removeEdge(selected.id);
      else removeSelected();
      return;
    }
    const step = { ArrowLeft: [-SNAP, 0], ArrowRight: [SNAP, 0], ArrowUp: [0, -SNAP], ArrowDown: [0, SNAP] }[e.key];
    if (step && picked.size) {
      e.preventDefault();
      for (const n of pickedNodes()) {
        n.x += step[0] * (e.shiftKey ? 5 : 1);
        n.y += step[1] * (e.shiftKey ? 5 : 1);
        const div = nodeEls.get(n.id);
        div.style.left = `${n.x}px`;
        div.style.top = `${n.y}px`;
      }
      drawEdges();
      onChange('move');
    }
  });

  // --- Modifications (depuis le panneau ou le clavier) ------------------------------------------------------------
  const removeEdge = (i) => {
    graph.edges.splice(i, 1);
    select(null);
    onChange('unlink');
  };
  const removeNode = (id) => {
    if (isTrigger(id)) return;
    graph.nodes = graph.nodes.filter((n) => n.id !== id);
    graph.edges = graph.edges.filter((e) => e.from !== id && e.to !== id);
    selected = null;
    picked = new Set();
    draw();
    onSelect(null);
    onChange('remove');
  };
  const addNode = (brickKey, at = null) => {
    const center = at || { x: (el.clientWidth / 2 - pan.x) / zoom - NODE_W / 2, y: (el.clientHeight / 2 - pan.y) / zoom - 30 };
    const n = { id: newNodeId(graph), brick: brickKey, params: {}, x: Math.round(center.x / SNAP) * SNAP, y: Math.round(center.y / SNAP) * SNAP };
    // Raccordement automatique à la brique choisie (sortie principale), pour enchaîner vite.
    const prev = selected?.type === 'node' ? graph.nodes.find((x) => x.id === selected.id) : null;
    if (!at && prev) { n.x = prev.x + NODE_W + 80; n.y = prev.y; }
    graph.nodes.push(n);
    if (prev && outputs(prev).length && canLink(graph, prev.id, outputs(prev)[0].key, n.id, isTrigger)) {
      graph.edges.push({ from: prev.id, port: outputs(prev)[0].key, to: n.id });
    }
    selected = { type: 'node', id: n.id };
    picked = new Set([n.id]);
    draw();
    onSelect(selected);
    onChange('add', n.id);
    nodeEls.get(n.id)?.focus({ preventScroll: true });
    return n;
  };
  el.addEventListener('dragover', (e) => { if (editable) e.preventDefault(); });
  el.addEventListener('drop', (e) => {
    const key = e.dataTransfer?.getData('application/x-theia-brick');
    if (!editable || !key) return;
    e.preventDefault();
    const p = toCanvas(e);
    addNode(key, { x: p.x - NODE_W / 2, y: p.y - 20 });
  });

  applyView();
  draw();
  return {
    el,
    get graph() { return graph; },
    select: (id) => select(id ? { type: 'node', id } : null, false),
    get picked() { return [...picked]; },
    addNode,
    removeNode,
    removeSelected,
    copy,
    paste,
    canPaste: () => editable && Boolean(readClip()),
    removeEdge,
    link: (from, port, to) => {
      if (!canLink(graph, from, port, to, isTrigger)) return false;
      graph.edges.push({ from, port, to });
      drawEdges();
      onChange('link', to);
      return true;
    },
    canLink: (from, port, to) => canLink(graph, from, port, to, isTrigger),
    redraw: draw,
    fit,
    setLive,
    setRunSteps: (steps) => { runSteps = steps; draw(); },
    setErrors: (map) => { errors = map || {}; draw(); },
  };
}
