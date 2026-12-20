// Paramètres → « Hôtes d'API » : adresses que la brique de workflow « Appel d'API » peut appeler (aucune autre). Le
// secret (jeton, mot de passe) est en écriture seule : l'API ne le renvoie jamais, seul « secret enregistré » est
// affiché ; champ vide = inchangé, « Retirer le secret » = supprimé.
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';
import { conventionId } from './naming-admin.js';

export const AUTH_LABELS = { none: 'Aucune', bearer: 'Jeton (Authorization: Bearer)', header: 'Jeton dans un en-tête', basic: 'Identifiant et mot de passe' };

/** Corps envoyé à l'API : secret seulement s'il a été saisi (ou retiré). Fonction pure (testée). */
export function endpointPayload(e) {
  const out = { id: e.id, name: (e.name || '').trim(), base_url: (e.base_url || '').trim(), auth: e.auth || 'none',
    header_name: e.auth === 'header' ? (e.header_name || '').trim() || null : null,
    username: e.auth === 'basic' ? (e.username || '').trim() || null : null, verify_tls: e.verify_tls !== false };
  if (e.clearSecret) out.secret = '';
  else if (e.newSecret) out.secret = e.newSecret;
  return out;
}

export function apiEndpointsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-api-endpoints' }, 'Hôtes d’API');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-api-endpoints' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  const draw = () => {
    const rows = items.map((e, i) => {
      const f = (key, label, attrs = {}) => {
        const inp = h('input', { type: 'text', id: `ae-${key}-${i}`, value: e[key] ?? '', ...attrs, oninput: () => { e[key] = inp.value; } });
        return h('div', { class: 'field' }, h('label', { for: inp.id }, label), inp);
      };
      const auth = h('select', { id: `ae-auth-${i}`, onchange: () => { e.auth = auth.value; draw(); } },
        Object.entries(AUTH_LABELS).map(([k, l]) => h('option', { value: k, selected: k === (e.auth || 'none') }, l)));
      const secret = h('input', { type: 'password', id: `ae-secret-${i}`, autocomplete: 'new-password', value: e.newSecret || '',
        placeholder: e.secret_set ? 'secret enregistré — laisser vide pour le garder' : 'jeton ou mot de passe',
        oninput: () => { e.newSecret = secret.value; e.clearSecret = false; } });
      const tls = h('input', { type: 'checkbox', id: `ae-tls-${i}`, checked: e.verify_tls !== false, onchange: () => { e.verify_tls = tls.checked; } });
      return h('fieldset', { class: 'api-endpoint' }, h('legend', {}, e.name || 'Nouvel hôte', h('span', { class: 'muted mono' }, ` (${e.id})`)),
        f('name', 'Nom', { maxlength: '100' }),
        f('base_url', 'Adresse de base', { maxlength: '500', class: 'mono', placeholder: 'https://api.exemple.org/v1' }),
        h('div', { class: 'field' }, h('label', { for: auth.id }, 'Authentification'), auth),
        e.auth === 'header' ? f('header_name', 'Nom de l’en-tête', { maxlength: '64', placeholder: 'X-Api-Key' }) : null,
        e.auth === 'basic' ? f('username', 'Identifiant', { maxlength: '200', autocomplete: 'off' }) : null,
        e.auth && e.auth !== 'none' ? h('div', { class: 'field' }, h('label', { for: secret.id }, 'Secret'), secret,
          e.secret_set ? h('p', { class: 'help' }, 'Un secret est enregistré (jamais affiché). ',
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { e.clearSecret = true; e.newSecret = ''; e.secret_set = false; draw(); } }, 'Retirer le secret')) : null) : null,
        h('label', { class: 'checkbox' }, tls, ' Vérifier le certificat TLS'),
        h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer l’hôte ${e.name}`,
          onclick: () => { items.splice(i, 1); draw(); } }, icon('trash'), 'Retirer')));
    });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        const out = await api.saveApiEndpoints(items.map(endpointPayload));
        items = out.items.map((x) => ({ ...x }));
        formMessage(msg, 'ok', 'Hôtes d’API enregistrés.');
        announce('Hôtes d’API enregistrés.');
        draw();
      } catch (err) { formMessage(msg, 'error', `Hôtes non enregistrés : ${err.message}`); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Seules ces adresses (et ce qui se trouve sous elles) peuvent être appelées par la brique de workflow « Appel d’API ». Les secrets sont chiffrés et ne sont jamais réaffichés.'),
      rows.length ? rows : h('p', { class: 'muted' }, 'Aucun hôte : la brique « Appel d’API » ne peut rien appeler.'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: () => {
          items.push({ id: conventionId(`api ${items.length + 1}`, items.map((x) => x.id)), name: `API ${items.length + 1}`, base_url: 'https://', auth: 'none', verify_tls: true });
          draw();
          document.getElementById(`ae-name-${items.length - 1}`)?.focus();
        } }, icon('edit'), 'Ajouter un hôte'), save),
      msg);
  };
  api.apiEndpoints(signal).then((data) => { items = data.items.map((x) => ({ ...x })); draw(); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les hôtes d’API' })); });
  return card;
}
