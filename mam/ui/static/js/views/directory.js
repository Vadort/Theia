// Annuaire AD/LDAP (administrateurs) : connexion chiffrée (LDAPS ou StartTLS), compte de service (mot de passe
// enregistré chiffré, jamais réaffiché), filtre et attributs, fréquence (une fois par jour par défaut), règle des
// comptes absents, correspondance groupes de l'annuaire → groupes Theia ; test de connexion, synchronisation
// manuelle, résultat de la dernière exécution, historique et comptes absents. Contrôles faits aussi par l'API.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace,
  stateBox } from '../dom.js';
import { formatDate } from '../format.js';

export const INTERVALS = [[15, 'Toutes les 15 minutes'], [60, 'Toutes les heures'], [360, 'Toutes les 6 heures'],
  [720, 'Toutes les 12 heures'], [1440, 'Une fois par jour (par défaut)'], [10080, 'Une fois par semaine']];

export function intervalLabel(minutes) {
  const known = INTERVALS.find(([m]) => m === minutes);
  if (known) return known[1].replace(' (par défaut)', '');
  return minutes % 60 === 0 ? `Toutes les ${minutes / 60} heures` : `Toutes les ${minutes} minutes`;
}

const STATUS = {
  running: ['En cours', 'badge-info'], success: ['Réussie', 'badge-ok'], partial: ['Terminée avec des erreurs', 'badge-warn'],
  failed: ['Échec', 'badge-error'], interrupted: ['Interrompue', 'badge-warn'],
};
export const runStatusLabel = (s) => (STATUS[s] || [s])[0];

const plural = (n, one, many) => `${n} ${n > 1 ? many : one}`;

/** Résumé d'une exécution : « 3 créés, 12 mis à jour, … » (compteurs nuls omis, sauf s'il n'y a rien). */
export function runSummary(run) {
  const parts = [];
  if (run.created) parts.push(plural(run.created, 'compte créé', 'comptes créés'));
  if (run.updated) parts.push(plural(run.updated, 'mis à jour', 'mis à jour'));
  if (run.reactivated) parts.push(plural(run.reactivated, 'réactivé', 'réactivés'));
  if (run.disabled) parts.push(plural(run.disabled, 'désactivé', 'désactivés'));
  if (run.missing) parts.push(plural(run.missing, 'absent de l’annuaire', 'absents de l’annuaire'));
  if (run.memberships) parts.push(plural(run.memberships, 'appartenance aux groupes modifiée', 'appartenances aux groupes modifiées'));
  if (run.unchanged) parts.push(plural(run.unchanged, 'inchangé', 'inchangés'));
  const found = plural(run.found, 'compte lu', 'comptes lus');
  return parts.length ? `${found} : ${parts.join(', ')}.` : `${found}.`;
}

/** Contrôles immédiats côté interface (l'API refait tous les contrôles). Renvoie { champ: message }. */
export function validateLdapForm(v) {
  const errors = {};
  if (!v.host) errors.host = 'Adresse du serveur obligatoire.';
  else if (/^[a-z]+:\/\//i.test(v.host) || /:\d+$/.test(v.host) || /\s/.test(v.host)) errors.host = 'Nom DNS ou adresse IP seulement, sans « ldaps:// » ni port.';
  if (!Number.isInteger(v.port) || v.port < 1 || v.port > 65535) errors.port = 'Port entre 1 et 65535 (636 : LDAPS ; 389 : StartTLS).';
  if (!v.base_dn || !v.base_dn.includes('=')) errors.base_dn = 'Base DN, ex. « OU=Utilisateurs,DC=exemple,DC=local ».';
  if (!v.bind_dn || (!v.bind_dn.includes('=') && !v.bind_dn.includes('@'))) errors.bind_dn = 'DN ou nom principal (svc-theia@exemple.local).';
  const f = v.user_filter || '';
  let depth = 0; let ok = f.startsWith('(') && f.endsWith(')');
  for (const c of f) { if (c === '(') depth += 1; if (c === ')') depth -= 1; if (depth < 0) ok = false; }
  if (!ok || depth !== 0) errors.user_filter = 'Filtre LDAP entre parenthèses et équilibré, ex. « (objectClass=user) ».';
  if (!v.attributes.id) errors.id = 'Attribut obligatoire (objectGUID pour AD, entryUUID pour OpenLDAP).';
  if (!v.attributes.username) errors.username = 'Attribut obligatoire (sAMAccountName pour AD, uid pour OpenLDAP).';
  if (v.group_mappings.length && !v.attributes.groups) errors.groups = 'Attribut des groupes requis pour les correspondances (memberOf).';
  if (!Number.isInteger(v.missing_max_percent) || v.missing_max_percent < 1 || v.missing_max_percent > 100) errors.missing_max_percent = 'Entre 1 et 100 %.';
  if (v.enabled && !v.has_password) errors.bind_password = 'Mot de passe du compte de service requis pour activer la synchronisation.';
  v.group_mappings.forEach((m, i) => {
    if (!m.ldap_dn.includes('=')) errors[`map-dn-${i}`] = 'DN du groupe, ex. « CN=Régie,OU=Groupes,DC=exemple,DC=local ».';
    if (!m.group_id) errors[`map-group-${i}`] = 'Choisir un groupe Theia.';
  });
  return errors;
}

export async function render({ api, main, signal }) {
  const title = 'Annuaire AD/LDAP';
  replace(main, pageHeader(title), loadingState('Chargement de la configuration de l’annuaire…'));
  let data; let groups; let runs; let missing;
  const load = async () => {
    [data, groups, runs, missing] = await Promise.all([api.ldapStatus(signal), api.groups(), api.ldapRuns(signal), api.ldapMissing(signal)]);
  };
  try { await load(); } catch (err) {
    if (signal.aborted) return undefined;
    replace(main, pageHeader(title), errorState(err, { onRetry: () => render({ api, main, signal }), what: 'la configuration de l’annuaire' }));
    return undefined;
  }
  const cfg = data.config;

  // --- État et synchronisation -----------------------------------------------------------------------------------
  const statusHost = h('section', { class: 'card', 'aria-labelledby': 'h-ldap-status' });
  const syncMsg = h('div', { 'aria-live': 'polite' });
  const syncBtn = h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'ldap-sync-now' }, 'Synchroniser maintenant');
  let timer = null;
  function drawStatus() {
    const last = data.last_run;
    const active = data.running || data.requested;
    syncBtn.disabled = !data.config.enabled || !data.configured || active;
    syncBtn.title = !data.config.enabled ? 'Activer d’abord la synchronisation (et l’enregistrer).' : active ? 'Une synchronisation est déjà en cours ou demandée.' : '';
    const [label, cls] = last ? (STATUS[last.status] || [last.status, 'badge-plain']) : ['Jamais exécutée', 'badge-plain'];
    replace(statusHost,
      h('h2', { id: 'h-ldap-status' }, 'Synchronisation'),
      h('dl', { class: 'meta-list' },
        h('dt', {}, 'État'), h('dd', {}, data.config.enabled
          ? `Activée — ${intervalLabel(data.config.interval_minutes).toLowerCase()}${data.requested ? ' ; synchronisation demandée, démarrage dans les secondes qui suivent' : ''}`
          : 'Désactivée (aucune synchronisation automatique ; connexion des comptes de l’annuaire refusée)'),
        h('dt', {}, 'Dernière exécution'), h('dd', {}, last ? [formatDate(last.started_at), ' ', h('span', { class: `badge ${cls}` }, label),
          last.trigger === 'manual' ? ' (manuelle)' : ' (automatique)'] : h('span', { class: 'badge badge-plain' }, label)),
        last ? [h('dt', {}, 'Résultat'), h('dd', { id: 'ldap-last-summary' }, runSummary(last), last.message ? [h('br'), last.message] : null)] : null,
        h('dt', {}, 'Comptes synchronisés'), h('dd', {}, `${data.synced_accounts}${data.missing_accounts ? ` dont ${data.missing_accounts} absent${data.missing_accounts > 1 ? 's' : ''} de l’annuaire` : ''}`)),
      last && last.errors.length ? h('details', { class: 'errors-list' }, h('summary', {}, plural(last.errors.length, 'erreur', 'erreurs'), ' lors de la dernière exécution'),
        h('ul', {}, last.errors.map((e) => h('li', {}, e.account ? h('strong', {}, e.account, ' : ') : null, e.message)))) : null,
      data.secret_problem && data.secret_set ? stateBox({ kind: 'error', title: 'Mot de passe du compte de service illisible', message: data.secret_problem }) : null,
      data.secret_problem && !data.secret_set ? h('p', { class: 'help' }, `Chiffrement des secrets indisponible : ${data.secret_problem}.`) : null,
      h('div', { class: 'actions' }, syncBtn, h('button', { type: 'button', class: 'btn', onclick: () => refresh(true) }, 'Actualiser')),
      syncMsg);
    clearTimeout(timer);
    // Suivi pendant l'exécution, et tant qu'une exécution automatique est attendue (première après activation).
    if ((active || data.next_due) && !signal.aborted) timer = setTimeout(() => refresh(false), 4000);
  }
  async function refresh(full) {
    try {
      if (full) await load(); else { data = await api.ldapStatus(signal); if (!data.running && !data.requested) { runs = await api.ldapRuns(signal); missing = await api.ldapMissing(signal); } }
    } catch (err) { if (!signal.aborted) formMessage(syncMsg, 'error', `Actualisation impossible : ${err.message}`); return; }
    drawStatus(); drawRuns(); drawMissing();
  }
  syncBtn.addEventListener('click', async () => {
    busy(syncBtn, true, 'Demande…');
    try {
      data = await api.ldapSyncNow();
      formMessage(syncMsg, 'ok', 'Synchronisation demandée : elle démarre dans les secondes qui suivent.');
      announce('Synchronisation demandée.');
    } catch (err) { formMessage(syncMsg, 'error', `Synchronisation non lancée : ${err.message}`); }
    busy(syncBtn, false);
    drawStatus();
  });

  // --- Configuration -----------------------------------------------------------------------------------------------
  const input = (id, value, attrs = {}) => h('input', { id, value: value ?? '', autocomplete: 'off', spellcheck: 'false', ...attrs });
  const i = {
    host: input('ldap-host', cfg.host, { placeholder: 'dc1.exemple.local' }),
    port: input('ldap-port', String(cfg.port), { type: 'number', min: '1', max: '65535', inputmode: 'numeric' }),
    base_dn: input('ldap-base', cfg.base_dn, { placeholder: 'OU=Utilisateurs,DC=exemple,DC=local' }),
    bind_dn: input('ldap-bind', cfg.bind_dn, { placeholder: 'CN=svc-theia,OU=Services,DC=exemple,DC=local' }),
    bind_password: input('ldap-password', '', { type: 'password', autocomplete: 'new-password',
      placeholder: data.secret_set ? 'Enregistré — laisser vide pour le conserver' : 'Mot de passe du compte de service' }),
    ca_cert: h('textarea', { id: 'ldap-ca', rows: '5', spellcheck: 'false', placeholder: '-----BEGIN CERTIFICATE-----' }, cfg.ca_cert || ''),
    user_filter: h('textarea', { id: 'ldap-filter', rows: '2', spellcheck: 'false' }, cfg.user_filter),
    id: input('ldap-attr-id', cfg.attributes.id), username: input('ldap-attr-username', cfg.attributes.username),
    email: input('ldap-attr-email', cfg.attributes.email), groups: input('ldap-attr-groups', cfg.attributes.groups),
    enabled: h('input', { type: 'checkbox', id: 'ldap-enabled', checked: cfg.enabled }),
    interval: h('select', { id: 'ldap-interval' }, INTERVALS.map(([m, l]) => h('option', { value: String(m), selected: m === cfg.interval_minutes }, l)),
      INTERVALS.some(([m]) => m === cfg.interval_minutes) ? null : h('option', { value: String(cfg.interval_minutes), selected: true }, intervalLabel(cfg.interval_minutes))),
    missing_max_percent: input('ldap-threshold', String(cfg.missing_max_percent), { type: 'number', min: '1', max: '100', inputmode: 'numeric' }),
  };
  i.ca_cert.value = cfg.ca_cert || '';
  i.user_filter.value = cfg.user_filter;
  const enc = (value, label, help) => h('div', { class: 'radio-card' },
    h('input', { type: 'radio', name: 'ldap-encryption', id: `ldap-enc-${value}`, value, checked: cfg.encryption === value }),
    h('label', { for: `ldap-enc-${value}` }, h('strong', {}, label)), h('p', { class: 'help' }, help));
  const rule = (value, label, help) => h('div', { class: 'radio-card' },
    h('input', { type: 'radio', name: 'ldap-missing', id: `ldap-missing-${value}`, value, checked: cfg.missing_rule === value }),
    h('label', { for: `ldap-missing-${value}` }, h('strong', {}, label)), h('p', { class: 'help' }, help));
  const preset = h('select', { id: 'ldap-preset' }, Object.entries(data.presets).map(([k, p]) => h('option', { value: k }, p.label)));
  const applyPreset = h('button', { type: 'button', class: 'btn btn-small' }, 'Appliquer le modèle');
  applyPreset.addEventListener('click', () => {
    const p = data.presets[preset.value];
    i.user_filter.value = p.user_filter;
    Object.entries(p.attributes).forEach(([k, v]) => { i[k].value = v; });
    const encryption = form.querySelector('input[name=ldap-encryption]:checked').value;
    i.port.value = String(encryption === 'ldaps' ? p.port_ldaps : p.port_starttls);
    announce(`Modèle ${p.label} appliqué : filtre, attributs et port. Vérifiez puis enregistrez.`);
    formMessage(formMsg, 'ok', `Modèle ${p.label} appliqué (filtre, attributs, port) : vérifiez puis enregistrez.`);
  });

  // Correspondances de groupes
  const mapHost = h('div', { id: 'ldap-maps' });
  let maps = cfg.group_mappings.map((m) => ({ ...m }));
  function drawMaps() {
    replace(mapHost, maps.length ? h('table', { class: 'table compact' },
      h('caption', { class: 'visually-hidden' }, 'Correspondance des groupes'),
      h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Groupe de l’annuaire (DN)'), h('th', { scope: 'col' }, 'Groupe Theia'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
      h('tbody', {}, maps.map((m, n) => {
        const dn = input(`map-dn-${n}`, m.ldap_dn, { 'aria-label': `DN du groupe de l’annuaire, ligne ${n + 1}`, placeholder: 'CN=Régie,OU=Groupes,DC=exemple,DC=local' });
        dn.addEventListener('input', () => { m.ldap_dn = dn.value.trim(); });
        const sel = h('select', { id: `map-group-${n}`, 'aria-label': `Groupe Theia, ligne ${n + 1}` }, h('option', { value: '' }, 'Choisir…'),
          groups.map((g) => h('option', { value: g.id, selected: g.id === m.group_id }, g.name)));
        sel.addEventListener('change', () => { m.group_id = sel.value; });
        return h('tr', {}, h('td', {}, dn), h('td', {}, sel), h('td', {}, h('button', { type: 'button', class: 'btn btn-quiet btn-small',
          'aria-label': `Retirer la correspondance ${n + 1}`, onclick: () => { maps.splice(n, 1); drawMaps(); } }, 'Retirer')));
      }))) : h('p', { class: 'help' }, groups.length ? 'Aucune correspondance : les groupes des comptes synchronisés se gèrent à la main.'
      : 'Aucun groupe Theia : créez d’abord des groupes (Administration → Groupes) pour leur associer des groupes de l’annuaire.'),
    groups.length ? h('button', { type: 'button', class: 'btn btn-small', id: 'ldap-add-map', onclick: () => { maps.push({ ldap_dn: '', group_id: '' }); drawMaps(); mapHost.querySelector(`#map-dn-${maps.length - 1}`)?.focus(); } }, 'Ajouter une correspondance') : null);
  }
  drawMaps();

  const formMsg = h('div', { 'aria-live': 'polite' });
  const testResult = h('div', { 'aria-live': 'polite', id: 'ldap-test-result' });
  const testBtn = h('button', { type: 'button', class: 'btn requires-online', id: 'ldap-test' }, 'Tester la connexion');
  const saveBtn = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
  const forgetBtn = data.secret_set ? h('button', { type: 'button', class: 'btn btn-quiet btn-small', id: 'ldap-forget' }, 'Effacer le mot de passe enregistré') : null;
  const fld = (label, el, help) => {
    const helpEl = help ? h('p', { class: 'help', id: `${el.id}-help` }, help) : null;
    if (helpEl) el.setAttribute('aria-describedby', `${el.id}-help`);
    return h('div', { class: 'field' }, h('label', { for: el.id }, label), el, helpEl);
  };
  const form = h('form', { class: 'card', 'aria-labelledby': 'h-ldap-config', novalidate: true },
    h('h2', { id: 'h-ldap-config' }, 'Configuration'),
    h('fieldset', {}, h('legend', {}, 'Serveur'),
      h('div', { class: 'field field-inline' }, h('label', { for: preset.id }, 'Modèle'), preset, applyPreset),
      fld('Adresse du serveur', i.host, 'Nom DNS présent dans le certificat du serveur (ex. dc1.exemple.local), ou adresse IP si le certificat la contient.'),
      fld('Port', i.port),
      h('div', { role: 'radiogroup', 'aria-label': 'Chiffrement' },
        enc('ldaps', 'LDAPS', 'Connexion chiffrée dès l’ouverture (port 636).'),
        enc('starttls', 'StartTLS', 'Connexion sur le port LDAP (389) puis passage en chiffré avant toute authentification.')),
      h('p', { class: 'help' }, 'Aucune connexion en clair n’est possible ; le certificat du serveur est toujours vérifié.'),
      h('details', {}, h('summary', {}, 'Certificat de l’autorité (facultatif)'),
        fld('Certificat de l’autorité de certification (PEM)', i.ca_cert, 'À fournir si l’autorité qui a signé le certificat du serveur (souvent une autorité interne AD CS) n’est pas reconnue par le système.'))),
    h('fieldset', {}, h('legend', {}, 'Compte de service'),
      fld('Base DN', i.base_dn, 'Branche de l’annuaire où chercher les comptes.'),
      fld('Compte de service', i.bind_dn, 'Compte en lecture seule : DN ou nom principal (svc-theia@exemple.local).'),
      fld('Mot de passe', i.bind_password, data.secret_set ? 'Enregistré et chiffré ; jamais réaffiché. Saisir un nouveau mot de passe pour le remplacer.' : 'Enregistré chiffré ; jamais réaffiché.'),
      forgetBtn),
    h('fieldset', {}, h('legend', {}, 'Comptes et attributs'),
      fld('Filtre de recherche', i.user_filter, 'Comptes à synchroniser. Modèle AD : personnes actives seulement (comptes désactivés dans AD exclus).'),
      h('div', { class: 'grid-2' },
        fld('Identifiant stable', i.id, 'Clé de correspondance : objectGUID (AD), entryUUID (OpenLDAP).'),
        fld('Identifiant de connexion', i.username, 'sAMAccountName (AD), uid (OpenLDAP) ; enregistré en minuscules.'),
        fld('E-mail', i.email, 'mail ; facultatif.'),
        fld('Groupes', i.groups, 'memberOf : nécessaire aux correspondances de groupes (appartenance directe).'))),
    h('fieldset', {}, h('legend', {}, 'Correspondance des groupes'),
      h('p', { class: 'help' }, 'Les membres d’un groupe de l’annuaire rejoignent le groupe Theia associé (et ses droits par dossier). Les ajouts faits à la main dans Theia ne sont jamais retirés.'),
      mapHost),
    h('fieldset', {}, h('legend', {}, 'Planification et comptes absents'),
      h('div', { class: 'field field-check' }, i.enabled, h('label', { for: i.enabled.id }, 'Activer la synchronisation et la connexion des comptes de l’annuaire')),
      fld('Fréquence', i.interval),
      h('div', { role: 'radiogroup', 'aria-label': 'Comptes absents de l’annuaire' },
        rule('flag', 'Signaler (par défaut)', 'Le compte reste actif ; il est marqué « absent de l’annuaire » ici et dans Utilisateurs.'),
        rule('disable', 'Désactiver', 'Le compte est désactivé et ses sessions fermées ; il est réactivé s’il réapparaît. Jamais supprimé.')),
      fld('Seuil de protection (%)', i.missing_max_percent, 'Si plus de ce pourcentage de comptes disparaît d’un coup (base DN ou filtre modifiés par erreur), aucun n’est désactivé.'),
      h('p', { class: 'help' }, 'Les comptes locaux (dont les administrateurs locaux) ne sont jamais modifiés ni désactivés par la synchronisation.')),
    formMsg, testResult,
    h('div', { class: 'actions' }, testBtn, saveBtn));

  const values = () => ({
    enabled: i.enabled.checked, host: i.host.value.trim(), port: Number(i.port.value),
    encryption: form.querySelector('input[name=ldap-encryption]:checked').value, ca_cert: i.ca_cert.value.trim(),
    base_dn: i.base_dn.value.trim(), bind_dn: i.bind_dn.value.trim(), user_filter: i.user_filter.value.trim(),
    attributes: { id: i.id.value.trim(), username: i.username.value.trim(), email: i.email.value.trim(), groups: i.groups.value.trim() },
    interval_minutes: Number(i.interval.value), missing_rule: form.querySelector('input[name=ldap-missing]:checked').value,
    missing_max_percent: Number(i.missing_max_percent.value), group_mappings: maps.map((m) => ({ ldap_dn: m.ldap_dn.trim(), group_id: m.group_id })),
  });
  const clearErrors = () => {
    form.querySelectorAll('[aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));
    form.querySelectorAll('.field-error').forEach((el) => el.remove());
  };
  const showErrors = (errors) => {
    let first = null;
    for (const [k, msg] of Object.entries(errors)) {
      const el = i[k] || form.querySelector(`#${k}`) || (k === 'encryption' ? form.querySelector('#ldap-enc-ldaps') : null);
      if (el) { markInvalid(el, msg); first = first || el; }
    }
    first?.focus();
    return first;
  };
  const payload = (v) => {
    const body = { ...v };
    if (i.bind_password.value) body.bind_password = i.bind_password.value;
    return body;
  };
  testBtn.addEventListener('click', async () => {
    clearErrors();
    const v = values();
    const errors = validateLdapForm({ ...v, enabled: false, has_password: true });
    if (Object.keys(errors).length) { showErrors(errors); formMessage(formMsg, 'error', 'Corrigez les champs signalés avant le test.'); return; }
    busy(testBtn, true, 'Test en cours…');
    replace(testResult, h('p', { class: 'help' }, 'Connexion à l’annuaire, vérification du certificat, du compte de service et de la recherche…'));
    try {
      const r = await api.ldapTest(payload(v));
      replace(testResult, h('div', { class: `form-msg form-msg-${r.ok ? 'ok' : 'error'}`, role: r.ok ? 'status' : 'alert' },
        h('p', {}, h('strong', {}, r.ok ? 'Connexion réussie.' : 'La connexion a échoué.')),
        h('ul', { class: 'check-list' }, r.steps.map((s) => h('li', { class: s.ok ? 'ok' : 'ko' }, h('span', { 'aria-hidden': 'true' }, s.ok ? '✓ ' : '✗ '), h('span', { class: 'visually-hidden' }, s.ok ? 'Réussi : ' : 'Échec : '), s.detail))),
        r.sample.length ? [h('p', {}, 'Aperçu des comptes trouvés :'), h('ul', {}, r.sample.map((u) => h('li', {}, u.username || '(sans identifiant)', u.email ? ` — ${u.email}` : '', ` — ${plural(u.groups, 'groupe', 'groupes')}`)))] : null));
      announce(r.ok ? 'Test de connexion réussi.' : `Test de connexion en échec : ${r.steps.find((s) => !s.ok)?.detail || ''}`);
    } catch (err) {
      if (err.fields) showErrors(err.fields);
      replace(testResult, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Test impossible : ${err.message}`));
    }
    busy(testBtn, false);
  });
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearErrors();
    const v = values();
    const errors = validateLdapForm({ ...v, has_password: data.secret_set || Boolean(i.bind_password.value) });
    if (Object.keys(errors).length) { showErrors(errors); formMessage(formMsg, 'error', 'Configuration non enregistrée : corrigez les champs signalés.'); return; }
    busy(saveBtn, true, 'Enregistrement…');
    try {
      data = await api.saveLdap(payload(v));
      i.bind_password.value = '';
      i.bind_password.placeholder = data.secret_set ? 'Enregistré — laisser vide pour le conserver' : 'Mot de passe du compte de service';
      const text = data.config.enabled ? `Configuration enregistrée. Synchronisation activée (${intervalLabel(data.config.interval_minutes).toLowerCase()}).`
        : 'Configuration enregistrée. Synchronisation désactivée.';
      formMessage(formMsg, 'ok', text);
      announce(text);
      drawStatus();
    } catch (err) {
      if (err.fields) showErrors(err.fields);
      formMessage(formMsg, 'error', `Configuration non enregistrée : ${err.message}`);
    }
    busy(saveBtn, false);
  });
  forgetBtn?.addEventListener('click', async () => {
    const ok = await confirmDialog({ title: 'Effacer le mot de passe du compte de service ?', confirmLabel: 'Effacer et désactiver',
      message: 'La synchronisation sera désactivée et les comptes de l’annuaire ne pourront plus se connecter tant qu’un mot de passe n’est pas saisi et la synchronisation réactivée.',
      consequences: ['Les comptes déjà synchronisés sont conservés.', 'Les comptes locaux ne sont pas concernés.'] });
    if (!ok) return;
    try { await api.forgetLdapSecret(); await render({ api, main, signal }); announce('Mot de passe effacé ; synchronisation désactivée.'); } catch (err) { formMessage(formMsg, 'error', `Mot de passe non effacé : ${err.message}`); }
  });

  // --- Historique et comptes absents -----------------------------------------------------------------------------
  const runsHost = h('section', { class: 'card', 'aria-labelledby': 'h-ldap-runs' });
  function runRow(r) {
    const badge = h('span', { class: `badge ${(STATUS[r.status] || [0, 'badge-plain'])[1]}` }, runStatusLabel(r.status));
    const errs = r.errors.length ? h('details', {}, h('summary', {}, plural(r.errors.length, 'erreur', 'erreurs')),
      h('ul', {}, r.errors.map((e) => h('li', {}, e.account ? `${e.account} : ` : '', e.message)))) : null;
    return h('tr', {}, h('td', {}, formatDate(r.started_at)), h('td', {}, r.trigger === 'manual' ? 'Manuel' : 'Automatique'),
      h('td', {}, badge), h('td', {}, runSummary(r), r.message ? [h('br'), h('span', { class: 'help' }, r.message)] : null, errs));
  }
  function drawRuns() {
    const table = h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
      h('thead', {}, h('tr', {}, ['Début', 'Déclenchement', 'Résultat', 'Détail'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, runs.map(runRow))));
    replace(runsHost, h('h2', { id: 'h-ldap-runs' }, 'Historique'), runs.length ? table
      : stateBox({ kind: 'empty', title: 'Aucune synchronisation', message: 'Enregistrez puis activez la configuration : la première synchronisation démarre dans la minute.' }));
  }
  const missingHost = h('section', { class: 'card', 'aria-labelledby': 'h-ldap-missing' });
  function drawMissing() {
    replace(missingHost, h('h2', { id: 'h-ldap-missing' }, 'Comptes absents de l’annuaire'),
      missing.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['Identifiant', 'E-mail', 'État', 'Absent depuis'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, missing.map((u) => h('tr', {}, h('td', {}, h('a', { href: `#/admin/users?q=${encodeURIComponent(u.username)}` }, u.username)), h('td', {}, u.email || '—'),
          h('td', {}, u.is_active ? (u.is_admin ? 'Actif (administrateur : jamais désactivé automatiquement)' : 'Actif') : (u.ldap_disabled ? 'Désactivé par la synchronisation' : 'Désactivé')),
          h('td', {}, formatDate(u.ldap_missing_since)))))))
        : h('p', { class: 'help' }, 'Aucun : tous les comptes synchronisés étaient présents lors de la dernière synchronisation complète.'));
  }
  drawStatus(); drawRuns(); drawMissing();
  replace(main, pageHeader(title), h('p', { class: 'help' }, 'Comptes créés et mis à jour depuis Active Directory ou un annuaire LDAP ; ils se connectent avec leur mot de passe de l’annuaire. Aucun compte n’est supprimé automatiquement.'),
    statusHost, form, missingHost, runsHost);
  return () => clearTimeout(timer);
}
