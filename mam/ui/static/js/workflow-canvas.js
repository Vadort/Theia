// Canevas des workflows : briques posées librement, reliées par des liens courbes (courbes de Bézier, comme Node-RED),
// déplacement à la souris, zoom à la molette, déplacement de la vue en tirant le fond. En direct : nombre de jobs
// sur chaque brique (en attente, en action, en pause, en échec) et jobs qui glissent le long des liens quand ils
// passent d'une brique à l'autre. Clavier : Tab pour aller de brique en brique, flèches pour déplacer la brique
// choisie, Suppr pour la retirer ; les liens se créent aussi depuis le panneau de la brique (sans souris).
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

/** Peut-on relier `from` (sortie `port`) à `to` sans doublon, sans boucle et pas vers le déclencheur ? */
export function canLink(graph, from, port, to, isTrigger) {
  if (from === to || isTrigger(to)) return false;
  if (graph.edges.some((e) => e.from === from && e.port === port && e.to === to)) return false;
  const seen = new Set();
  const reaches = (n) => n === from || (!seen.has(n) && (seen.add(n), graph.edges.some((e) => e.from === n && reaches(e.to))));
  return !reaches(to);
}

export function createCanvas({ graph, bricks, editable, summary, onSelect = () => {}, onChange = () => {} }) {
  const outputs = (n) => bricks[n.brick]?.outputs ?? [{ key: 'out', label: '' }];
  const isTrigger = (id) => bricks[graph.nodes.find((n) => n.id === id)?.brick]?.kind === 'trigger';
  let pan = { x: 40, y: 30 };
  let zoom = 1;
  let selected = null;            // { type: 'node' | 'edge', id }
  let live = null;
  let runSteps = null;
  let errors = {};
  const seenMoves = new Set();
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
  const el = h('div', { class: `flow-canvas${editable ? ' wf-editable' : ''}`, role: 'application',
    'aria-label': editable ? 'Canevas du workflow (modification)' : 'Canevas du workflow' }, viewport, tools);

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
    const sel = selected?.type === 'node' && selected.id === n.id;
    const div = h('div', {
      class: `wf-node wf-node-${b ? b.kind : 'action'}${sel ? ' wf-selected' : ''}${err ? ' wf-node-invalid' : ''}${st ? ` wf-st-${st}` : ''}`,
      'data-id': n.id, tabindex: '0', role: 'group',
      'aria-label': `${b ? b.label : n.brick}${summary(n) ? ` : ${summary(n)}` : ''}${err ? ` — erreur : ${err}` : ''}` },
    h('div', { class: 'wf-node-head' },
      h('span', { class: 'wf-node-icon', 'aria-hidden': 'true' }, icon(b ? b.icon : 'info', { size: 16 })),
      h('span', { class: 'wf-node-title' }, b ? b.label : n.brick),
      st ? h('span', { class: `badge badge-${st} wf-node-state` }, LIVE_STATE[st] || st) : null),
    summary(n) ? h('div', { class: 'wf-node-body' }, summary(n)) : null,
    err ? h('div', { class: 'wf-node-error' }, err) : null,
    h('div', { class: 'wf-node-live', 'aria-live': 'off' }),
    b?.kind !== 'trigger' ? h('span', { class: 'wf-port wf-port-in', 'data-port': 'in', title: 'Entrée' }) : null,
    outs.map((o, i) => {
      const port = h('span', { class: 'wf-port wf-port-out', 'data-port': o.key, title: o.label ? `Sortie : ${o.label}` : 'Sortie' },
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
      path.setAttribute('class', `wf-link${sel ? ' wf-selected' : ''}${walked ? ' wf-link-walked' : ''}`);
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
    nodeEls.clear();
    replace(nodesLayer, ...graph.nodes.map((n) => { const d = nodeEl(n); nodeEls.set(n.id, d); return d; }));
    drawEdges();
    drawLive();
  };

  // --- Jobs qui passent d'une brique à l'autre -------------------------------------------------------------------
  const animate = (move, delay) => {
    const path = links.querySelector(`path.wf-link[data-key="${CSS.escape(`${move.from}>${move.to}`)}"]`);
    if (!path) return;
    setTimeout(() => {
      const dot = document.createElementNS(SVG, 'circle');
      dot.setAttribute('r', '6');
      dot.setAttribute('class', 'wf-token');
      const anim = document.createElementNS(SVG, 'animateMotion');
      anim.setAttribute('dur', '0.9s');
      anim.setAttribute('fill', 'freeze');
      anim.setAttribute('begin', 'indefinite');
      anim.setAttribute('path', path.getAttribute('d'));
      dot.append(anim);
      links.append(dot);
      try { anim.beginElement(); } catch { /* navigateur sans SMIL : pas d'animation */ }
      setTimeout(() => dot.remove(), 1100);
    }, delay);
  };
  const setLive = (data) => {
    live = data;
    drawLive();
    const fresh = (data?.moves || []).filter((m) => !seenMoves.has(m.id));
    fresh.forEach((m) => seenMoves.add(m.id));
    if (liveStarted && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      fresh.slice(-20).forEach((m, i) => animate(m, i * 140));
    }
    liveStarted = true;
  };

  // --- Interactions ---------------------------------------------------------------------------------------------
  const select = (sel, notify = true) => {
    selected = sel;
    for (const [id, div] of nodeEls) div.classList.toggle('wf-selected', sel?.type === 'node' && sel.id === id);
    drawEdges();
    if (notify) onSelect(sel);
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
      select({ type: 'node', id: n.id });
      if (editable) drag = { kind: 'node', n, dx: p.x - n.x, dy: p.y - n.y, div: nodeEls.get(n.id), moved: false };
    } else if (editable && e.target.closest('.wf-link-hit')) {
      select({ type: 'edge', id: Number(e.target.closest('.wf-link-hit').dataset.index) });
    } else {
      drag = { kind: 'pan', sx: e.clientX - pan.x, sy: e.clientY - pan.y, moved: false };
    }
    if (drag) { el.setPointerCapture(e.pointerId); e.preventDefault(); }
  });
  el.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const p = toCanvas(e);
    if (drag.kind === 'node') {
      drag.n.x = Math.round((p.x - drag.dx) / SNAP) * SNAP;
      drag.n.y = Math.round((p.y - drag.dy) / SNAP) * SNAP;
      drag.div.style.left = `${drag.n.x}px`;
      drag.div.style.top = `${drag.n.y}px`;
      drag.moved = true;
      drawEdges();
    } else if (drag.kind === 'link') {
      drag.temp.setAttribute('d', edgePath(portPos(drag.from, 'out', Math.max(0, drag.idx)), p));
    } else {
      pan = { x: e.clientX - drag.sx, y: e.clientY - drag.sy };
      drag.moved = true;
      applyView();
    }
  });
  el.addEventListener('pointerup', (e) => {
    if (!drag) return;
    const d = drag;
    drag = null;
    if (d.kind === 'link') {
      d.temp.remove();
      const target = document.elementFromPoint(e.clientX, e.clientY)?.closest('.wf-node');
      const to = target?.dataset.id;
      if (to && canLink(graph, d.from.id, d.port, to, isTrigger)) {
        graph.edges.push({ from: d.from.id, port: d.port, to });
        drawEdges();
        onChange('link');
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
    if (div && !(selected?.type === 'node' && selected.id === div.dataset.id)) select({ type: 'node', id: div.dataset.id });
  });
  el.addEventListener('keydown', (e) => {
    if (!editable || !selected || e.target.closest('input, textarea, select')) return;
    if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      if (selected.type === 'edge') removeEdge(selected.id);
      else removeNode(selected.id);
      return;
    }
    const step = { ArrowLeft: [-SNAP, 0], ArrowRight: [SNAP, 0], ArrowUp: [0, -SNAP], ArrowDown: [0, SNAP] }[e.key];
    if (step && selected.type === 'node') {
      e.preventDefault();
      const n = graph.nodes.find((x) => x.id === selected.id);
      n.x += step[0] * (e.shiftKey ? 5 : 1);
      n.y += step[1] * (e.shiftKey ? 5 : 1);
      const div = nodeEls.get(n.id);
      div.style.left = `${n.x}px`;
      div.style.top = `${n.y}px`;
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
    draw();
    onSelect(selected);
    onChange('add');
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
    addNode,
    removeNode,
    removeEdge,
    link: (from, port, to) => {
      if (!canLink(graph, from, port, to, isTrigger)) return false;
      graph.edges.push({ from, port, to });
      drawEdges();
      onChange('link');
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
