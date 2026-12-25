// Repères d'un média, au même style partout (liste, vignettes, dossiers, accueil, fiche) : Subclip, Archivé, Restauré.
import { h } from './dom.js';
import { formatDate } from './format.js';

/** Repères de `a` : [{ text, title }]. Fonction pure, testée. */
export function marksOf(a) {
  return [
    a.clip ? { text: 'Subclip', title: 'Extrait d’un autre média : l’original est partagé' } : null,
    a.archive ? { text: 'Archivé', title: `Original archivé sur « ${a.archive.target} » le ${formatDate(a.archive.at)}` } : null,
    !a.archive && a.restored_at ? { text: 'Restauré', title: `Original revenu de son archive le ${formatDate(a.restored_at)}` } : null,
  ].filter(Boolean);
}

/** Élément à placer après le titre ou sur la vignette, ou null. */
export function assetMarks(a) {
  const marks = marksOf(a);
  return marks.length ? h('span', { class: 'clip-badge' }, marks.map((m) => h('span', { class: m.text === 'Subclip' ? 'is-clip' : null, title: m.title }, m.text))) : null;
}
