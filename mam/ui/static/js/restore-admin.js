// Paramètres → « Sauvegardes de la base » : restaurer. La sauvegarde (historique ou fichier déposé) est préparée dans une base à
// part, puis comparée à la base actuelle ; rien ne change avant la confirmation. L'ancienne base est gardée (retour arrière).
import { announce, busy, confirmDialog, formMessage, h, openDialog, replace, stateBox } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';
import { startPolling } from './polling.js';

const WORD = 'Restaurer';
const COUNTS = { assets: 'Médias', folders: 'Dossiers', users: 'Utilisateurs', groups: 'Groupes', workflows: 'Workflows', subclips: 'Subclips',
  storages: 'Stockages', ingest_sources: 'Sources d’ingest' };
const WORKING = ['waiting', 'fetching', 'preparing', 'apply', 'applying', 'revert', 'cancel'];

export const isWorking = (state) => WORKING.includes(state?.status);
/** Échange en cours : plus d'annulation possible. */
export const isSwapping = (state) => ['apply', 'applying', 'revert'].includes(state?.status);

/** Lignes du tableau de comparaison. Fonction pure (testée). */
export const countRows = (preview) => preview.counts.map((c) => ({ label: COUNTS[c.what] || c.what, now: c.now, backup: c.backup, diff: c.backup - c.now }));

/** Ce qui change pour les médias et les jobs, en phrases. Fonction pure (testée). */
export function warnings(p) {
  const out = [];
  if (p.lost) out.push(p.lost === 1 ? '1 média ajouté depuis disparaîtra de Theia (son fichier reste dans le stockage).'
    : `${p.lost} médias ajoutés depuis disparaîtront de Theia (leurs fichiers restent dans le stockage).`);
  if (p.back) out.push(p.back === 1 ? '1 média supprimé depuis reviendra.' : `${p.back} médias supprimés depuis reviendront.`);
  if (p.back_without_file) out.push(p.back_without_file === 1 ? '1 média reviendra sans son fichier, déjà effacé.' : `${p.back_without_file} médias reviendront sans leur fichier, déjà effacé.`);
  if (p.running) out.push(p.running === 1 ? '1 job de workflow en cours sera perdu.' : `${p.running} jobs de workflow en cours seront perdus.`);
  if (p.upgraded) out.push('Cette sauvegarde vient d’une version antérieure de Theia : elle a été mise à niveau.');
  return out;
}

/** Fenêtre de confirmation : mot à saisir et mot de passe. `run({ word, password })` peut lever une erreur, affichée sur place. */
function confirmRestore({ title, consequences, run }) {
  const word = h('input', { type: 'text', id: 'rs-word', autocomplete: 'off', spellcheck: 'false' });
  const password = h('input', { type: 'password', id: 'rs-password', autocomplete: 'current-password' });
  const out = h('div', { 'aria-live': 'polite' });
  const ok = h('button', { type: 'submit', form: 'rs-confirm', class: 'btn btn-danger', disabled: true }, 'Remplacer la base');
  const sync = () => { ok.disabled = word.value.trim() !== WORD || !password.value; };
  word.addEventListener('input', sync);
  password.addEventListener('input', sync);
  const form = h('form', { id: 'rs-confirm' }, h('ul', { class: 'consequences' }, consequences.map((x) => h('li', {}, x))),
    h('div', { class: 'field' }, h('label', { for: 'rs-password' }, 'Votre mot de passe'), password),
    h('div', { class: 'field' }, h('label', { for: 'rs-word' }, 'Pour confirmer, saisissez ', h('strong', {}, `« ${WORD} »`)), word), out);
  const dialog = openDialog({ title, body: form, actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close('cancel') }, 'Annuler'), ok] });
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (ok.disabled) return;
    busy(ok, true, 'Vérification…');
    try { await run({ word: word.value.trim(), password: password.value }); dialog.close('confirm'); } catch (err) {
      formMessage(out, 'error', err.message);
      busy(ok, false);
    }
  });
  password.focus();
}

const CONSEQUENCES = ['Tout ce qui a été fait dans Theia depuis cette sauvegarde n’y sera plus.',
  'Comptes, mots de passe et jetons d’API redeviennent ceux de la sauvegarde ; tout le monde est déconnecté, vous aussi.',
  'La base actuelle est gardée : vous pourrez revenir en arrière.'];

export function restoreSection({ api, signal }) {
  const host = h('div', {});
  const msg = h('div', { 'aria-live': 'polite' });
  const kept = h('div', {});
  let state = null;
  let shown = null;
  let sending = null;                       // envoi du fichier en cours : { abort }
  let stopPolling = null;

  const update = (next) => {
    state = next;
    const key = JSON.stringify(next);
    if (key !== shown) { shown = key; draw(); }
    if (isWorking(state) || state.step) follow(); else { stopPolling?.(); stopPolling = null; }
  };
  const refresh = async () => update(await api.dbRestore(signal));
  const follow = () => { stopPolling ||= startPolling(refresh, { every: 2000, signal }); };
  const act = async (button, label, fn, done) => {
    busy(button, true, label);
    formMessage(msg, 'ok', '');
    try { update(await fn()); if (done) { formMessage(msg, 'ok', done); announce(done); } } catch (err) { formMessage(msg, 'error', err.message); }
    busy(button, false);
  };

  const send = async (file) => {
    if (!file || sending) return;
    const form = new FormData();
    form.append('file', file);
    const bar = h('progress', { max: '1', value: '0', 'aria-label': 'Envoi du fichier' });
    sending = api.uploadDbRestore(form, { onProgress: (p) => { bar.value = p; } });
    formMessage(msg, 'ok', '');
    replace(host, h('p', {}, `Envoi de « ${file.name} » (${formatBytes(file.size)})…`), bar,
      h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn', onclick: () => sending?.abort() }, 'Annuler')));
    let next = null;
    try { next = await sending.promise; } catch (err) { formMessage(msg, 'error', err.message); }
    sending = null;                          // avant de redessiner : draw() ne touche pas à un envoi en cours
    shown = null;
    if (next) update(next); else draw();
  };

  const picker = () => {
    const input = h('input', { type: 'file', id: 'rs-file', accept: '.dump', onchange: () => send(input.files?.[0]) });
    const zone = h('div', { class: 'dropzone' }, h('label', { for: 'rs-file' }, 'Glissez ici un fichier de sauvegarde (.dump), ou choisissez-le'), input,
      h('p', { class: 'help' }, 'Vous verrez d’abord ce qu’il contient : rien n’est remplacé sans votre confirmation.'));
    ['dragenter', 'dragover'].forEach((t) => zone.addEventListener(t, (e) => { e.preventDefault(); zone.classList.add('drag'); }));
    ['dragleave', 'drop'].forEach((t) => zone.addEventListener(t, () => zone.classList.remove('drag')));
    zone.addEventListener('drop', (e) => { e.preventDefault(); send(e.dataTransfer.files?.[0]); });
    return zone;
  };

  const cancel = (label) => {
    const b = h('button', { type: 'button', class: 'btn', onclick: () => act(b, 'Annulation…', () => api.cancelDbRestore()) }, label);
    return b;
  };

  const preview = (p) => {
    const list = warnings(p);
    return h('div', { class: 'rs-preview' },
      h('h4', {}, `Aperçu : ${state.name}`),
      h('p', {}, 'Sauvegarde du ', h('strong', {}, p.made_at ? formatDate(p.made_at) : 'date inconnue'),
        p.last_activity ? ` · dernière action enregistrée : ${formatDate(p.last_activity)}` : ''),
      h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Contenu de la base actuelle et de la sauvegarde'),
        h('thead', {}, h('tr', {}, ['Contenu', 'Aujourd’hui', 'Dans la sauvegarde', 'Écart'].map((x) => h('th', { scope: 'col' }, x)))),
        h('tbody', {}, countRows(p).map((r) => h('tr', {}, h('th', { scope: 'row' }, r.label), h('td', {}, String(r.now)), h('td', {}, String(r.backup)),
          h('td', {}, r.diff ? h('strong', {}, r.diff > 0 ? `+${r.diff}` : `−${-r.diff}`) : '='))))),
      ),
      list.length ? h('ul', {}, list.map((x) => h('li', {}, x))) : h('p', {}, 'Mêmes médias qu’aujourd’hui.'),
      p.lost_sample.length ? h('details', {}, h('summary', {}, 'Médias qui disparaîtront'),
        h('ul', {}, p.lost_sample.map((a) => h('li', {}, a.title, ' ', h('span', { class: 'muted mono' }, a.code)))),
        p.lost > p.lost_sample.length ? h('p', { class: 'muted' }, `${p.lost_sample.length} affichés sur ${p.lost}.`) : null) : null,
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn btn-danger requires-online', id: 'rs-apply', onclick: () => confirmRestore({ title: 'Restaurer cette sauvegarde ?', consequences: CONSEQUENCES,
          run: async (body) => update(await api.applyDbRestore({ ...body, id: state.id })) }) }, 'Restaurer cette sauvegarde'),
        cancel('Abandonner')));
  };

  function draw() {
    if (sending) return;
    const s = state;
    if (isWorking(s)) {
      replace(host, stateBox({ kind: 'loading', title: isSwapping(s) ? 'Remplacement de la base…' : s.status === 'cancel' ? 'Annulation…' : 'Préparation de l’aperçu…',
        message: isSwapping(s) ? 'Theia est interrompu quelques secondes, puis vous devrez vous reconnecter.' : [s.name, s.step].filter(Boolean).join(' — '),
        actions: isSwapping(s) || s.status === 'cancel' ? [] : [cancel('Annuler')] }));
    } else if (s.status === 'ready') replace(host, preview(s.preview));
    else {
      replace(host, s.status === 'failed' ? stateBox({ kind: 'error', title: 'Restauration impossible', message: `${s.error} La base actuelle n’a pas été modifiée.` }) : null,
        s.status === 'done' ? stateBox({ kind: s.error ? 'error' : 'info', title: s.action === 'revert' ? 'Retour à l’ancienne base effectué' : 'Base restaurée',
          message: s.error || (s.step ? 'La recherche est en cours de reconstruction.' : s.name) }) : null,
        picker());
    }
    const locked = isWorking(s) || s.status === 'ready';
    replace(kept, s.previous.length ? [h('h4', {}, 'Anciennes bases gardées'),
      h('p', { class: 'help' }, 'Gardées après une restauration. Supprimez-les une fois tout vérifié : elles occupent le disque du serveur.'),
      h('ul', { class: 'rs-kept' }, s.previous.map((b) => {
        const del = h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', disabled: locked ? true : null, onclick: async () => {
          if (await confirmDialog({ title: 'Supprimer cette ancienne base ?', confirmLabel: 'Supprimer', consequences: ['Le retour en arrière ne sera plus possible.'] })) {
            act(del, 'Suppression…', () => api.deletePreviousDb(b.name), 'Ancienne base supprimée.');
          }
        } }, icon('trash'), 'Supprimer');
        return h('li', {}, `Base remplacée le ${formatDate(b.created_at)} · ${formatBytes(b.size)} `,
          h('button', { type: 'button', class: 'btn btn-small requires-online', disabled: locked ? true : null, onclick: () => confirmRestore({ title: 'Revenir à cette ancienne base ?',
            consequences: ['Tout ce qui a été fait depuis la restauration n’y sera plus.', 'Tout le monde peut devoir se reconnecter.', 'La base actuelle est gardée à son tour.'],
            run: async (body) => update(await api.revertDbRestore({ ...body, name: b.name })) }) }, icon('retry'), 'Revenir en arrière'), ' ', del);
      }))] : null);
  }

  const node = h('section', { 'aria-labelledby': 'h-db-restore' }, h('h3', { id: 'h-db-restore' }, 'Restaurer'), msg, host, kept);
  refresh().catch((err) => { if (!signal.aborted) formMessage(msg, 'error', err.message); });
  return { node,
    /** Bouton « Restaurer » d'une sauvegarde de l'historique. */
    async prepare(backup, button) {
      await act(button, 'Préparation…', () => api.prepareDbRestore(backup.id));
      node.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } };
}
