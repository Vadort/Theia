// Annuaire AD/LDAP (administrateurs) : connexion chiffrée (LDAPS ou StartTLS), compte de service (mot de passe
// enregistré chiffré, jamais réaffiché), filtre et attributs, fréquence (une fois par jour par défaut), règle des
// comptes absents, correspondance groupes de l'annuaire → groupes Theia ; test de connexion, synchronisation
// manuelle, résultat de la dernière exécution, historique et comptes absents. Contrôles faits aussi par l'API.
import { announce, busy, confirmDialog, errorState, formMessage, h, hint, loadingState, markInvalid, pageHeader, replace,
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

// --- Aide au paramétrage (logique sans DOM, testée dans tests/ui) ---------------------------------------------------

export const DEFAULT_PORT = { ldaps: 636, starttls: 389 };

/** Base DN proposée à partir du nom du serveur : dc1.exemple.local → DC=exemple,DC=local (null si impossible). */
export function baseDnFromHost(host) {
  const parts = String(host || '').trim().toLowerCase().split('.').filter(Boolean);
  if (parts.length < 3 || parts.some((p) => !/^[a-z0-9-]+$/.test(p)) || /^\d+$/.test(parts[parts.length - 1])) return null;
  return parts.slice(1).map((p) => `DC=${p}`).join(',');
}

/** Type d'annuaire : celui enregistré, sinon déduit des attributs (configurations antérieures), sinon « » (à choisir). */
export function detectType(cfg) {
  if (cfg.directory_type) return cfg.directory_type;
  const id = (cfg.attributes?.id || '').toLowerCase();
  if (!cfg.host) return '';
  if (id === 'objectguid') return 'ad';
  if (id === 'entryuuid') return 'openldap';
  return 'custom';
}

/** Étapes de paramétrage et leur état (ok, todo). */
export function setupSteps(v, { hasPassword, tested }) {
  return [
    { key: 'server', label: 'Connexion au serveur', ok: Boolean(v.host) },
    { key: 'auth', label: 'Authentification', ok: Boolean(v.bind_dn) && hasPassword },
    { key: 'search', label: 'Recherche des utilisateurs', ok: Boolean(v.directory_type && v.base_dn && v.user_filter && v.attributes.id && v.attributes.username) },
    { key: 'test', label: 'Test de connexion réussi', ok: Boolean(tested) },
    { key: 'enable', label: 'Synchronisation activée', ok: Boolean(v.enabled) },
  ];
}

/** Que faire après l'échec d'une étape du test (texte du serveur dans `detail`). */
export function testAdvice(step, detail = '') {
  const d = detail.toLowerCase();
  switch (step) {
    case 'secret': return 'Saisissez le mot de passe du compte de service (section 2).';
    case 'connect':
      if (d.includes('dns') || d.includes('introuvable')) return 'Vérifiez l’orthographe du nom du serveur, ou utilisez son adresse IP (si elle figure dans le certificat).';
      return 'Vérifiez l’adresse et le port, et que le pare-feu laisse le serveur Theia joindre le contrôleur de domaine (636 pour LDAPS, 389 pour StartTLS).';
    case 'tls':
      if (d.includes('ne correspond pas au nom')) return 'Saisissez le nom DNS exact figurant dans le certificat du serveur (souvent dc1.exemple.local), plutôt que son adresse IP.';
      if (d.includes('certificat')) return 'Collez le certificat de l’autorité interne (section 1, « Options avancées ») ; votre équipe système peut l’exporter depuis l’autorité AD CS.';
      return 'Vérifiez le couple chiffrement / port : LDAPS sur 636, StartTLS sur 389.';
    case 'bind': return 'Vérifiez le compte de service (nom principal svc-theia@exemple.local, ou DN complet) et son mot de passe ; il ne doit être ni verrouillé ni expiré.';
    case 'search':
      if (d.includes('introuvable')) return 'Vérifiez la base DN (section 3) : par exemple DC=exemple,DC=local pour le domaine exemple.local.';
      if (d.includes('aucun compte')) return 'Élargissez la base DN (le domaine entier, ex. DC=exemple,DC=local), ou vérifiez le type d’annuaire et le filtre (options avancées).';
      if (d.includes('filtre')) return 'Corrigez le filtre (section 3, « Options avancées »), ou rechoisissez le type d’annuaire pour retrouver le filtre conseillé.';
      return 'Vérifiez la base DN et les droits de lecture du compte de service.';
    case 'attributes': return 'Le type d’annuaire choisi ne correspond peut-être pas : essayez l’autre type, ou ajustez les attributs (section 3, « Options avancées »).';
    default: return null;
  }
}

const SYNC_FIELDS = ['host', 'port', 'encryption', 'ca_cert', 'base_dn', 'bind_dn', 'user_filter', 'attributes', 'group_mappings', 'missing_rule', 'missing_max_percent'];

/** Ce qu'il reste à faire après un enregistrement : rien, activer, ou synchroniser pour appliquer les changements. */
export function nextAction(before, after, { passwordChanged = false } = {}) {
  if (!after.enabled) return { kind: 'enable', text: 'Synchronisation désactivée : cochez « Activer la synchronisation » (section 5) puis enregistrez pour importer les comptes.' };
  if (!before.enabled) return { kind: 'wait', text: 'Synchronisation activée : la première démarre dans la minute (ou « Synchroniser maintenant »).' };
  const changed = passwordChanged || SYNC_FIELDS.some((k) => JSON.stringify(before[k]) !== JSON.stringify(after[k]));
  if (changed) return { kind: 'sync', text: 'Ces changements s’appliqueront à la prochaine synchronisation : « Synchroniser maintenant » pour les appliquer tout de suite.' };
  return { kind: 'none', text: 'Aucune action supplémentaire nécessaire.' };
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

  // --- Configuration : 5 thèmes, champs obligatoires marqués, options avancées repliées --------------------------
  const isNew = !data.configured;
  let dtype = detectType(cfg);
  // Nouvelle configuration : filtre et attributs vides tant que le type d'annuaire n'est pas choisi (pas de valeurs
  // Active Directory appliquées par erreur à un autre annuaire) ; port vide = port par défaut du chiffrement.
  const start = isNew && !cfg.directory_type ? { ...cfg, user_filter: '', attributes: { id: '', username: '', email: '', groups: '' } } : cfg;
  const input = (id, value, attrs = {}) => h('input', { id, value: value ?? '', autocomplete: 'off', spellcheck: 'false', ...attrs });
  const i = {
    host: input('ldap-host', start.host, { placeholder: 'dc1.exemple.local', required: true }),
    port: input('ldap-port', isNew ? '' : String(start.port), { type: 'number', min: '1', max: '65535', inputmode: 'numeric',
      placeholder: String(DEFAULT_PORT[start.encryption] || 636) }),
    base_dn: input('ldap-base', start.base_dn, { placeholder: 'DC=exemple,DC=local', required: true }),
    bind_dn: input('ldap-bind', start.bind_dn, { placeholder: 'svc-theia@exemple.local', required: true }),
    bind_password: input('ldap-password', '', { type: 'password', autocomplete: 'new-password',
      placeholder: data.secret_set ? 'Enregistré — laisser vide pour le conserver' : 'Mot de passe du compte de service' }),
    ca_cert: h('textarea', { id: 'ldap-ca', rows: '5', spellcheck: 'false', placeholder: '-----BEGIN CERTIFICATE-----\n…\n-----END CERTIFICATE-----' }),
    user_filter: h('textarea', { id: 'ldap-filter', rows: '2', spellcheck: 'false' }),
    id: input('ldap-attr-id', start.attributes.id), username: input('ldap-attr-username', start.attributes.username),
    email: input('ldap-attr-email', start.attributes.email), groups: input('ldap-attr-groups', start.attributes.groups),
    enabled: h('input', { type: 'checkbox', id: 'ldap-enabled', checked: start.enabled }),
    interval: h('select', { id: 'ldap-interval' }, INTERVALS.map(([m, l]) => h('option', { value: String(m), selected: m === start.interval_minutes }, l)),
      INTERVALS.some(([m]) => m === start.interval_minutes) ? null : h('option', { value: String(start.interval_minutes), selected: true }, intervalLabel(start.interval_minutes))),
    missing_max_percent: input('ldap-threshold', String(start.missing_max_percent), { type: 'number', min: '1', max: '100', inputmode: 'numeric' }),
  };
  i.ca_cert.value = start.ca_cert || '';
  i.user_filter.value = start.user_filter || '';
  const radio = (name, value, checked, label, help) => {
    const id = `${name === 'ldap-encryption' ? 'ldap-enc' : name}-${value}`;     // identifiants stables (tests, liens)
    return h('div', { class: 'radio-card' }, h('input', { type: 'radio', name, id, value, checked }),
      h('label', { for: id }, h('strong', {}, label)), help ? h('p', { class: 'help' }, help) : null);
  };
  const req = () => [h('span', { class: 'req', 'aria-hidden': 'true' }, ' *'), h('span', { class: 'visually-hidden' }, ' (obligatoire)')];
  const fld = (label, el, help, { required = false, extra = null } = {}) => {
    const helpEl = help ? h('p', { class: 'help', id: `${el.id}-help` }, help) : null;
    if (helpEl) el.setAttribute('aria-describedby', `${el.id}-help`);
    if (required) el.setAttribute('aria-required', 'true');
    return h('div', { class: 'field' }, h('label', { for: el.id }, label, required ? req() : null), el, extra, helpEl);
  };
  const typeSel = h('select', { id: 'ldap-preset', 'aria-required': 'true', 'aria-describedby': 'ldap-preset-help' },
    h('option', { value: '', selected: !dtype, disabled: true }, 'Choisir…'),
    Object.entries(data.presets).map(([k, p]) => h('option', { value: k, selected: dtype === k }, p.label)),
    h('option', { value: 'custom', selected: dtype === 'custom' }, 'Autre annuaire LDAP (réglages manuels)'));
  const advSearch = h('details', { class: 'advanced', open: dtype === 'custom' }, h('summary', {}, 'Options avancées : filtre et attributs'));
  typeSel.addEventListener('change', () => {
    dtype = typeSel.value;
    const p = data.presets[dtype];
    if (p) {                                         // valeurs conseillées pour ce type (modifiables ensuite)
      i.user_filter.value = p.user_filter;
      Object.entries(p.attributes).forEach(([k, v]) => { i[k].value = v; });
      announce(`${p.label} : filtre et attributs conseillés appliqués.`);
    } else { advSearch.open = true; }
    markDirty();
  });
  const encValue = () => form.querySelector('input[name=ldap-encryption]:checked').value;
  const baseBtn = h('button', { type: 'button', class: 'btn btn-quiet btn-small', id: 'ldap-base-guess' }, 'Proposer à partir du nom du serveur');
  baseBtn.addEventListener('click', () => {
    const guess = baseDnFromHost(i.host.value);
    if (!guess) { formMessage(formMsg, 'error', 'Saisissez d’abord le nom complet du serveur (ex. dc1.exemple.local).'); i.host.focus(); return; }
    i.base_dn.value = guess; markDirty(); i.base_dn.focus();
    announce(`Base DN proposée : ${guess}. Vérifiez-la.`);
  });

  // Groupes
  const mapHost = h('div', { id: 'ldap-maps' });
  let maps = cfg.group_mappings.map((m) => ({ ...m }));
  function drawMaps() {
    replace(mapHost, maps.length ? h('table', { class: 'table compact' },
      h('caption', { class: 'visually-hidden' }, 'Correspondance des groupes'),
      h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Groupe de l’annuaire (DN)'), h('th', { scope: 'col' }, 'Groupe Theia'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
      h('tbody', {}, maps.map((m, n) => {
        const dn = input(`map-dn-${n}`, m.ldap_dn, { 'aria-label': `DN du groupe de l’annuaire, ligne ${n + 1}`, placeholder: 'CN=Régie,OU=Groupes,DC=exemple,DC=local' });
        dn.addEventListener('input', () => { m.ldap_dn = dn.value.trim(); markDirty(); });
        const sel = h('select', { id: `map-group-${n}`, 'aria-label': `Groupe Theia, ligne ${n + 1}` }, h('option', { value: '' }, 'Choisir…'),
          groups.map((g) => h('option', { value: g.id, selected: g.id === m.group_id }, g.name)));
        sel.addEventListener('change', () => { m.group_id = sel.value; markDirty(); });
        return h('tr', {}, h('td', {}, dn), h('td', {}, sel), h('td', {}, h('button', { type: 'button', class: 'btn btn-quiet btn-small',
          'aria-label': `Retirer la correspondance ${n + 1}`, onclick: () => { maps.splice(n, 1); drawMaps(); markDirty(); } }, 'Retirer')));
      }))) : h('p', { class: 'help' }, groups.length ? 'Aucune correspondance (facultatif) : les groupes des comptes synchronisés se gèrent alors à la main dans Theia.'
      : 'Aucun groupe Theia : créez d’abord des groupes (Administration → Groupes) pour leur associer des groupes de l’annuaire.'),
    groups.length ? h('button', { type: 'button', class: 'btn btn-small', id: 'ldap-add-map', onclick: () => { maps.push({ ldap_dn: '', group_id: '' }); drawMaps(); mapHost.querySelector(`#map-dn-${maps.length - 1}`)?.focus(); } }, 'Ajouter une correspondance') : null);
  }
  drawMaps();

  const formMsg = h('div', { 'aria-live': 'polite' });
  const nextHost = h('div', { 'aria-live': 'polite', id: 'ldap-next' });
  const testResult = h('div', { 'aria-live': 'polite', id: 'ldap-test-result' });
  const stepsHost = h('ol', { class: 'steps', id: 'ldap-steps', 'aria-label': 'Étapes du paramétrage' });
  const dirtyNote = h('span', { class: 'help', id: 'ldap-dirty', hidden: true, role: 'status' }, 'Modifications non enregistrées');
  const testBtn = h('button', { type: 'button', class: 'btn requires-online', id: 'ldap-test' }, 'Tester la connexion');
  const saveBtn = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
  const forgetBtn = data.secret_set ? h('button', { type: 'button', class: 'btn btn-quiet btn-small', id: 'ldap-forget' }, 'Effacer le mot de passe enregistré') : null;
  let testedWith = null;                              // valeurs du dernier test réussi
  const section = (n, title, intro, ...children) => h('fieldset', { class: 'ldap-section' },
    h('legend', {}, h('span', { class: 'step-num', 'aria-hidden': 'true' }, `${n}`), ` ${title}`), intro ? h('p', { class: 'help' }, intro) : null, ...children);
  const form = h('form', { class: 'card', 'aria-labelledby': 'h-ldap-config', novalidate: true },
    h('h2', { id: 'h-ldap-config' }, 'Configuration', hint('Renseignez les sections dans l’ordre, testez la connexion, puis activez la synchronisation. Les mots de passe ne sont jamais réaffichés ni journalisés.')),
    h('p', { class: 'help' }, h('span', { class: 'req', 'aria-hidden': 'true' }, '*'), ' obligatoire'),
    stepsHost,
    section(1, 'Connexion au serveur', 'Le contrôleur de domaine (ou serveur LDAP) que Theia interroge. La connexion est toujours chiffrée et le certificat vérifié.',
      fld('Nom du serveur', i.host, 'Nom DNS complet, tel qu’il figure dans le certificat du serveur. Exemple : dc1.exemple.local.', { required: true }),
      h('div', { role: 'radiogroup', 'aria-label': 'Chiffrement' },
        radio('ldap-encryption', 'ldaps', start.encryption === 'ldaps', 'LDAPS (conseillé)', 'Chiffré dès l’ouverture de la connexion. Port par défaut : 636.'),
        radio('ldap-encryption', 'starttls', start.encryption === 'starttls', 'StartTLS', 'Connexion sur le port LDAP puis passage en chiffré. Port par défaut : 389.')),
      fld('Port', i.port, 'Laisser vide pour le port par défaut du chiffrement choisi.'),
      h('details', { class: 'advanced' }, h('summary', {}, 'Options avancées : certificat de l’autorité'),
        fld('Certificat de l’autorité (PEM)', i.ca_cert, 'Seulement si le test signale un certificat refusé : collez le certificat de l’autorité interne (AD CS) qui a signé celui du serveur.'))),
    section(2, 'Authentification', 'Un compte de service en lecture seule, dédié à Theia, qui lit les comptes de l’annuaire.',
      fld('Compte de service', i.bind_dn, 'Nom principal (svc-theia@exemple.local) ou DN complet (CN=svc-theia,OU=Services,DC=exemple,DC=local).', { required: true }),
      fld('Mot de passe', i.bind_password, data.secret_set ? 'Enregistré et chiffré, jamais réaffiché. Saisir un nouveau mot de passe seulement pour le remplacer.'
        : 'Enregistré chiffré sur le serveur, jamais réaffiché ni journalisé.', { required: !data.secret_set }),
      forgetBtn),
    section(3, 'Recherche des utilisateurs', 'Où et comment trouver les comptes à importer.',
      fld('Type d’annuaire', typeSel, 'Applique le filtre et les attributs conseillés (modifiables dans les options avancées).', { required: true }),
      fld('Base DN', i.base_dn, 'Branche de l’annuaire contenant les comptes. Le domaine entier : DC=exemple,DC=local ; une unité : OU=Utilisateurs,DC=exemple,DC=local.',
        { required: true, extra: baseBtn }),
      (() => {
        advSearch.append(
          fld('Filtre de recherche', i.user_filter, 'Comptes à importer. Active Directory : personnes actives seulement (comptes désactivés exclus).', { required: true }),
          h('div', { class: 'grid-2' },
            fld('Identifiant stable', i.id, 'Ne change jamais, même si le compte est renommé : objectGUID (AD), entryUUID (OpenLDAP).', { required: true }),
            fld('Identifiant de connexion', i.username, 'sAMAccountName (AD), uid (OpenLDAP) ; enregistré en minuscules.', { required: true }),
            fld('E-mail', i.email, 'mail ; facultatif.'),
            fld('Groupes', i.groups, 'memberOf ; nécessaire aux correspondances de groupes (section 4).')));
        return advSearch;
      })()),
    section(4, 'Groupes (facultatif)', 'Les membres d’un groupe de l’annuaire rejoignent le groupe Theia associé, et donc ses droits par dossier. Les ajouts faits à la main dans Theia ne sont jamais retirés.',
      mapHost),
    section(5, 'Synchronisation', 'Quand importer les comptes, et que faire de ceux qui ont disparu de l’annuaire. Aucun compte n’est jamais supprimé ; les comptes locaux (dont les administrateurs locaux) ne sont jamais modifiés.',
      h('div', { class: 'field field-check' }, i.enabled, h('label', { for: i.enabled.id }, 'Activer la synchronisation et la connexion des comptes de l’annuaire')),
      fld('Fréquence', i.interval, 'Par défaut : une fois par jour. « Synchroniser maintenant » reste possible à tout moment.'),
      h('div', { role: 'radiogroup', 'aria-label': 'Comptes absents de l’annuaire' },
        radio('ldap-missing', 'flag', start.missing_rule === 'flag', 'Signaler (par défaut)', 'Le compte reste actif ; il est marqué « absent de l’annuaire » ici et dans Utilisateurs.'),
        radio('ldap-missing', 'disable', start.missing_rule === 'disable', 'Désactiver', 'Le compte est désactivé et ses sessions fermées ; il est réactivé s’il réapparaît.')),
      h('details', { class: 'advanced' }, h('summary', {}, 'Options avancées : seuil de protection'),
        fld('Seuil de protection (%)', i.missing_max_percent, 'Par défaut : 20 %. Si plus de comptes disparaissent d’un coup (base DN ou filtre modifiés par erreur), aucun n’est désactivé.'))),
    formMsg, nextHost, testResult,
    h('div', { class: 'actions' }, testBtn, saveBtn, dirtyNote));

  const values = () => ({
    directory_type: dtype || '', enabled: i.enabled.checked, host: i.host.value.trim(),
    port: Number(i.port.value) || DEFAULT_PORT[encValue()], encryption: encValue(), ca_cert: i.ca_cert.value.trim(),
    base_dn: i.base_dn.value.trim(), bind_dn: i.bind_dn.value.trim(), user_filter: i.user_filter.value.trim(),
    attributes: { id: i.id.value.trim(), username: i.username.value.trim(), email: i.email.value.trim(), groups: i.groups.value.trim() },
    interval_minutes: Number(i.interval.value), missing_rule: form.querySelector('input[name=ldap-missing]:checked').value,
    missing_max_percent: Number(i.missing_max_percent.value), group_mappings: maps.map((m) => ({ ldap_dn: m.ldap_dn.trim(), group_id: m.group_id })),
  });
  const connKey = (v) => JSON.stringify([v.host, v.port, v.encryption, v.ca_cert, v.base_dn, v.bind_dn, v.user_filter, v.attributes]);
  function drawSteps() {
    const v = values();
    const steps = setupSteps(v, { hasPassword: data.secret_set || Boolean(i.bind_password.value), tested: testedWith === connKey(v) });
    replace(stepsHost, steps.map((st_) => h('li', { class: st_.ok ? 'ok' : '' }, h('span', { class: `dot ${st_.ok ? 'dot-ok' : 'dot-todo'}`, 'aria-hidden': 'true' }),
      h('span', { class: 'visually-hidden' }, st_.ok ? 'Fait : ' : 'À faire : '), st_.label)));
  }
  function markDirty() { dirtyNote.hidden = false; drawSteps(); }
  form.addEventListener('input', markDirty);
  form.addEventListener('change', (e) => {
    if (e.target.name === 'ldap-encryption') i.port.placeholder = String(DEFAULT_PORT[encValue()]);
    markDirty();
  });
  drawSteps();

  const clearErrors = () => {
    form.querySelectorAll('[aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));
    form.querySelectorAll('.field-error').forEach((el) => el.remove());
  };
  const showErrors = (errors) => {
    let first = null;
    for (const [k, msg] of Object.entries(errors)) {
      const el = i[k] || form.querySelector(`#${k}`) || (k === 'encryption' ? form.querySelector('#ldap-enc-ldaps') : null)
        || (k === 'directory_type' ? typeSel : null);
      if (el) {
        markInvalid(el, msg);
        el.closest('details')?.setAttribute('open', '');       // erreur dans les options avancées : section ouverte
        first = first || el;
      }
    }
    first?.focus();
    return first;
  };
  const check = (v, opts) => {
    const errors = validateLdapForm({ ...v, ...opts });
    if (!v.directory_type) errors.directory_type = 'Choisissez le type d’annuaire (Active Directory, OpenLDAP ou autre).';
    return errors;
  };
  const payload = (v) => {
    const body = { ...v };
    if (i.bind_password.value) body.bind_password = i.bind_password.value;
    return body;
  };
  testBtn.addEventListener('click', async () => {
    clearErrors();
    const v = values();
    const errors = check(v, { enabled: false, has_password: true });
    if (Object.keys(errors).length) { showErrors(errors); formMessage(formMsg, 'error', 'Corrigez les champs signalés avant le test.'); return; }
    busy(testBtn, true, 'Test en cours…');
    replace(testResult, h('p', { class: 'help' }, 'Connexion au serveur, vérification du certificat, du compte de service et de la recherche…'));
    try {
      const r = await api.ldapTest(payload(v));
      const failed = r.steps.find((st_) => !st_.ok);
      const advice = failed ? testAdvice(failed.step, failed.detail) : null;
      testedWith = r.ok ? connKey(v) : null;
      replace(testResult, h('div', { class: `form-msg form-msg-${r.ok ? 'ok' : 'error'}`, role: r.ok ? 'status' : 'alert' },
        h('p', {}, h('strong', {}, r.ok ? 'Connexion réussie : vous pouvez enregistrer et activer la synchronisation.' : 'La connexion a échoué.')),
        h('ul', { class: 'check-list' }, r.steps.map((st_) => h('li', { class: st_.ok ? 'ok' : 'ko' }, h('span', { class: `dot ${st_.ok ? 'dot-ok' : 'dot-ko'}`, 'aria-hidden': 'true' }), h('span', { class: 'visually-hidden' }, st_.ok ? 'Réussi : ' : 'Échec : '), st_.detail))),
        advice ? h('p', { id: 'ldap-test-advice' }, h('strong', {}, 'Que faire ? '), advice) : null,
        r.sample.length ? [h('p', {}, 'Aperçu des comptes trouvés :'), h('ul', {}, r.sample.map((u) => h('li', {}, u.username || '(sans identifiant)', u.email ? ` — ${u.email}` : '', ` — ${plural(u.groups, 'groupe', 'groupes')}`)))] : null));
      announce(r.ok ? 'Test de connexion réussi.' : `Test de connexion en échec : ${failed?.detail || ''}`);
    } catch (err) {
      if (err.fields) showErrors(err.fields);
      replace(testResult, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Test impossible : ${err.message}`));
    }
    busy(testBtn, false);
    drawSteps();
  });
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearErrors();
    const v = values();
    const errors = check(v, { has_password: data.secret_set || Boolean(i.bind_password.value) });
    if (Object.keys(errors).length) { showErrors(errors); formMessage(formMsg, 'error', 'Configuration non enregistrée : corrigez les champs signalés.'); return; }
    busy(saveBtn, true, 'Enregistrement…');
    const before = { ...data.config };
    const passwordChanged = Boolean(i.bind_password.value);
    try {
      data = await api.saveLdap(payload(v));
      i.bind_password.value = '';
      i.bind_password.placeholder = data.secret_set ? 'Enregistré — laisser vide pour le conserver' : 'Mot de passe du compte de service';
      dirtyNote.hidden = true;
      const next = nextAction(before, data.config, { passwordChanged });
      formMessage(formMsg, 'ok', 'Configuration enregistrée.');
      replace(nextHost, h('p', { class: `notice ${next.kind === 'none' ? '' : 'notice-warn'}` }, h('strong', {}, 'Suite : '), next.text,
        next.kind === 'sync' && !data.running && !data.requested ? [' ', h('button', { type: 'button', class: 'btn btn-small', onclick: () => syncBtn.click() }, 'Synchroniser maintenant')] : null));
      announce(`Configuration enregistrée. ${next.text}`);
      drawStatus();
    } catch (err) {
      if (err.fields) showErrors(err.fields);
      formMessage(formMsg, 'error', `Configuration non enregistrée : ${err.message}`);
    }
    busy(saveBtn, false);
    drawSteps();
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
  replace(main, pageHeader(title, hint('Comptes créés et mis à jour depuis Active Directory ou un annuaire LDAP ; connexion avec le mot de passe de l’annuaire. Aucun compte n’est supprimé automatiquement.')),
    statusHost, form, missingHost, runsHost);
  return () => clearTimeout(timer);
}
