// Paramètres → « Sauvegardes de la base » (administrateurs) : planification, destination (stockage SMB/NFS en écriture, ou
// destination SFTP / FTPS / FTP / S3 enregistrée, copie locale en plus), historique, et état de la réplique PostgreSQL s'il y en a une.
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';
import { restoreSection } from './restore-admin.js';

export const DAYS = ['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche'];
const STATUS = { pending: ['En attente', 'badge-pending'], running: ['En cours', 'badge-running'], done: ['Réussie', 'badge-succeeded'],
  failed: ['En échec', 'badge-failed'], deleting: ['Suppression…', 'badge-pending'] };

/** Corps envoyé à l'API : seule la destination choisie est gardée. Fonction pure (testée). */
export function backupPayload(c) {
  return { enabled: Boolean(c.enabled), local: c.local !== false, mode: c.mode || 'daily', time: c.time || '02:30', days: [...(c.days || [])].sort((a, b) => a - b),
    every_hours: Number(c.every_hours) || 6, timezone: c.timezone || 'Europe/Paris', keep: Number(c.keep) || 1, destination: c.destination || 'storage',
    storage_id: c.destination === 'target' ? null : (c.storage_id || null), target_id: c.destination === 'target' ? (c.target_id || null) : null,
    folder: (c.folder || '').trim() };
}

/** Choix d’une autre destination affiché : inutile quand seule la copie locale est cochée. Fonction pure (testée). */
export const needsDestination = (c) => Boolean(c.enabled) || c.local === false;

/** État de la réplique en une phrase. Fonction pure (testée). */
export function replicaText(r) {
  if (!r) return 'Pas de réplique : une seule base.';
  const where = r.on_replica ? 'Base principale sur le worker (après une bascule).' : 'Base principale sur le manager.';
  if (!r.connected) return `${where} Réplique déconnectée : une panne de la base ne serait pas rattrapée.`;
  return `${where} Réplique à jour, retard : ${formatBytes(r.lag_bytes || 0)}.`;
}

export function dbBackupCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-db-backup' }, 'Sauvegardes de la base');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-db-backup' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let data = null;
  let c = null;
  let timer = null;

  const select = (id, value, options, onchange) => {
    const s = h('select', { id, onchange: () => onchange(s.value) }, options.map(([k, l]) => h('option', { value: k, selected: String(k) === String(value ?? '') }, l)));
    return s;
  };
  const field = (label, input, help = null) => h('div', { class: 'field' }, h('label', { for: input.id }, label), input, help ? h('p', { class: 'help' }, help) : null);
  const act = async (button, label, fn, done, keepEdits = true) => {
    busy(button, true, label);
    try {
      data = await fn();
      formMessage(msg, 'ok', done);
      announce(done);
      c = { ...data.config, ...(keepEdits ? c : {}) };
      history();
    } catch (err) { formMessage(msg, 'error', err.message); }
    busy(button, false);
  };

  const restore = restoreSection({ api, signal });
  const list = h('div', {});
  const status = h('div', {});
  const history = () => {
    const rows = data.backups.map((b) => {
      const [label, cls] = STATUS[b.status] || [b.status, ''];
      const del = h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', disabled: ['running', 'deleting'].includes(b.status) ? true : null,
        'aria-label': `Supprimer la sauvegarde du ${formatDate(b.created_at)}`,
        onclick: () => { if (window.confirm('Supprimer cette sauvegarde ? Le fichier est effacé de la destination.')) act(del, 'Suppression…', () => api.deleteDbBackup(b.id), 'Suppression demandée.'); } }, icon('trash'), 'Supprimer');
      const back = b.status === 'done' && b.path ? h('button', { type: 'button', class: 'btn btn-small requires-online',
        'aria-label': `Restaurer la sauvegarde du ${formatDate(b.created_at)}`, onclick: () => restore.prepare(b, back) }, icon('retry'), 'Restaurer') : null;
      return h('tr', {}, h('td', {}, formatDate(b.created_at), h('div', { class: 'muted' }, b.origin === 'manual' ? 'lancée à la main' : 'planifiée')),
        h('td', {}, h('span', { class: `badge ${cls}` }, label), b.error ? h('p', { class: 'help' }, b.error) : null),
        h('td', {}, b.destination_name, b.path ? h('div', { class: 'muted mono' }, b.path) : null),
        h('td', {}, b.size ? formatBytes(b.size) : '—'), h('td', {}, back, ' ', del));
    });
    replace(list, rows.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Dernières sauvegardes de la base'),
      h('thead', {}, h('tr', {}, ['Date', 'État', 'Destination', 'Taille', 'Actions'].map((x) => h('th', { scope: 'col' }, x)))), h('tbody', {}, rows)))
      : h('p', { class: 'muted' }, 'Aucune sauvegarde pour l’instant.'));
    replace(status, h('p', {}, data.next_at ? `Prochaine sauvegarde : ${formatDate(data.next_at)}` : 'Aucune sauvegarde planifiée.'),
      h('p', { class: data.replica && !data.replica.connected ? 'form-msg form-msg-error' : 'help' }, replicaText(data.replica)));
    clearTimeout(timer);
    if (data.backups.some((b) => ['pending', 'running', 'deleting'].includes(b.status))) {
      timer = setTimeout(async () => {
        if (signal.aborted) return;
        try { data = await api.dbBackup(signal); } catch { return; }
        history();
      }, 5000);
    }
  };

  const draw = () => {
    const enabled = h('input', { type: 'checkbox', id: 'bk-enabled', checked: c.enabled, onchange: () => { c.enabled = enabled.checked; showDestination(); } });
    const local = h('input', { type: 'checkbox', id: 'bk-local', checked: c.local !== false, 'aria-describedby': 'bk-local-help', onchange: () => { c.local = local.checked; showDestination(); } });
    const time = h('input', { type: 'time', id: 'bk-time', value: c.time, required: true, oninput: () => { c.time = time.value; } });
    const keep = h('input', { type: 'number', id: 'bk-keep', min: '1', max: '1000', value: c.keep, oninput: () => { c.keep = keep.value; } });
    const folder = h('input', { type: 'text', id: 'bk-folder', class: 'mono', maxlength: '500', value: c.folder, oninput: () => { c.folder = folder.value; } });
    const days = DAYS.map((name, i) => {
      const box = h('input', { type: 'checkbox', id: `bk-day-${i}`, checked: c.days.includes(i),
        onchange: () => { c.days = box.checked ? [...c.days, i] : c.days.filter((d) => d !== i); } });
      return h('label', { class: 'checkbox' }, box, ` ${name}`);
    });
    const onTarget = c.destination === 'target';
    const choices = onTarget ? data.targets : data.storages;
    const destination = h('div', {});
    const showDestination = () => destination.toggleAttribute('hidden', !needsDestination(c));
    const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
    const run = h('button', { type: 'button', class: 'btn requires-online', onclick: () => act(run, 'Demande…', () => api.runDbBackup(), 'Sauvegarde demandée : elle démarre dans quelques secondes.') }, icon('retry'), 'Sauvegarder maintenant');
    const form = h('form', {},
      h('div', { class: 'field field-check' }, local, h('label', { for: local.id }, 'Copie automatique sur la machine locale')),
      h('p', { class: 'help', id: 'bk-local-help' }, 'Dossier /srv/DB_PGSQL/BACKUP du serveur de la base. S’ajoute à la réplique.'),
      h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Copie automatique vers une autre destination')),
      field('Fréquence', select('bk-mode', c.mode, [['daily', 'Certains jours, à heure fixe'], ['hours', 'Plusieurs fois par jour']], (v) => { c.mode = v; draw(); })),
      c.mode === 'hours' ? field('Toutes les', select('bk-hours', c.every_hours, [1, 2, 3, 4, 6, 8, 12].map((n) => [n, `${n} h`]), (v) => { c.every_hours = v; }))
        : [field('Heure', time, `Fuseau horaire : ${c.timezone}`), h('fieldset', {}, h('legend', {}, 'Jours'), days)],
      destination,
      field('Sauvegardes planifiées à garder', keep, 'Les plus anciennes sont supprimées. Celles lancées à la main restent jusqu’à leur suppression.'),
      msg, h('div', { class: 'actions' }, save, run));
    replace(destination,
      field('Où sauvegarder', select('bk-dest', c.destination, [['storage', 'Stockage SMB ou NFS monté en écriture'], ['target', 'Destination SFTP, FTPS, FTP ou S3']], (v) => { c.destination = v; draw(); })),
      field(onTarget ? 'Destination' : 'Stockage', select('bk-choice', onTarget ? c.target_id : c.storage_id, [['', choices.length ? 'Choisir…' : 'Aucun disponible'], ...choices.map((x) => [x.id, x.name])],
        (v) => { if (onTarget) c.target_id = v; else c.storage_id = v; }),
      onTarget ? 'À déclarer et à tester dans « Destinations », sur cette page.' : 'Stockages en lecture et écriture de la page Stockages.'),
      field('Dossier', folder, 'Créé s’il n’existe pas. Sur un stockage, il n’est pas indexé comme média.'));
    showDestination();
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      await act(save, 'Enregistrement…', () => api.saveDbBackup(backupPayload(c)), 'Sauvegardes de la base : réglages enregistrés.', false);
    });
    replace(card, title(),
      h('p', { class: 'help' }, 'Copie complète et vérifiée de la base : comptes, métadonnées, workflows, réglages. Les médias n’y sont pas. '
        + 'Choisissez une destination hors du serveur, et gardez à part la clé MAM_SECRET_KEY : sans elle, les secrets enregistrés sont illisibles après une restauration.'),
      status, form, h('h3', {}, 'Dernières sauvegardes'), list, restore.node);
  };
  api.dbBackup(signal).then((out) => { data = out; c = { ...out.config }; draw(); history(); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les sauvegardes de la base' })); });
  signal.addEventListener('abort', () => clearTimeout(timer));
  return card;
}
