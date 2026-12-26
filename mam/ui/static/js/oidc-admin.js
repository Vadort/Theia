// Paramètres → « Compte d'entreprise » : connexion par un fournisseur OpenID Connect (mam/oidc.py).
import { announce, busy, errorState, field, formMessage, h, loadingState, markInvalid, replace } from './dom.js';

export function oidcCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-oidc' }, 'Compte d’entreprise (OpenID Connect)');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-oidc' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let groups = [];

  const draw = (data) => {
    const c = data.config;
    const maps = c.group_mappings.map((m) => ({ ...m }));
    const inputs = {};
    const text = (key, label, help = null, extra = {}) => {
      inputs[key] = h('input', { type: 'text', id: `oidc-${key}`, value: c[key], autocapitalize: 'none', spellcheck: 'false', ...extra });
      return field({ label, input: inputs[key], help });
    };
    const check = (key, label, help) => {
      inputs[key] = h('input', { type: 'checkbox', id: `oidc-${key}`, checked: c[key] ? true : null, 'aria-describedby': `oidc-${key}-help` });
      return [h('div', { class: 'field field-check' }, inputs[key], h('label', { for: `oidc-${key}` }, label)), h('p', { class: 'help', id: `oidc-${key}-help` }, help)];
    };
    inputs.client_secret = h('input', { type: 'password', id: 'oidc-client_secret', autocomplete: 'new-password', placeholder: data.secret_set ? 'Enregistré' : null });
    inputs.ca_cert = h('textarea', { id: 'oidc-ca_cert', rows: '4', spellcheck: 'false', placeholder: '-----BEGIN CERTIFICATE-----' }, c.ca_cert);
    const list = h('div', {});
    const drawMaps = () => replace(list, maps.map((m, i) => {
      const value = h('input', { type: 'text', value: m.value, 'aria-label': 'Groupe chez le fournisseur', placeholder: 'Groupe chez le fournisseur', oninput: () => { m.value = value.value; } });
      const group = h('select', { 'aria-label': 'Groupe Theia', onchange: () => { m.group_id = group.value; } }, groups.map((g) => h('option', { value: g.id, selected: g.id === m.group_id, translate: 'no' }, g.name)));
      return h('div', { class: 'oidc-map' }, value, group, h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => { maps.splice(i, 1); drawMaps(); } }, 'Retirer'));
    }));
    drawMaps();
    const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
    const form = h('form', { novalidate: true },
      check('enabled', 'Activer la connexion d’entreprise', 'Un bouton s’ajoute à la page de connexion. Le mot de passe Theia reste possible : gardez un administrateur local.'),
      text('label', 'Texte du bouton', null, { placeholder: 'Compte d’entreprise', maxlength: '60' }),
      text('issuer', 'Adresse du fournisseur (issuer)', 'En HTTPS. Vérifiée au moment d’activer.', { type: 'url', placeholder: 'https://connexion.exemple.fr/realms/theia' }),
      text('client_id', 'Identifiant du client (client ID)'),
      field({ label: 'Secret du client', input: inputs.client_secret, help: 'Chiffré, jamais réaffiché. Laissez vide pour garder celui qui est enregistré.' }),
      h('div', { class: 'field' }, h('label', { for: 'oidc-redirect' }, 'Adresse de retour à déclarer chez le fournisseur'),
        h('input', { type: 'text', id: 'oidc-redirect', readonly: true, value: data.redirect_uri, onfocus: (e) => e.target.select() })),
      check('auto_create', 'Créer le compte à la première connexion', 'Sans aucun droit : à donner ensuite, ou par les groupes ci-dessous. Sinon, seuls les comptes déjà rattachés peuvent entrer.'),
      check('link_existing', 'Rattacher les comptes existants de même identifiant', 'Pour des comptes déjà créés à la main ou par l’annuaire. Seulement si personne ne choisit lui-même son identifiant chez le fournisseur. Jamais pour un administrateur.'),
      h('fieldset', {}, h('legend', {}, 'Groupes'), h('p', { class: 'help' }, 'Un groupe du fournisseur donne un groupe Theia, revu à chaque connexion. Les ajouts faits à la main sont conservés.'), list,
        h('button', { type: 'button', class: 'btn', disabled: !groups.length, onclick: () => { maps.push({ value: '', group_id: groups[0].id }); drawMaps(); list.querySelector('.oidc-map:last-child input')?.focus(); } }, 'Ajouter une correspondance')),
      h('details', { class: 'stat-details' }, h('summary', {}, 'Réglages avancés'),
        text('scopes', 'Informations demandées (scopes)'), text('username_claim', 'Champ de l’identifiant', 'preferred_username le plus souvent ; email chez Google.'), text('groups_claim', 'Champ des groupes'),
        field({ label: 'Certificat de l’autorité (PEM)', input: inputs.ca_cert, help: 'Seulement si le fournisseur utilise un certificat interne.' })),
      h('div', { class: 'actions' }, save), msg);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const body = { group_mappings: maps.filter((m) => m.value.trim()).map((m) => ({ value: m.value.trim(), group_id: m.group_id })), client_secret: inputs.client_secret.value || null };
      for (const [k, i] of Object.entries(inputs)) if (k !== 'client_secret') body[k] = i.type === 'checkbox' ? i.checked : i.value.trim();
      busy(save, true, 'Vérification…');
      try {
        draw(await api.saveOidcSettings(body));
        const done = body.enabled ? 'Réglages enregistrés : le bouton est sur la page de connexion.' : 'Réglages enregistrés.';
        formMessage(msg, 'ok', done);
        announce(done);
      } catch (err) {
        busy(save, false);
        const bad = Object.keys(err.fields || {}).find((k) => inputs[k]);
        if (bad) { markInvalid(inputs[bad], err.fields[bad]); inputs[bad].focus(); formMessage(msg, null, ''); } else formMessage(msg, 'error', err.message);
      }
    });
    replace(card, title(), h('p', { class: 'help' }, 'Les personnes se connectent avec le compte de l’entreprise : Keycloak, Authentik, Microsoft Entra ID, Google Workspace… Leur double authentification est celle du fournisseur.'),
      data.problem ? h('p', { class: 'notice notice-warn' }, data.problem) : null, form);
  };
  Promise.all([api.oidcSettings(signal), api.groups()]).then(([d, g]) => { groups = g; draw(d); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les réglages de la connexion d’entreprise' })); });
  return card;
}
