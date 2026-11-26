// Stockage : stockages réseau SMB/NFS (administrateurs). État du montage et espace, parcours des fichiers,
// indexation en place des médias déjà présents et réconciliation (ajouts, modifications, suppressions hors du
// MAM), configuration avec erreurs par champ. Le mot de passe SMB n'est jamais réaffiché. L'API revérifie tout.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace, stateBox } from '../dom.js';
import { formatBytes, formatDate } from '../format.js';
import { folderPath } from '../perm.js';
import { icon } from '../icons.js';

export const STORAGE_STATES = {
  mounted: ['Monté', 'ok'], unmounted: ['Non monté', 'pending'], error: ['Erreur', 'failed'], offline: ['Service de montage injoignable', 'warn'],
};
export const SCAN_STATES = { pending: ['En attente', 'pending'], running: ['En cours', 'processing'], completed: ['Terminé', 'ready'], failed: ['En échec', 'failed'] };
const VERSIONS = { smb: ['3.1.1', '3.0', '2.1'], nfs: ['4.2', '4.1', '4', '3'] };
const badge = (map, key) => { const [label, cls] = map[key] || [key, 'pending']; return h('span', { class: `badge badge-${cls}` }, label); };

/** Résumé lisible d'un scan. */
export function scanSummary(scan) {
  if (!scan) return 'Jamais indexé';
  if (scan.status === 'pending') return 'Indexation en attente…';
  if (scan.status === 'running') return 'Indexation en cours…';
  if (scan.status === 'failed') return `Échec : ${scan.error || 'erreur inconnue'}`;
  const parts = [`${scan.files_seen} fichier${scan.files_seen > 1 ? 's' : ''} média vu${scan.files_seen > 1 ? 's' : ''}`];
  if (scan.added) parts.push(`${scan.added} ajouté${scan.added > 1 ? 's' : ''}`);
  if (scan.updated) parts.push(`${scan.updated} modifié${scan.updated > 1 ? 's' : ''}`);
  if (scan.missing) parts.push(`${scan.missing} absent${scan.missing > 1 ? 's' : ''}`);
  if (scan.restored) parts.push(`${scan.restored} retrouvé${scan.restored > 1 ? 's' : ''}`);
  if (scan.skipped) parts.push(`${scan.skipped} ignoré${scan.skipped > 1 ? 's' : ''} (en cours d’écriture, illisible…)`);
  return parts.join(' · ');
}

/** Contrôles de saisie (l'API refait tous les contrôles). */
export function validateStorage(v, { creating }) {
  const e = {};
  if (!v.name.trim()) e.name = 'Saisissez un nom.';
  if (!v.host.trim()) e.host = 'Saisissez l’adresse IP ou le nom du serveur.';
  else if (/[\s,=/\\]/.test(v.host.trim())) e.host = 'Adresse sans espace, virgule, « = » ni barre oblique.';
  if (v.protocol === 'smb') {
    if (!/^[A-Za-z0-9][A-Za-z0-9 _.$-]{0,79}$/.test(v.share.trim().replace(/^[/\\]+|[/\\]+$/g, ''))) e.share = 'Nom de partage SMB invalide (ex. « videos »).';
    if (v.username && !/^[A-Za-z0-9][A-Za-z0-9 _.@-]{0,63}$/.test(v.username.trim())) e.username = 'Identifiant invalide.';
    if (v.username.trim() && creating && !v.password) e.password = 'Mot de passe obligatoire avec un identifiant.';
  } else if (!/^\/[A-Za-z0-9 _./-]{0,254}$/.test(v.share.trim()) || /(^|\/)\.\.(\/|$)/.test(v.share)) {
    e.share = 'Chemin d’export NFS absolu (ex. « /exports/videos »).';
  }
  if (!v.folder_id) e.folder_id = 'Choisissez le dossier où classer les médias trouvés.';
  const n = Number(v.scan_interval_minutes);
  if (!Number.isInteger(n) || n < 0 || n > 10080) e.scan_interval_minutes = 'Entre 0 (manuel) et 10 080 minutes (une semaine).';
  return e;
}

export async function render({ api, state, params, main, signal, navigate }) {
  const msg = h('div', { 'aria-live': 'polite' });
  const formHost = h('div');
  const live = h('div');
  let timer = null;
  let focusKey = null;
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';

  // --- Formulaire ----------------------------------------------------------------------------------
  const openForm = (st = null) => {
    const creating = !st;
    const id = (n) => `sto-${n}`;
    const input = (n, attrs) => h('input', { id: id(n), name: n, ...attrs });
    const name = input('name', { type: 'text', maxlength: '100', value: st?.name ?? '', autocomplete: 'off' });
    const protocol = h('select', { id: id('protocol'), disabled: !creating },
      h('option', { value: 'smb', selected: (st?.protocol ?? 'smb') === 'smb' }, 'SMB (partage Windows, NAS)'),
      h('option', { value: 'nfs', selected: st?.protocol === 'nfs' }, 'NFS (Linux, NAS)'));
    const host = input('host', { type: 'text', maxlength: '253', value: st?.host ?? '', autocomplete: 'off', placeholder: '192.168.1.20 ou nas.local' });
    const share = input('share', { type: 'text', maxlength: '255', value: st?.share ?? '', autocomplete: 'off' });
    const version = h('select', { id: id('version') });
    const username = input('username', { type: 'text', maxlength: '64', value: st?.options?.username ?? '', autocomplete: 'off' });
    const domain = input('domain', { type: 'text', maxlength: '63', value: st?.options?.domain ?? '', autocomplete: 'off' });
    const password = input('password', { type: 'password', maxlength: '256', autocomplete: 'new-password',
      placeholder: st?.credentials_set ? 'Laisser vide pour conserver le mot de passe actuel' : '' });
    const readOnly = h('input', { type: 'checkbox', id: id('read_only'), checked: st ? st.read_only : true });
    const folder = h('select', { id: id('folder_id') }, h('option', { value: '' }, '— Choisir —'),
      [...state.folders].map((f) => ({ f, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr'))
        .map(({ f, label }) => h('option', { value: f.id, selected: st?.folder_id === f.id }, label)));
    const interval = input('scan_interval_minutes', { type: 'number', min: '0', max: '10080', step: '1', value: String(st?.scan_interval_minutes ?? 60) });
    const enabled = h('input', { type: 'checkbox', id: id('enabled'), checked: st ? st.enabled : true });
    const fld = (label, control, help) => {
      if (help) control.setAttribute('aria-describedby', `${control.id}-help`);
      return h('div', { class: 'field' }, h('label', { for: control.id }, label), control,
        help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
    };
    const shareLabel = h('label', { for: share.id });
    const shareHelp = h('p', { class: 'help', id: `${share.id}-help` });
    share.setAttribute('aria-describedby', shareHelp.id);
    const smbFields = h('div', { class: 'form-grid' },
      fld('Identifiant SMB', username, 'Vide : accès invité. Compte dédié en lecture seule recommandé.'),
      fld('Domaine (facultatif)', domain),
      fld('Mot de passe', password, creating ? 'Transmis au seul service de montage ; jamais enregistré en base ni réaffiché.'
        : 'Jamais réaffiché. Saisir un nouveau mot de passe pour le remplacer.'));
    const sync = () => {
      const smb = protocol.value === 'smb';
      shareLabel.textContent = smb ? 'Nom du partage' : 'Chemin d’export';
      share.placeholder = smb ? 'videos' : '/exports/videos';
      shareHelp.textContent = smb ? `Monté comme //serveur/partage. Exemple : //${host.value || 'nas.local'}/${share.value || 'videos'}.`
        : 'Le serveur NFS doit autoriser l’adresse du serveur MAM ; les fichiers doivent être lisibles par l’utilisateur 10001 (ou par tous).';
      smbFields.hidden = !smb;
      const current = version.value || st?.options?.version;
      replace(version, VERSIONS[protocol.value].map((v) => h('option', { value: v, selected: v === current }, `${smb ? 'SMB' : 'NFS'} ${v}`)));
    };
    protocol.addEventListener('change', sync);
    host.addEventListener('input', sync);
    sync();
    const formMsg = h('div', { 'aria-live': 'polite' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Connecter le stockage' : 'Enregistrer');
    const form = h('form', { class: 'card ingest-form', novalidate: true, 'aria-labelledby': 'h-sto-form' },
      h('h2', { id: 'h-sto-form' }, creating ? 'Nouveau stockage' : `Modifier « ${st.name} »`), formMsg,
      h('div', { class: 'form-grid' },
        fld('Nom', name, 'Ex. « NAS rédaction ».'),
        fld('Protocole', protocol, creating ? null : 'Pour changer de protocole, créez un autre stockage.'),
        fld('Serveur', host),
        h('div', { class: 'field' }, shareLabel, share, shareHelp),
        fld('Version du protocole', version),
        fld('Dossier du MAM pour les médias trouvés', folder, 'Les droits de ce dossier s’appliquent aux médias indexés.'),
        fld('Indexation automatique (minutes)', interval, 'Réconciliation périodique des changements faits hors du MAM ; 0 = manuelle.')),
      smbFields,
      h('div', { class: 'field field-check' }, readOnly, h('label', { for: readOnly.id }, 'Lecture seule (recommandé ; décocher pour qu’un ingest puisse y écrire)')),
      h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Monter ce stockage')),
      h('div', { class: 'actions' }, submit,
        h('button', { type: 'button', class: 'btn', onclick: () => { replace(formHost); document.getElementById('new-storage')?.focus(); } }, 'Annuler')));
    const inputs = { name, host, share, username, domain, password, folder_id: folder, scan_interval_minutes: interval, version, read_only: readOnly };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const values = { name: name.value, protocol: protocol.value, host: host.value, share: share.value, username: username.value,
        password: password.value, folder_id: folder.value, scan_interval_minutes: interval.value };
      const show = (errors, prefix) => {
        for (const [f, t] of Object.entries(errors)) { if (inputs[f]) markInvalid(inputs[f], t); }
        const n = Object.keys(errors).length;
        formMessage(formMsg, 'error', `${prefix} : ${n} erreur${n > 1 ? 's' : ''} à corriger.`);
        form.querySelector('[aria-invalid="true"]')?.focus();
      };
      const errors = validateStorage(values, { creating });
      if (Object.keys(errors).length) { show(errors, 'Stockage non enregistré'); return; }
      const options = { version: version.value };
      if (protocol.value === 'smb' && username.value.trim()) {
        options.username = username.value.trim();
        if (domain.value.trim()) options.domain = domain.value.trim();
      }
      const body = { name: name.value.trim(), host: host.value.trim(), share: share.value.trim(), options, read_only: readOnly.checked,
        enabled: enabled.checked, folder_id: folder.value, scan_interval_minutes: Number(interval.value) };
      if (password.value) body.password = password.value;
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = creating ? await api.createStorage({ ...body, protocol: protocol.value }) : await api.updateStorage(st.id, body);
        password.value = '';
        replace(formHost);
        const text = creating ? `Stockage « ${saved.name} » créé : montage en cours (quelques secondes).` : `Stockage « ${saved.name} » enregistré.`;
        formMessage(msg, 'ok', text);
        announce(text);
        focusKey = `browse-${saved.id}`;
        await load({ quiet: true });
      } catch (err) {
        busy(submit, false);
        if (err.fields) show(err.fields, 'Stockage refusé par le serveur');
        else formMessage(formMsg, 'error', `Stockage non enregistré : ${err.message}`);
      }
    });
    replace(formHost, form);
    name.focus();
  };

  // --- Parcours -----------------------------------------------------------------------------------
  const browser = async (st, path) => {
    const box = h('section', { class: 'card', 'aria-labelledby': 'h-browse' }, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), loadingState('Lecture du stockage…'));
    replace(formHost, box);
    let data;
    try { data = await api.browseStorage(st.id, path, signal); } catch (err) {
      if (signal.aborted) return;
      replace(box, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), errorState(err, { onRetry: () => browser(st, path), what: 'le contenu du stockage' }));
      return;
    }
    const parts = data.path ? data.path.split('/') : [];
    const crumbs = h('nav', { class: 'breadcrumb', 'aria-label': 'Emplacement sur le stockage' }, h('ol', {},
      h('li', {}, h('a', { href: '#', onclick: (e) => { e.preventDefault(); browser(st, ''); } }, st.name)),
      parts.map((p, i) => h('li', {}, i === parts.length - 1 ? h('span', { 'aria-current': 'location' }, p)
        : h('a', { href: '#', onclick: (e) => { e.preventDefault(); browser(st, parts.slice(0, i + 1).join('/')); } }, p)))));
    const rows = data.entries.map((e) => h('tr', {},
      h('td', {}, e.type === 'dir'
        ? h('a', { href: '#', class: 'dir-link', onclick: (ev) => { ev.preventDefault(); browser(st, e.path); } }, icon('folder', { size: 15 }), ` ${e.name}`)
        : e.name),
      h('td', {}, e.type === 'dir' ? 'Dossier' : e.media ? 'Média' : 'Autre fichier'),
      h('td', {}, e.type === 'file' ? formatBytes(e.size) : '—'),
      h('td', {}, e.modified ? formatDate(new Date(e.modified * 1000).toISOString()) : '—'),
      h('td', {}, e.asset_id ? h('a', { href: `#/assets/${e.asset_id}` }, e.missing ? 'Média (marqué absent)' : 'Ouvrir le média')
        : e.media ? h('span', { class: 'help' }, 'Pas encore indexé') : '—')));
    replace(box, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), crumbs,
      data.entries.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${data.entries.length} élément${data.entries.length > 1 ? 's' : ''}${data.truncated ? ' (500 premiers seulement)' : ''}`),
        h('thead', {}, h('tr', {}, ['Nom', 'Type', 'Taille', 'Modifié le', 'Dans le MAM'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, rows))) : stateBox({ kind: 'empty', title: 'Dossier vide' }),
      h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn', onclick: () => { replace(formHost); live.querySelector(`[data-key="browse-${st.id}"]`)?.focus(); } }, 'Fermer')));
    (box.querySelector('.dir-link') || box.querySelector('a'))?.focus();
  };

  // --- Liste ----------------------------------------------------------------------------------------
  const card = (st) => {
    const act = (label, key, fn, cls = 'btn btn-small requires-online') => h('button', { type: 'button', class: cls, 'data-key': `${key}-${st.id}`, onclick: fn }, label);
    const actions = [
      act('Parcourir', 'browse', () => browser(st, ''), 'btn btn-small'),
      act('Indexer maintenant', 'scan', async (e) => {
        busy(e.currentTarget, true, 'Demande…');
        try {
          await api.scanStorage(st.id);
          formMessage(msg, 'ok', `Indexation de « ${st.name} » demandée : les médias trouvés apparaîtront dans « ${folderLabel(st.folder_id)} ».`);
          focusKey = `scan-${st.id}`;
        } catch (err) { formMessage(msg, 'error', err.message); }
        await load({ quiet: true });
      }),
      act('Modifier', 'edit', () => openForm(st), 'btn btn-small'),
      act(st.enabled ? 'Démonter' : 'Monter', 'toggle', async (e) => {
        busy(e.currentTarget, true, 'Patientez…');
        try {
          await api.updateStorage(st.id, { enabled: !st.enabled });
          formMessage(msg, 'ok', st.enabled ? `« ${st.name} » sera démonté : ses médias restent dans le MAM mais leurs originaux deviennent inaccessibles.` : `« ${st.name} » sera monté dans quelques secondes.`);
          focusKey = `toggle-${st.id}`;
        } catch (err) { formMessage(msg, 'error', err.message); }
        await load({ quiet: true });
      }),
      act('Supprimer', 'delete', async () => {
        const ok = await confirmDialog({ title: `Supprimer le stockage « ${st.name} » ?`, message: 'Le stockage est démonté et sa configuration effacée.',
          consequences: ['Aucun fichier n’est supprimé sur le serveur SMB/NFS.', 'Les identifiants enregistrés pour ce stockage sont effacés.',
            st.assets ? `Impossible tant que ${st.assets} média(s) y sont indexés : démontez-le plutôt.` : 'Aucun média n’est indexé depuis ce stockage.'],
          confirmLabel: 'Supprimer le stockage' });
        if (!ok) return;
        try { await api.deleteStorage(st.id); formMessage(msg, 'ok', `Stockage « ${st.name} » supprimé.`); announce(`Stockage ${st.name} supprimé.`); } catch (err) { formMessage(msg, 'error', err.message); }
        await load({ quiet: true });
      }, 'btn btn-small btn-danger requires-online'),
    ];
    const scan = st.last_scan;
    return h('li', { class: 'card ingest-source', 'data-storage': st.id },
      h('div', { class: 'ingest-head' }, h('h3', {}, st.name), badge(STORAGE_STATES, st.state),
        h('span', { class: 'help' }, `${st.protocol.toUpperCase()} · ${st.read_only ? 'lecture seule' : 'lecture et écriture'}`)),
      st.state_message ? h('p', { class: st.state === 'error' || st.state === 'offline' ? 'field-error' : 'help', role: st.state === 'error' ? 'alert' : null }, st.state_message) : null,
      h('dl', { class: 'meta' },
        h('dt', {}, 'Adresse'), h('dd', { class: 'mono' }, st.protocol === 'smb' ? `//${st.host}/${st.share}` : `${st.host}:${st.share}`),
        h('dt', {}, 'Accès'), h('dd', {}, st.protocol === 'smb' ? (st.options?.username ? `${st.options.domain ? `${st.options.domain}\\` : ''}${st.options.username} · mot de passe ${st.credentials_set ? 'enregistré (non affiché)' : 'absent'}` : 'invité') : 'selon l’adresse du serveur MAM', ` · version ${st.options?.version ?? '—'}`),
        h('dt', {}, 'Espace'), h('dd', {}, st.total_bytes ? `${formatBytes(st.free_bytes)} libres sur ${formatBytes(st.total_bytes)}` : '—'),
        h('dt', {}, 'Médias'), h('dd', {}, h('a', { href: `#/library?folder=${st.folder_id}` }, folderLabel(st.folder_id)), ` · ${st.assets} indexé${st.assets > 1 ? 's' : ''}`,
          st.missing ? h('strong', { class: 'field-error' }, ` · ${st.missing} absent${st.missing > 1 ? 's' : ''} du stockage`) : ''),
        h('dt', {}, 'Indexation'), h('dd', {}, scan ? badge(SCAN_STATES, scan.status) : null, ' ', scanSummary(scan),
          scan?.ended_at ? h('span', { class: 'help' }, ` (${formatDate(scan.ended_at)})`) : '',
          ` · ${st.scan_interval_minutes ? `automatique toutes les ${st.scan_interval_minutes} min` : 'manuelle'}`)),
      scan?.errors?.length ? h('details', {}, h('summary', {}, `${scan.errors.length} fichier(s) ignoré(s) ou en erreur`),
        h('ul', {}, scan.errors.map((x) => h('li', { class: 'mono' }, x)))) : null,
      h('div', { class: 'actions' }, actions));
  };

  const schedule = (items) => {
    clearTimeout(timer);
    if (signal.aborted) return;
    const busyNow = items.some((s) => ['pending', 'running'].includes(s.last_scan?.status) || (s.enabled && s.state === 'unmounted'));
    timer = setTimeout(() => { if (document.hidden) { schedule(items); return; } load({ quiet: true }); }, busyNow ? 3000 : 10000);
  };

  async function load({ quiet = false } = {}) {
    if (!quiet) replace(live, loadingState('Chargement des stockages…'));
    let data;
    try { data = await api.storages(signal); } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      if (quiet) { formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`); schedule([]); return; }
      replace(live, errorState(err, { onRetry: () => load(), what: 'les stockages' }));
      return;
    }
    if (signal.aborted) return;
    const children = [];
    if (!data.service_online && data.items.length) {
      children.push(stateBox({ kind: 'offline', title: 'Service de montage injoignable',
        message: 'Les montages existants restent utilisables, mais aucun stockage ne peut être monté ou remonté. Vérifiez le service « storage-mounter ».' }));
    }
    children.push(data.items.length ? h('ul', { class: 'ingest-sources' }, data.items.map(card))
      : stateBox({ kind: 'empty', title: 'Aucun stockage connecté', message: 'Connectez un partage SMB ou un export NFS : ses vidéos seront indexées sur place, sans copie.' }));
    const active = document.activeElement;
    const keep = focusKey || (live.contains(active) ? active?.dataset?.key : null);
    replace(live, ...children);
    if (keep) { live.querySelector(`[data-key="${keep}"]`)?.focus(); focusKey = null; }
    schedule(data.items);
  }

  replace(main, pageHeader('Stockage', h('button', { type: 'button', class: 'btn btn-primary', id: 'new-storage', onclick: () => openForm() }, 'Connecter un stockage')),
    h('p', { class: 'help' }, 'Partages SMB et exports NFS montés par le MAM. Les vidéos présentes sont indexées sur place (l’original reste sur le stockage ; vignette et proxy sont produits par le MAM). Supprimer un média du MAM ne supprime jamais le fichier du stockage.'),
    msg, formHost, live);
  await load();
  if (params.browse) {
    const st = (await api.storages(signal).catch(() => ({ items: [] }))).items.find((x) => x.id === params.browse);
    if (st) browser(st, params.path || '');
  }
  return () => clearTimeout(timer);
}
