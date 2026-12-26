// Glisser des médias vers un dossier (pages Médias et Dossiers) : médias emportés, dossiers possibles, étiquette sous le pointeur.
import { h } from './dom.js';
import { canMoveTo } from './perm.js';
import { translate } from './i18n.js';

/** Médias emportés : toute la sélection si l'on part d'un média coché, sinon ce média seul. Fonction pure, testée. */
export const draggedAssets = (asset, items, selected) => (selected.has(asset.id) && selected.size > 1 ? items.filter((a) => selected.has(a.id)) : [asset]);

/** Ce qui changerait de dossier : { ok, moving }. Ceux qui y sont déjà sont laissés ; un seul refus interdit ce dossier. Testée. */
export function dropPlan(assets, target, folders, me) {
  const moving = (assets || []).filter((a) => target && a.folder_id !== target.id);
  return { ok: moving.length > 0 && moving.every((a) => canMoveTo(a, target, folders, me)), moving };
}

/** Début d'un glissement : données, étiquette (titre ou nombre de médias) et lignes emportées estompées. Renvoie la fin. */
export function beginDrag(e, assets, rowOf) {
  e.dataTransfer.setData('application/x-mam-asset', assets.map((a) => a.id).join(','));
  e.dataTransfer.effectAllowed = 'move';
  const label = h('div', { class: 'drag-label', 'aria-hidden': 'true' },
    assets.length > 1 ? h('strong', {}, `${assets.length} ${translate('médias')}`) : h('span', { translate: 'no' }, assets[0].title));
  document.body.append(label);
  e.dataTransfer.setDragImage(label, -14, -10);
  const rows = assets.map((a) => rowOf(a.id)).filter(Boolean);
  // Après la prise de l'image par le navigateur : l'étiquette quitte la page, les lignes s'estompent.
  setTimeout(() => { label.remove(); rows.forEach((r) => r.classList.add('is-dragged')); });
  return () => setTimeout(() => rows.forEach((r) => r.classList.remove('is-dragged')));
}
