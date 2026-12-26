// Fiche média : boutons « Archiver », « Restaurer » et, sur un subclip, « Restaurer l'extrait » (mam/api/archive_routes.py).
import { announce, busy, formMessage, h, openDialog, replace } from './dom.js';
import { formatBytes } from './format.js';
import { icon } from './icons.js';

const LABELS = { archive: ['Archiver', 'storage'], restore: ['Restaurer', 'download'], restore_part: ['Restaurer l’extrait', 'download'] };
const DOING = { archive: 'Archivage en cours', restore: 'Restauration en cours', restore_part: 'Restauration de l’extrait en cours' };
const DONE = { archive: 'Original archivé.', restore: 'Original restauré.', restore_part: 'Extrait restauré dans un nouveau média.' };
const FAILED = { archive: 'Archivage en échec', restore: 'Restauration en échec', restore_part: 'Restauration de l’extrait en échec' };
export const isRunning = (job) => Boolean(job) && ['pending', 'running'].includes(job.status);

/** Ligne de suivi du dernier job, ou null s'il n'y a rien à dire. Fonction pure, testée. */
export function jobLine(job, watched) {
  if (!job) return null;
  if (isRunning(job)) return { kind: 'info', text: DOING[job.action], detail: job.detail || null, progress: job.progress ?? null };
  if (job.status === 'failed') return { kind: 'error', text: FAILED[job.action], detail: job.error || null, progress: null };
  if (job.status !== 'succeeded' || !(watched || job.result_asset_id)) return null;
  return { kind: 'ok', text: DONE[job.action], detail: null, progress: null, link: job.result_asset_id || null };
}

export function archiveControl({ api, asset, signal, onChange }) {
  const button = h('span', { class: 'archive-button' });
  const node = h('div', { 'aria-live': 'polite' });
  let view = null;
  let watched = false;
  let timer = null;
  let drawn = '';

  const start = async (body, dialog, out, go) => {
    busy(go, true, 'Envoi…');
    try {
      view = await api.startArchive(asset.id, body);
      watched = true;
      dialog.close();
      announce(DOING[body.action]);
      draw();
      plan();
    } catch (err) { busy(go, false); formMessage(out, 'error', err.message); }
  };

  const open = () => {
    const { action } = view;
    const out = h('div', { 'aria-live': 'polite' });
    let dialog;
    let body;
    let values;
    if (action === 'archive') {
      const pick = h('select', { id: 'arch-target' }, view.targets.map((t) => h('option', { value: t.id }, t.kind === 'storage' ? `${t.name} (SMB/NFS)` : `${t.name} (${t.kind.toUpperCase()})`)));
      body = view.targets.length ? h('div', {}, h('div', { class: 'field' }, h('label', { for: 'arch-target' }, 'Archive'), pick),
        h('p', {}, `L’original (${formatBytes(asset.size_bytes)}) est copié, la copie est vérifiée, puis il est retiré du stockage de Theia. Le proxy, les vignettes et les métadonnées restent.`))
        : h('p', {}, 'Aucune archive disponible : ajoutez une destination dans Paramètres → Échanges → Destinations.');
      values = () => ({ action, target: pick.value });
    } else if (action === 'restore') {
      const keep = h('input', { type: 'checkbox', id: 'arch-keep', checked: true, disabled: view.keep_only });
      body = h('div', {}, h('p', {}, `L’original (${formatBytes(asset.size_bytes)}) revient de « ${asset.archive?.target ?? ''} » dans le stockage de Theia.`),
        h('div', { class: 'field field-check' }, keep, h('label', { for: 'arch-keep' }, view.keep_only ? 'Garder la copie archivée (stockage en lecture seule)' : 'Garder la copie archivée')));
      values = () => ({ action, keep_archive: keep.checked });
    } else {
      const handles = h('input', { type: 'number', id: 'arch-handles', min: '0', max: '60', value: '0' });
      body = h('div', {}, h('p', {}, 'Seul le passage du subclip est rapatrié, sans réencodage, dans un nouveau média du même dossier. L’original entier reste archivé.'),
        h('div', { class: 'field' }, h('label', { for: 'arch-handles' }, 'Marge avant et après (secondes)'), handles));
      values = () => ({ action, handles: Number(handles.value) || 0 });
    }
    const possible = action !== 'archive' || view.targets.length;
    dialog = openDialog({ title: `${LABELS[action][0]} « ${asset.title} »`, body: h('div', {}, body, out), actions: [
      h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, possible ? 'Annuler' : 'Fermer'),
      possible ? h('button', { type: 'button', class: 'btn btn-primary', onclick: (e) => start(values(), dialog, out, e.currentTarget) }, LABELS[action][0]) : null] });
  };

  function draw() {
    const line = jobLine(view?.job, watched);
    const key = JSON.stringify([view?.action, view?.reason, line]);
    if (key === drawn) return;
    drawn = key;
    const running = isRunning(view?.job);
    const label = view ? LABELS[running ? view.job.action : view.action || (asset.clip ? 'restore_part' : 'archive')] : null;
    const reason = running ? DOING[view.job.action] : view?.action ? null : view?.reason;       // grisé, avec la raison, plutôt qu'absent
    replace(button, label ? h('button', { type: 'button', class: 'btn requires-online', disabled: Boolean(reason), title: reason, onclick: open }, icon(label[1]), label[0]) : null);
    replace(node, line ? h('div', { class: `notice ${{ error: 'notice-error', ok: 'notice-ok' }[line.kind] || ''}` }, h('strong', {}, line.text),
      line.detail ? h('span', {}, ` ${line.detail}`) : null, line.progress != null ? h('progress', { max: '100', value: String(line.progress), 'aria-label': line.text }) : null,
      line.link ? [' ', h('a', { href: `#/assets/${line.link}` }, 'Ouvrir l’extrait')] : null) : null);
  }

  async function load() {
    clearTimeout(timer);
    const before = isRunning(view?.job);
    try { view = await api.assetArchive(asset.id, signal); } catch { if (!before) return; }
    if (signal.aborted) return;
    draw();
    if (before && !isRunning(view.job)) { announce(jobLine(view.job, true)?.text || ''); await onChange(); }
    plan();
  }
  function plan() {
    clearTimeout(timer);
    if (!signal.aborted && isRunning(view?.job)) timer = setTimeout(load, 3000);
  }
  signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
  load();
  return { button, node, update(fresh) { const changed = fresh.updated_at !== asset.updated_at; asset = fresh; if (changed && !isRunning(view?.job)) load(); } };
}
