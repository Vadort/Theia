// États d'un média, au même style partout (liste, vignettes, dossiers, accueil, fiche) : une petite bille par état.
// Verte : indexé ; bleue : subclip ; orange : archivé (disparaît à la restauration) ; rouge : fichier absent.
import { h, statusBadge } from './dom.js';
import { formatDate } from './format.js';

/** Repères de `a` : [{ kind, text, title }]. Fonction pure, testée. */
export function marksOf(a) {
  return [
    a.clip ? { kind: 'clip', text: 'Subclip', title: 'Extrait d’un autre média : l’original est partagé' } : null,
    a.archive ? { kind: 'archive', text: 'Archivé', title: `Original archivé sur « ${a.archive.target} » le ${formatDate(a.archive.at)}` } : null,
    a.missing_since ? { kind: 'missing', text: 'Haute résolution manquante', title: `Haute résolution manquante (absente du stockage depuis le scan du ${formatDate(a.missing_since)})` } : null,
  ].filter(Boolean);
}

const dot = (kind, text, title) => h('span', { class: `state-dot is-${kind}`, role: 'img', 'aria-label': text, title: title || text });

/** Billes d'un média (listes, vignettes). Un traitement en attente, en cours ou en échec reste écrit : il demande de l'attention. */
export function stateDots(a, { status = true } = {}) {
  const marks = marksOf(a).map((m) => dot(m.kind, m.text, m.title));
  if (!status) return marks.length ? h('span', { class: 'state-dots' }, marks) : null;
  return h('span', { class: 'state-dots' }, a.status === 'indexed' ? dot('ok', 'Indexé') : statusBadge(a.status), marks);
}

/** Légende des billes, sous les listes. */
export function dotsLegend() {
  return h('p', { class: 'dots-legend help' }, [['ok', 'Indexé'], ['clip', 'Subclip'], ['archive', 'Archivé'], ['missing', 'Fichier absent']].map(([kind, text]) =>
    h('span', {}, h('span', { class: `state-dot is-${kind}`, 'aria-hidden': 'true' }), h('span', {}, text))));
}

/** Fiche et aperçu : bille et mot, ou null (le fichier absent y a sa propre mention). */
export function assetMarks(a) {
  const marks = marksOf(a).filter((m) => m.kind !== 'missing');
  return marks.length ? h('span', { class: 'state-marks' }, marks.map((m) => h('span', { title: m.title }, h('span', { class: `state-dot is-${m.kind}`, 'aria-hidden': 'true' }), h('span', {}, m.text)))) : null;
}
