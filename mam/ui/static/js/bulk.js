// Sélection multiple et actions groupées (médiathèque, dossiers, utilisateurs) : case par ligne, case « tout
// sélectionner » (état intermédiaire), barre d'actions visible dès qu'un élément est coché, compte-rendu qui distingue
// toujours réussites et échecs. L'API vérifie les droits de chaque élément ; l'interface n'en suppose rien.
import { h, replace } from './dom.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

/** État de la case « tout sélectionner » : none, some (indéterminé) ou all. */
export function selectionState(visibleIds, checked) {
  const n = visibleIds.filter((id) => checked.has(id)).length;
  return n === 0 ? 'none' : n === visibleIds.length ? 'all' : 'some';
}

/** Ne garde cochés que les éléments encore affichés (après filtre, recherche ou rechargement). */
export function pruneSelection(checked, visibleIds) {
  const keep = new Set(visibleIds);
  for (const id of [...checked]) if (!keep.has(id)) checked.delete(id);
  return checked;
}

const plural = (n, one, many) => `${n} ${n > 1 ? many : one}`;

/**
 * Compte-rendu d'une opération groupée. `result` : { succeeded: [ids], failed: [{ id, status, detail }] }.
 * `nameOf(id)` : libellé d'un élément. Jamais « réussi » si un élément a échoué.
 */
export function summarizeBulk(result, { verb, where = '', one, many, nameOf = (id) => id }) {
  const ok = result.succeeded.length;
  const ko = result.failed.length;
  const reasons = result.failed.map((f) => `${nameOf(f.id)} : ${f.detail}`);
  const done = `${plural(ok, one, many)} ${verb}${ok > 1 ? 's' : ''}${where}`;
  if (!ko) return { kind: 'ok', text: `${done}.`, reasons };
  if (!ok) return { kind: 'error', text: `Aucun élément ${verb}${where} : ${plural(ko, 'échec', 'échecs')}.`, reasons };
  return { kind: 'error', text: `Opération partielle : ${done}, ${plural(ko, 'échec', 'échecs')}.`, reasons };
}

/** Exécute `fn(id)` pour chaque élément, l'un après l'autre ; un échec n'arrête pas les suivants. */
export async function runEach(ids, fn) {
  const out = { succeeded: [], failed: [] };
  for (const id of ids) {
    try { await fn(id); out.succeeded.push(id); } catch (err) { out.failed.push({ id, status: err.status || 0, detail: err.message }); }
  }
  return out;
}

// --- Composants ---------------------------------------------------------------------------------------------

/** Case d'une ligne ; `label` : nom accessible (« Sélectionner … »). Ne déclenche pas les actions de la ligne. */
export function rowCheckbox(label, checked, onChange, { disabled = false, title = null } = {}) {
  const box = h('input', { type: 'checkbox', class: 'row-check', 'aria-label': label, checked, disabled, title });
  // « click » (et non « change ») : l'événement porte Maj / Ctrl ; déclenché aussi par Espace sur la case.
  box.addEventListener('click', (e) => { e.stopPropagation(); onChange(box.checked, e); });
  // Les touches de la case ne déclenchent pas les raccourcis de la ligne, sauf Échap et Ctrl/Cmd + A (liste).
  box.addEventListener('keydown', (e) => { if (e.key !== 'Escape' && !isSelectAll(e)) e.stopPropagation(); });
  return box;
}

/** Case « tout sélectionner » (indéterminée si une partie seulement est cochée). */
export function selectAllCheckbox(label, stateName, onChange) {
  const box = h('input', { type: 'checkbox', class: 'row-check', 'aria-label': label, checked: stateName === 'all' });
  box.indeterminate = stateName === 'some';
  box.addEventListener('click', (e) => e.stopPropagation());
  box.dataset.all = '1';
  box.addEventListener('change', () => onChange(box.checked));     // état réel au clic (indéterminé → coché)
  return box;
}

/**
 * Barre d'actions groupées : vide (masquée) sans sélection ; sinon nombre d'éléments cochés, actions, « Tout
 * désélectionner ». Région annoncée par les lecteurs d'écran.
 */
export function renderBulkBar(host, { count, noun, actions = [], onClear }) {
  host.classList.add('bulk-bar');
  host.setAttribute('role', 'region');
  host.setAttribute('aria-label', 'Actions sur la sélection');
  host.hidden = count === 0;
  if (!count) { replace(host); return; }
  replace(host,
    h('p', { class: 'bulk-count', 'aria-live': 'polite' }, h('strong', {}, String(count)), ` ${noun}${count > 1 ? 's' : ''} sélectionné${count > 1 ? 's' : ''}`),
    h('div', { class: 'bulk-actions' }, actions,
      h('button', { type: 'button', class: 'btn btn-quiet btn-small', onclick: onClear }, 'Tout désélectionner')));
}

/** Détail des échecs d'une opération groupée (liste dépliable sous le message). */
export function failureDetails(reasons) {
  if (!reasons.length) return null;
  return h('details', { class: 'bulk-failures', open: reasons.length <= 5 }, h('summary', {}, `Détail des échecs (${reasons.length})`),
    h('ul', {}, reasons.map((r) => h('li', {}, r))));
}

// --- Raccourcis (souris et clavier) ------------------------------------------------------------------------

/** Identifiants de la plage entre `fromId` et `toId` (bornes incluses), dans l'ordre affiché ; [toId] sans ancre. */
export function rangeIds(ids, fromId, toId) {
  const a = ids.indexOf(fromId);
  const b = ids.indexOf(toId);
  if (b < 0) return [];
  if (a < 0) return [toId];
  return ids.slice(Math.min(a, b), Math.max(a, b) + 1);
}

/**
 * Applique un geste de sélection à `checked` (Set) et renvoie la nouvelle ancre.
 * - toggle (Ctrl/Cmd + clic, Espace) : ajoute ou retire l'élément, les autres restent ;
 * - range (Maj + clic, Maj + Espace) : ajoute la plage depuis l'ancre (dernier élément coché ou décoché) ;
 * Les éléments hors de `ids` (masqués) ne sont jamais touchés.
 */
export function applySelection(checked, ids, id, { mode, anchor }) {
  if (!ids.includes(id)) return anchor;
  if (mode === 'range' && anchor && ids.includes(anchor)) {
    for (const x of rangeIds(ids, anchor, id)) checked.add(x);
    return anchor;                                 // l'ancre reste : plusieurs Maj + clic successifs ajustent la plage
  }
  if (checked.has(id)) checked.delete(id); else checked.add(id);
  return id;
}

/**
 * Sélection en cliquant sur les médias eux-mêmes, comme dans un explorateur de fichiers. Renvoie la nouvelle ancre.
 * - toggle (Ctrl/Cmd + clic) : ajoute ou retire ; `current`, le média du dernier clic simple, fait partie de la sélection ;
 * - range (Maj + clic) : la plage depuis l'ancre remplace la sélection ; `keep` (Ctrl + Maj) : elle s'y ajoute.
 */
export function pickSelection(checked, ids, id, { mode, anchor, current = null, keep = false }) {
  if (!ids.includes(id)) return anchor;
  if (mode === 'range') {
    const from = ids.includes(anchor) ? anchor : ids.includes(current) ? current : id;
    if (!keep) checked.clear();
    for (const x of rangeIds(ids, from, id)) checked.add(x);
    return from;
  }
  if (!checked.size && current && current !== id && ids.includes(current)) checked.add(current);
  if (checked.has(id)) checked.delete(id); else checked.add(id);
  return id;
}

/** Geste demandé par un clic (null : clic simple, comportement habituel de la ligne). */
export function clickMode(e) {
  if (e.shiftKey) return 'range';
  if (e.ctrlKey || e.metaKey) return 'toggle';
  return null;
}

const NON_TEXT_INPUTS = new Set(['checkbox', 'radio', 'button', 'submit', 'reset']);

/** Ctrl/Cmd + A dans la liste ; pas dans un champ de saisie de texte, qui garde la sélection de son contenu. */
export function isSelectAll(e) {
  if (!(e.ctrlKey || e.metaKey) || e.altKey || (e.key !== 'a' && e.key !== 'A')) return false;
  const t = e.target;
  if (!t) return true;
  if (t.isContentEditable || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT') return false;
  return t.tagName !== 'INPUT' || NON_TEXT_INPUTS.has((t.type || '').toLowerCase());
}
