// Fiche média : marqueurs posés par les workflows (brique « Marqueurs » : défauts, alertes PSE, plans) et pièces
// jointes (brique « Rapport » : PDF / HTML). Marqueurs reportés sur la timeline du lecteur (clic : aller à l'instant) et
// listés ; pièces jointes téléchargées avec le jeton média (toujours en téléchargement, jamais affichées dans Theia).
import { attachmentUrl } from './api.js';
import { busy, confirmDialog, formMessage, h, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';
import { formatTimecode } from './player.js';

export const MARKER_KINDS = { black: 'Noir', freeze: 'Image figée', silence: 'Silence', pse: 'PSE', scene: 'Plan', qc: 'Contrôle', ocr: 'Texte (OCR)' };

/** Résumé des marqueurs par type (« 3 noirs, 1 PSE, 12 plans ») : fonction pure (testée). */
export function markerSummary(list) {
  const counts = {};
  for (const m of list || []) counts[m.kind] = (counts[m.kind] || 0) + 1;
  return Object.entries(counts).map(([k, n]) => `${n} ${(MARKER_KINDS[k] || k).toLowerCase()}${n > 1 && !/[sx]$/.test(MARKER_KINDS[k] || k) ? 's' : ''}`).join(', ');
}

/** Rapports joints (PDF / HTML), du plus récent au plus ancien ; PDF avant HTML pour une même date : fonction pure (testée). */
export function reportsOf(files) {
  return (files || []).filter((f) => f.mime_type === 'application/pdf' || f.mime_type === 'text/html')
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)) || (a.mime_type === 'application/pdf' ? -1 : 1));
}

export function annotationsSection({ api, asset, signal, fps = 25, canEdit, getMarkers, getToken }) {
  const msg = h('div', { 'aria-live': 'polite' });
  const marksBox = h('div', {});
  const filesBox = h('div', {});
  const reportBox = h('span', { class: 'report-dl', hidden: true });
  let marks = [];
  let files = [];
  const timeline = () => getMarkers?.() || null;
  const seek = (t) => timeline()?.seek(t);

  function drawMarks() {
    timeline()?.setMarks(marks);
    if (!marks.length) { replace(marksBox); return; }
    replace(marksBox, h('h3', {}, `Marqueurs (${marks.length}) `, h('span', { class: 'help' }, markerSummary(marks))),
      h('ol', { class: 'annot-list', 'aria-label': 'Marqueurs des workflows' }, marks.map((m) => h('li', {},
        h('span', { class: `annot-dot kind-${m.kind}`, 'aria-hidden': 'true' }),
        h('button', { type: 'button', class: 'btn btn-small btn-ghost mono', onclick: () => seek(m.tc),
          'aria-label': `Aller à ${formatTimecode(m.tc, fps)} : ${m.label}` }, formatTimecode(m.tc, fps)),
        h('span', {}, m.label), m.source ? h('span', { class: 'help' }, m.source) : null))),
      canEdit ? h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online', onclick: clearMarks }, icon('trash', { size: 14 }),
        'Effacer les marqueurs') : null);
  }

  // Barre d'actions de la fiche : « Rapport » télécharge le dernier rapport ; menu des précédents s'il y en a.
  function drawReport() {
    const token = getToken?.();
    const reports = token ? reportsOf(files) : [];
    reportBox.hidden = !reports.length;
    if (!reports.length) { replace(reportBox); return; }
    const last = reports[0];
    const link = (f, cls) => h('a', { class: cls, href: attachmentUrl(f.id, token), download: f.name,
      title: `${f.name} · ${formatDate(f.created_at)}` }, ...(cls === 'btn' ? [icon('file', { size: 16 }), 'Rapport'] : [`${f.name} · ${formatDate(f.created_at)}`]));
    replace(reportBox, link(last, 'btn'),
      reports.length > 1 ? h('details', { class: 'report-menu' },
        h('summary', { class: 'btn btn-quiet', 'aria-label': `Tous les rapports (${reports.length})`, title: `Tous les rapports (${reports.length})` }, icon('chevron', { size: 14 })),
        h('ul', { role: 'list' }, reports.map((f) => h('li', {}, link(f, ''))))) : null);
  }

  function drawFiles() {
    drawReport();
    if (!files.length) { replace(filesBox); return; }
    const token = getToken?.();
    replace(filesBox, h('h3', {}, `Pièces jointes (${files.length})`),
      h('ul', { class: 'annot-list', 'aria-label': 'Pièces jointes' }, files.map((f) => h('li', {},
        icon(f.mime_type === 'application/pdf' ? 'file' : 'code', { size: 14 }),
        token ? h('a', { href: attachmentUrl(f.id, token), download: f.name }, f.name) : h('span', {}, f.name),
        h('span', { class: 'help' }, `${formatBytes(f.size_bytes)} · ${formatDate(f.created_at)}${f.source ? ` · ${f.source}` : ''}`),
        canEdit ? h('button', { type: 'button', class: 'btn btn-small btn-ghost requires-online', title: 'Supprimer',
          'aria-label': `Supprimer la pièce jointe « ${f.name} »`, onclick: (e) => removeFile(f, e.currentTarget) }, icon('trash', { size: 14 })) : null))));
  }

  async function clearMarks(e) {
    const button = e.currentTarget;
    if (!await confirmDialog({ title: 'Effacer les marqueurs ?', message: `Les ${marks.length} marqueurs de « ${asset.title} » seront supprimés.`,
      consequences: ['Un workflow avec la brique « Marqueurs » peut les reposer.'], confirmLabel: 'Effacer' })) return;
    busy(button, true, 'Suppression…');
    try { await api.clearMarkers(asset.id); marks = []; drawMarks(); formMessage(msg, 'ok', 'Marqueurs effacés.'); } catch (err) {
      busy(button, false); formMessage(msg, 'error', err.message);
    }
  }

  async function removeFile(f, button) {
    if (!await confirmDialog({ title: 'Supprimer la pièce jointe ?', message: `« ${f.name} » sera supprimée définitivement.`, confirmLabel: 'Supprimer' })) return;
    busy(button, true, '…');
    try { await api.deleteAttachment(f.id); files = files.filter((x) => x.id !== f.id); drawFiles(); formMessage(msg, 'ok', `« ${f.name} » supprimée.`); } catch (err) {
      busy(button, false); formMessage(msg, 'error', err.message);
    }
  }

  async function load() {
    const [m, a] = await Promise.allSettled([api.markers(asset.id, signal), api.attachments(asset.id, signal)]);
    if (signal?.aborted) return;
    marks = m.status === 'fulfilled' ? m.value : [];
    files = a.status === 'fulfilled' ? a.value : [];
    drawMarks();
    drawFiles();
    node.hidden = !marks.length && !files.length;
  }

  const node = h('section', { class: 'annotations', hidden: true, 'aria-labelledby': 'h-annotations' },
    h('h2', { id: 'h-annotations' }, 'Marqueurs et pièces jointes'), h('div', { class: 'card' }, msg, marksBox, filesBox));
  load();
  return {
    node,
    /** Bouton « Rapport » de la barre d'actions (caché tant qu'aucun rapport n'est joint). */
    reportButton: reportBox,
    /** Lecteur recréé : marqueurs reportés sur sa timeline ; `reload` : relit après la fin d'un workflow. */
    sync() { timeline()?.setMarks(marks); },
    reload: load,
    hasContent: () => Boolean(marks.length || files.length),
  };
}
