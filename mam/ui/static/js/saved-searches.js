// Bibliothèque → recherches enregistrées : appliquer une recherche (la sienne ou une partagée), enregistrer les
// filtres en cours sous un nom (personnelle ou partagée), supprimer la sienne. Une recherche enregistrée peut
// déclencher un workflow (brique « Recherche enregistrée ») ; l'API refuse de supprimer celle qu'un workflow utilise.
import { announce, busy, confirmDialog, formMessage, h, markInvalid, openDialog, replace } from './dom.js';
import { icon } from './icons.js';

export const SEARCH_KEYS = ['q', 'type', 'status', 'folder', 'tag', 'programme', 'author', 'location', 'shot_from', 'shot_to', 'field', 'bools'];

/** Critères à enregistrer d'après l'adresse de la bibliothèque (sans page, vue ni tri). Fonction pure (testée). */
export function searchCriteria(params) {
  return Object.fromEntries(SEARCH_KEYS.filter((k) => params[k] != null && String(params[k]).trim() !== '').map((k) => [k, String(params[k])]));
}

/** La recherche enregistrée correspond-elle aux filtres affichés ? Fonction pure (testée). */
export function sameCriteria(a, b) {
  const x = searchCriteria(a || {});
  const y = searchCriteria(b || {});
  return Object.keys(x).length === Object.keys(y).length && Object.keys(x).every((k) => x[k] === y[k]);
}

export function savedSearchBar({ api, params, navigate, signal }) {
  const bar = h('div', { class: 'saved-searches', role: 'group', 'aria-label': 'Recherches enregistrées' });
  const msg = h('div', { 'aria-live': 'polite' });
  const criteria = searchCriteria(params);
  const draw = (list) => {
    const current = list.find((s) => sameCriteria(s.params, params));
    const pick = h('select', { id: 'ss-pick', 'aria-label': 'Appliquer une recherche enregistrée' },
      h('option', { value: '' }, list.length ? 'Recherches enregistrées…' : 'Aucune recherche enregistrée'),
      list.map((s) => h('option', { value: s.id, selected: s === current }, `${s.name}${s.mine ? '' : ` (${s.owner})`}${s.shared && s.mine ? ' · partagée' : ''}`)));
    pick.addEventListener('change', () => {
      const s = list.find((x) => x.id === pick.value);
      if (s) navigate('/library', { ...s.params, view: params.view });
    });
    const saveBtn = Object.keys(criteria).length && !current ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => saveDialog() },
      icon('search', { size: 14 }), 'Enregistrer la recherche') : null;
    const removeBtn = current?.mine ? h('button', { type: 'button', class: 'btn btn-small btn-quiet',
      'aria-label': `Supprimer la recherche enregistrée ${current.name}`, onclick: async (e) => {
        if (!(await confirmDialog({ title: `Supprimer « ${current.name} » ?`, confirmLabel: 'Supprimer',
          consequences: ['Les médias ne sont pas touchés.', current.used_by.length ? `Utilisée par : ${current.used_by.join(', ')} (suppression refusée).` : 'Aucun workflow ne l’utilise.'] }))) return;
        busy(e.currentTarget, true);
        try { await api.deleteSavedSearch(current.id); announce('Recherche supprimée.'); load(); } catch (err) { formMessage(msg, 'error', err.message); }
      } }, icon('trash', { size: 14 })) : null;
    const usedBadge = current?.used_by?.length ? h('span', { class: 'badge badge-plain', title: current.used_by.join(', ') },
      icon('flow', { size: 13 }), ` déclenche ${current.used_by.length} workflow${current.used_by.length > 1 ? 's' : ''}`) : null;
    replace(bar, pick, saveBtn, usedBadge, removeBtn, msg);
  };
  const saveDialog = () => {
    const name = h('input', { type: 'text', id: 'ss-name', maxlength: '100', autocomplete: 'off' });
    const shared = h('input', { type: 'checkbox', id: 'ss-shared' });
    const out = h('div', { 'aria-live': 'polite' });
    let dialog;
    const go = async (e) => {
      if (!name.value.trim()) { markInvalid(name, 'Donnez un nom à la recherche.'); return; }
      busy(e.currentTarget, true);
      try {
        await api.createSavedSearch({ name: name.value.trim(), shared: shared.checked, params: criteria });
        dialog.close();
        announce('Recherche enregistrée.');
        load();
      } catch (err) { busy(e.currentTarget, false); if (err.status === 409) markInvalid(name, err.message); else formMessage(out, 'error', err.message); }
    };
    dialog = openDialog({ title: 'Enregistrer la recherche',
      body: h('div', {}, h('div', { class: 'field' }, h('label', { for: name.id }, 'Nom'), name),
        h('div', { class: 'field field-check' }, h('label', { for: shared.id }, shared, ' Partager avec tous les comptes')),
        h('p', { class: 'help' }, 'Chacun n’y verra que les médias qu’il peut lire. Une recherche enregistrée peut déclencher un workflow.'), out),
      actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'),
        h('button', { type: 'button', class: 'btn btn-primary', onclick: go }, 'Enregistrer')] });
    name.focus();
  };
  const load = () => api.savedSearches(signal).then(draw).catch(() => replace(bar));
  load();
  return bar;
}
