import path from 'node:path';

/** After Effects simulé : seules les fonctions de l'API UXP que le panneau appelle. `info(chemin)` rend {width, height, rate, duration, audio}. */
export function aftereffects({ info, render, ends = 'DONE' } = {}) {
  const S = { QUEUED: 1, UNQUEUED: 2, RENDERING: 3, DONE: 4, ERR_STOPPED: 5, USER_STOPPED: 6 };
  let ids = 0;
  const items = [];
  const set = (it, m, file) => Object.assign(it, { mainSource: {}, width: m.width, height: m.height, frameRate: m.rate, duration: m.duration, hasAudio: Boolean(m.audio), pixelAspect: m.ratio || 1, file, footageMissing: false });
  const footage = (name, m, file) => {
    const it = set({ id: ids += 1, name, proxySource: null }, m, file);
    it.setProxy = (p) => { it.proxySource = { file: p }; return true; };
    it.setProxyToNone = () => { it.proxySource = null; return true; };
    it.replace = (p) => { set(it, info(p), p); return true; };
    it.replaceWithPlaceholder = (n, width, height, rate, duration) => { set(it, { width, height, rate, duration }, null); return true; };
    it.remove = () => items.splice(items.indexOf(it), 1);
    items.push(it);
    return it;
  };
  const layer = (source, start = 0, from = 0, to = source.duration) => ({ source, startTime: start, inPoint: start + from, name: source.name, audioEnabled: source.hasAudio,
    get outPoint() { return start + Math.min(to, source.duration); }, set outPoint(v) { to = v - start; }, get hasAudio() { return source.hasAudio; }, get width() { return source.width; }, get height() { return source.height; } });
  const comp = (name, layers) => ({ id: ids += 1, name, layers, numLayers: layers.length, layer: (i) => layers[i - 1], duration: 30 });
  const list = [];
  const log = { rendered: [], undo: 0 };
  const queue = { rendering: false, get numItems() { return list.length; }, item: (i) => list[i - 1],
    items: { add(c) {
      const q = { comp: c, status: S.QUEUED, remove: () => list.splice(list.indexOf(q), 1), set render(v) { q.status = v ? S.QUEUED : S.UNQUEUED; } };
      const om = { templates: ['_HIDDEN X', 'ProRes', 'Séquence PNG'], file: null, applyTemplate(n) { if (!this.templates.includes(n)) return false; this.file = n === 'ProRes' ? '/x/Comp 1.mov' : '/x/Comp 1_[#####].png'; return true; }, getSettings: () => ({}) };
      q.outputModule = () => om;
      list.push(q);
      return q;
    } },
    renderAsync() {
      queue.rendering = true;
      const todo = list.filter((q) => q.status === S.QUEUED);
      setTimeout(() => { for (const q of todo) { log.rendered.push(q.comp.name); if (ends === 'DONE') render(q.comp, q.outputModule(1).file); q.status = S[ends]; } queue.rendering = false; }, 15);
      return true;
    } };
  const app = { beginUndoGroup: () => { log.undo += 1; }, endUndoGroup: () => { log.undo -= 1; },
    project: { activeItem: null, renderQueue: queue, importPlaceholder: (n, width, height, rate, duration) => footage(n, { width, height, rate, duration }, null), importFile: (o) => footage(path.basename(o.file), info(o.file), o.file) } };
  return { ae: { app, RQItemStatus: S, ImportOptions: class { constructor(file) { this.file = file; } } }, items, comp, layer, queue, list, log };
}
