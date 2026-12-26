// Paramètres → « Destinations » : serveurs SFTP, FTPS, FTP seaux S3 et serveurs TAMS où Theia envoie des fichiers (briques « Livrer »
// et « Archiver », sauvegardes de la base). Secret (mot de passe, clé privée SSH, clé secrète S3) en écriture seule : jamais réaffiché.
// SFTP : « Tester » montre l'empreinte de la clé du serveur ; « Faire confiance » l'enregistre (aucun envoi sans elle).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';
import { conventionId } from './naming-admin.js';

export const TARGET_KINDS = { sftp: 'SFTP', ftps: 'FTPS (FTP sur TLS)', ftp: 'FTP (non chiffré)', s3: 'S3 (AWS, MinIO, Ceph…)', aspera: 'Aspera (FASP)', tams: 'TAMS' };
export const S3_CLASSES = { '': 'Par défaut du service', STANDARD: 'Standard', STANDARD_IA: 'Accès peu fréquent',
  GLACIER_IR: 'Glacier (accès instantané)', GLACIER: 'Glacier (restauration en heures)', DEEP_ARCHIVE: 'Glacier Deep Archive (12 h et plus)' };

/** Corps envoyé à l'API : champs du type choisi, secret seulement s'il a été saisi (ou retiré). Fonction pure (testée). */
export function targetPayload(t) {
  const trim = (v) => (v == null ? null : String(v).trim() || null);
  const out = { id: t.id, name: (t.name || '').trim(), kind: t.kind || 'sftp', username: trim(t.username), base_path: trim(t.base_path),
    verify_tls: t.verify_tls !== false, passive: t.passive !== false };
  if (out.kind === 's3') Object.assign(out, { endpoint_url: trim(t.endpoint_url), bucket: trim(t.bucket), region: trim(t.region), storage_class: t.storage_class || null });
  else if (out.kind === 'tams') Object.assign(out, { endpoint_url: trim(t.endpoint_url), base_path: null });
  else Object.assign(out, { host: trim(t.host), port: t.port ? Number(t.port) : null, host_key: ['sftp', 'aspera'].includes(out.kind) ? trim(t.host_key) : null });
  if (out.kind === 'aspera') Object.assign(out, { udp_port: t.udp_port ? Number(t.udp_port) : null, rate_mbps: t.rate_mbps ? Number(t.rate_mbps) : null });
  if (t.clearSecret) out.secret = '';
  else if (t.newSecret) out.secret = t.newSecret;
  return out;
}

export function deliveryTargetsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-delivery-targets' }, 'Destinations');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-delivery-targets' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  const draw = () => {
    const rows = items.map((t, i) => {
      const f = (key, label, attrs = {}, help = null) => {
        const inp = h('input', { type: 'text', id: `dt-${key}-${i}`, value: t[key] ?? '', ...attrs, oninput: () => { t[key] = inp.value; } });
        return h('div', { class: 'field' }, h('label', { for: inp.id }, label), inp, help ? h('p', { class: 'help' }, help) : null);
      };
      const kind = h('select', { id: `dt-kind-${i}`, onchange: () => { t.kind = kind.value; draw(); } },
        Object.entries(TARGET_KINDS).map(([k, l]) => h('option', { value: k, selected: k === t.kind }, l)));
      const s3 = t.kind === 's3';
      const tams = t.kind === 'tams';
      const aspera = t.kind === 'aspera';
      const ssh = aspera || t.kind === 'sftp';
      const secret = h(ssh ? 'textarea' : 'input', { type: 'password', id: `dt-secret-${i}`, autocomplete: 'new-password', rows: ssh ? '2' : null,
        placeholder: t.secret_set ? 'secret enregistré — laisser vide pour le garder' : (s3 ? 'clé secrète' : ssh ? 'mot de passe ou clé privée (-----BEGIN …)' : 'mot de passe'),
        oninput: () => { t.newSecret = secret.value; t.clearSecret = false; } }, ssh ? (t.newSecret || '') : null);
      if (!ssh) secret.value = t.newSecret || '';
      const cls = h('select', { id: `dt-class-${i}`, onchange: () => { t.storage_class = cls.value; } },
        Object.entries(S3_CLASSES).map(([k, l]) => h('option', { value: k, selected: k === (t.storage_class || '') }, l)));
      const check = (key, label) => {
        const c = h('input', { type: 'checkbox', id: `dt-${key}-${i}`, checked: t[key] !== false, onchange: () => { t[key] = c.checked; } });
        return h('label', { class: 'checkbox' }, c, ` ${label}`);
      };
      const status = h('p', { class: 'help', role: 'status' });
      const test = h('button', { type: 'button', class: 'btn btn-small', disabled: t.saved ? null : true, title: t.saved ? null : 'Enregistrez d’abord',
        onclick: async () => {
          busy(test, true, 'Essai…');
          try {
            const r = await api.testDeliveryTarget(t.id);
            replace(status, r.ok ? icon('check') : icon('alert'), ` ${r.message}`,
              r.host_key && r.host_key !== t.host_key ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => { t.host_key = r.host_key; draw(); formMessage(msg, 'ok', 'Empreinte reprise : enregistrez pour l’approuver.'); } }, `Faire confiance à ${r.host_key}`) : null);
          } catch (err) { status.textContent = `Essai impossible : ${err.message}`; }
          busy(test, false);
        } }, icon('retry'), 'Tester');
      return h('fieldset', { class: 'api-endpoint' }, h('legend', {}, t.name || 'Nouvelle destination', h('span', { class: 'muted mono' }, ` (${t.id})`)),
        f('name', 'Nom', { maxlength: '100' }),
        h('div', { class: 'field' }, h('label', { for: kind.id }, 'Type'), kind),
        tams ? f('endpoint_url', 'Adresse de l’API', { class: 'mono', maxlength: '500', placeholder: 'https://tams.exemple.org/v8.2' }, 'Serveur TAMS (Time-addressable Media Store) : briques « Envoyer vers TAMS » et « Importer depuis TAMS ».')
          : s3 ? f('endpoint_url', 'Adresse du service', { class: 'mono', maxlength: '500', placeholder: 'https://minio.exemple.org' }, 'Vide : Amazon S3.') : f('host', 'Serveur', { class: 'mono', maxlength: '255' }),
        tams ? null : s3 ? f('bucket', 'Seau (bucket)', { class: 'mono', maxlength: '63' }) : f('port', 'Port', { inputmode: 'numeric', placeholder: ssh ? '22' : '21' }),
        aspera ? f('udp_port', 'Port UDP', { inputmode: 'numeric', placeholder: '33001' }) : null,
        aspera ? f('rate_mbps', 'Débit maximal (Mbit/s)', { inputmode: 'numeric', placeholder: '100' }, 'Envoi seul, par le programme ascp d’IBM, à installer sur le nœud media avec sa licence.') : null,
        s3 ? f('region', 'Région', { class: 'mono', maxlength: '50', placeholder: 'us-east-1' }) : null,
        f('username', s3 ? 'Clé d’accès (access key)' : 'Identifiant', { maxlength: '200', autocomplete: 'off' }, tams ? 'Vide : le secret est envoyé comme jeton (Bearer).' : null),
        h('div', { class: 'field' }, h('label', { for: secret.id }, s3 ? 'Clé secrète' : tams ? 'Mot de passe ou jeton' : 'Mot de passe ou clé'), secret,
          t.secret_set ? h('p', { class: 'help' }, 'Un secret est enregistré (jamais affiché). ',
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { t.clearSecret = true; t.newSecret = ''; t.secret_set = false; draw(); } }, 'Retirer le secret')) : null),
        tams ? null : f('base_path', s3 ? 'Préfixe des objets' : 'Dossier de base', { class: 'mono', maxlength: '500', placeholder: s3 ? 'livraisons/' : 'livraisons' }, s3 ? null : 'Sans « / » au début : relatif au dossier du compte ; « /chemin » : chemin absolu sur le serveur.'),
        ssh ? f('host_key', 'Empreinte de la clé du serveur', { class: 'mono', maxlength: '100', placeholder: 'SHA256:… (Tester pour la lire)' }, 'Aucun envoi tant qu’elle n’est pas renseignée : elle protège contre un faux serveur.') : null,
        s3 ? h('div', { class: 'field' }, h('label', { for: cls.id }, 'Classe de stockage'), cls) : null,
        t.kind === 'ftp' || t.kind === 'ftps' ? check('passive', 'Mode passif') : null,
        t.kind === 'ftps' || s3 || tams ? check('verify_tls', 'Vérifier le certificat TLS') : null,
        t.used_by?.length ? h('p', { class: 'help' }, `Employée par : ${t.used_by.join(', ')}`) : null,
        h('div', { class: 'actions' }, test,
          h('button', { type: 'button', class: 'btn btn-small btn-quiet', disabled: t.used_by?.length ? true : null, 'aria-label': `Retirer la destination ${t.name}`,
            onclick: () => { items.splice(i, 1); draw(); } }, icon('trash'), 'Retirer')),
        status);
    });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        const out = await api.saveDeliveryTargets(items.map(targetPayload));
        items = out.items.map((x) => ({ ...x, saved: true }));
        formMessage(msg, 'ok', 'Destinations enregistrées.');
        announce('Destinations enregistrées.');
        draw();
      } catch (err) { formMessage(msg, 'error', `Destinations non enregistrées : ${err.message}`); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Serveurs distants où Theia envoie des fichiers : briques « Livrer » et « Archiver » des workflows, et sauvegardes de la base. Les mots de passe et les clés sont chiffrés et jamais réaffichés.'),
      rows.length ? rows : h('p', { class: 'muted' }, 'Aucune destination.'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: () => {
          items.push({ id: conventionId(`destination ${items.length + 1}`, items.map((x) => x.id)), name: `Destination ${items.length + 1}`, kind: 'sftp', verify_tls: true, passive: true });
          draw();
          document.getElementById(`dt-name-${items.length - 1}`)?.focus();
        } }, icon('edit'), 'Ajouter une destination'), save),
      msg);
  };
  api.deliveryTargets(signal).then((data) => { items = data.items.map((x) => ({ ...x, saved: true })); draw(); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les destinations' })); });
  return card;
}
