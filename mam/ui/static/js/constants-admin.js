// Paramètres → « Variables » : valeurs fixes réutilisables dans toutes les briques de workflow, {const.<nom>}
// (client, chemin de livraison…). Changer une valeur s'applique aux étapes suivantes, sans retoucher les workflows.
// Pas de secret : les valeurs sont visibles des gestionnaires des workflows et dans l'historique des jobs.
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';

/** Nom de variable proposé à partir d'un libellé (minuscules, chiffres, _), unique. Fonction pure (testée). */
export function constantName(label, taken = []) {
  let base = String(label || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 36);
  if (!base) base = 'variable';
  else if (!/^[a-z]/.test(base)) base = `v_${base}`;
  let name = base;
  for (let i = 2; taken.includes(name); i += 1) name = `${base}_${i}`;
  return name;
}

export function constantsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-constants' }, 'Variables');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-constants' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  const draw = () => {
    const rows = items.map((c, i) => {
      const name = h('input', { type: 'text', id: `cst-name-${i}`, value: c.name, class: 'mono', maxlength: '40', pattern: '[a-z][a-z0-9_]*',
        readonly: c.used_by?.length ? true : null, oninput: () => { c.name = name.value; use.textContent = `{const.${c.name}}`; } });
      const value = h('textarea', { id: `cst-value-${i}`, rows: '1', maxlength: '2000', oninput: () => { c.value = value.value; } }, c.value || '');
      const desc = h('input', { type: 'text', id: `cst-desc-${i}`, value: c.description || '', maxlength: '300', oninput: () => { c.description = desc.value; } });
      const use = h('code', {}, `{const.${c.name}}`);
      return h('tr', {},
        h('td', {}, h('label', { class: 'visually-hidden', for: name.id }, 'Nom'), name, h('div', { class: 'help' }, use)),
        h('td', {}, h('label', { class: 'visually-hidden', for: value.id }, 'Valeur'), value),
        h('td', {}, h('label', { class: 'visually-hidden', for: desc.id }, 'Description'), desc),
        h('td', { class: 'muted' }, c.used_by?.length ? c.used_by.join(', ') : '—'),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small btn-quiet', disabled: c.used_by?.length ? true : null,
          title: c.used_by?.length ? 'Employée par un workflow' : null, 'aria-label': `Retirer la variable ${c.name}`,
          onclick: () => { items.splice(i, 1); draw(); } }, icon('trash'))));
    });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        const out = await api.saveWorkflowConstants(items.map((c) => ({ name: (c.name || '').trim(), value: c.value || '', description: (c.description || '').trim() || null })));
        items = out.items.map((x) => ({ ...x }));
        formMessage(msg, 'ok', 'Variables enregistrées.');
        announce('Variables enregistrées.');
        draw();
      } catch (err) { formMessage(msg, 'error', `Variables non enregistrées : ${err.message}`); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Valeurs fixes réutilisables dans toutes les briques de workflow (messages, chemins, noms de fichier, appels d’API, conditions…) : écrivez {const.nom}. Une nouvelle valeur s’applique aux étapes suivantes de tous les workflows. Pas de mot de passe ni de jeton ici : ils vont dans les hôtes d’API et les destinations, chiffrés.'),
      rows.length ? h('table', { class: 'table' }, h('thead', {}, h('tr', {}, ['Nom', 'Valeur', 'Description', 'Employée par', ''].map((x) => h('th', { scope: 'col' }, x)))), h('tbody', {}, rows))
        : h('p', { class: 'muted' }, 'Aucune variable.'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: () => {
          items.push({ name: constantName(`variable ${items.length + 1}`, items.map((x) => x.name)), value: '', description: '', used_by: [] });
          draw();
          document.getElementById(`cst-name-${items.length - 1}`)?.focus();
        } }, icon('edit'), 'Ajouter une variable'), save),
      msg);
  };
  api.workflowConstants(signal).then((data) => { items = data.items.map((x) => ({ ...x })); draw(); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les variables' })); });
  return card;
}
