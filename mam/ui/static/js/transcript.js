// Transcription minutée d'un média (onglet « Transcription » de sa fiche) : cliquer une phrase va à ce moment de la vidéo ;
// la phrase en cours est mise en évidence pendant la lecture ; recherche dans le texte.
import { h, replace } from './dom.js';
import { formatClock } from './format.js';

const fold = (s) => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

/** Phrase lue à l'instant `t` (dernière commencée, si elle n'est pas finie), ou -1. Fonction pure, testée. */
export function segmentAt(segments, t) {
  let lo = 0;
  let hi = segments.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (segments[mid][0] <= t + 0.01) { found = mid; lo = mid + 1; } else hi = mid - 1;
  }
  return found >= 0 && t < segments[found][1] ? found : -1;
}

/** Indices des phrases qui contiennent tous les mots cherchés (accents et majuscules indifférents). Fonction pure, testée. */
export function matchSegments(segments, query) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  return segments.map((s, i) => [fold(s[2]), i]).filter(([text]) => words.every((w) => text.includes(w))).map(([, i]) => i);
}

/** `getVideo` : élément vidéo du lecteur affiché, ou null (proxy pas prêt). */
export function transcriptSection({ data, getVideo }) {
  const { segments } = data;
  let current = -1;
  const buttons = segments.map(([a, , text]) => h('button', { type: 'button', class: 'transcript-line', onclick: () => {
    const video = getVideo();
    if (!video) return;
    video.currentTime = a;
    video.play().catch(() => {});
  } }, h('span', { class: 'mono muted' }, formatClock(a) || '0:00'), h('span', {}, text)));
  const rows = buttons.map((b) => h('li', {}, b));
  const count = h('span', { class: 'muted', role: 'status' });
  const search = h('input', { type: 'search', id: 'transcript-q', autocomplete: 'off', placeholder: 'Chercher un mot', oninput: () => {
    const hits = new Set(matchSegments(segments, search.value));
    rows.forEach((r, i) => { r.hidden = !hits.has(i); });
    replace(count, search.value.trim() ? `${hits.size} phrase${hits.size > 1 ? 's' : ''}` : null);
  } });
  const list = h('ol', { class: 'transcript', tabindex: '-1' }, rows);
  const onTime = (e) => {
    if (e.target !== getVideo()) return;
    const i = segmentAt(segments, e.target.currentTime);
    if (i === current) return;
    buttons[current]?.removeAttribute('aria-current');
    current = i;
    if (i < 0) return;
    buttons[i].setAttribute('aria-current', 'true');
    // Défilement dans la liste seulement, jamais de la page, et pas pendant une recherche.
    if (!search.value && !e.target.paused) list.scrollTop = rows[i].offsetTop - list.offsetTop - list.clientHeight / 3;
  };
  document.addEventListener('timeupdate', onTime, true);       // le lecteur peut être recréé : écoute au niveau du document
  return {
    node: h('div', {},
      h('div', { class: 'transcript-head' }, h('label', { for: 'transcript-q', class: 'visually-hidden' }, 'Chercher dans la transcription'), search, count),
      data.outdated ? h('p', { class: 'help' }, 'Transcription faite sur une version précédente du fichier : relancez la brique « Transcription ».') : null,
      data.from_parent ? h('p', { class: 'help' }, 'Extrait de la transcription du média d’origine.') : null,
      list),
    destroy: () => document.removeEventListener('timeupdate', onTime, true),
  };
}
