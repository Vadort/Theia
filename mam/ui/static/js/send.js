// « Send to » : envoi d'un média vers un stockage de playout (étiquette ply), depuis sa fiche.
// Bouton « Send to » (dialogue : destination, sous-dossier, nom du fichier, ce qui sera envoyé), puis suivi des envois
// (en attente, en cours, terminé, en échec) avec détails et relance. Droits et anti-écrasement vérifiés par l'API ;
// l'interface explique et propose : remplacer explicitement, ou utiliser le nom libre suggéré.
// Subclip : le même dialogue (`open(subclip)`) envoie le segment IN/OUT ; l'envoi produit alors un fichier physique.
import { announce, busy, formMessage, h, markInvalid, openDialog, replace, stateBox } from './dom.js';
import { icon } from './icons.js';
import { formatBytes, formatDate } from './format.js';
import { formatTimecode } from './player.js';

const BADGE = { pending: 'pending', processing: 'processing', done: 'ready', failed: 'failed' };
const ACTIVE = new Set(['pending', 'processing']);
const NAME_RE = /^[\p{L}\p{N}_ .,()+@&'-]+$/u;

/** Contrôle du nom de fichier, identique à l'API (fonction pure, testée). Renvoie un message, ou null. */
export function filenameProblem(name) {
  const v = (name || '').trim();
  if (!v) return 'Saisissez le nom du fichier.';
  if (v.length > 200) return 'Nom de 200 caractères au plus.';
  if (v.startsWith('.')) return 'Le nom ne peut pas commencer par un point (fichier caché).';
  if (!NAME_RE.test(v)) return 'Caractères autorisés : lettres, chiffres, espaces et _ . , - ( ) + @ & \'';
  return null;
}

/** Phrase décrivant la livraison (fonction pure, testée) : profil PAD appliqué et déroulement. */
export function sourceText(source) {
  if (!source) return '';
  return `Livraison au profil ${source.label}. ${source.text}`;
}

/** Mode de livraison lisible (fonction pure, testée). */
export const MODE_LABELS = { copy: 'copie sans transcodage (média déjà conforme)', transcode: 'transcodage direct vers le stockage',
  pivot: 'livraison au format pivot (produit si nécessaire)' };

/** Résumé du contrôle de conformité (fonction pure, testée). */
export function qcSummary(qc) {
  if (!qc) return null;
  const failed = qc.checks.filter((c) => !c.ok);
  return qc.conform ? `Conforme : ${qc.checks.length} contrôle${qc.checks.length > 1 ? 's' : ''} réussi${qc.checks.length > 1 ? 's' : ''}`
    : `Non conforme : ${failed.map((c) => c.label).join(', ')}`;
}

/** Libellé d'une destination : nom, protocole, espace libre ou attente de connexion (fonction pure, testée). */
export const targetLabel = (t) => `${t.name} — ${t.protocol.toUpperCase()}${t.state === 'mounted'
  ? (t.free_bytes != null ? ` · ${formatBytes(t.free_bytes)} libres` : '') : ' · non monté (l’envoi attendra la connexion)'}`;

/** Moteur de l'analyse EBU R 103 d'un envoi (GPU OpenCL ou CPU), et retour au CPU après un échec du GPU. */
export function analysisText(a) {
  if (!a) return null;
  return `Analyse EBU R 103 : ${a.label}${a.fallback ? ` — ${a.fallback}` : ''}${!a.fallback && a.engine === 'cpu' && a.reason ? ` (${a.reason})` : ''}.`;
}

/** Segment livré par un envoi de subclip (fonction pure, testée), ou null pour le média entier. */
export function clipText(s, fps = 25) {
  if (s?.clip_in == null || s?.clip_out == null) return null;
  return `subclip${s.clip_title ? ` « ${s.clip_title} »` : ''} : ${formatTimecode(s.clip_in, fps)} → ${formatTimecode(s.clip_out, fps)}`;
}

export function sendSection({ api, asset, signal, onMessage, fps = 25 }) {
  let current = asset;
  let sends = [];
  let timer = null;
  let loadError = null;
  const list = h('div', { 'aria-live': 'polite' });
  const node = h('div', {}, list);

  const button = h('button', { type: 'button', class: 'btn requires-online', id: 'send-to-open', 'aria-haspopup': 'dialog',
    title: 'Envoyer ce média vers un stockage de playout' }, icon('send'), 'Send to');
  button.addEventListener('click', () => openSendDialog(null));

  const load = async () => {
    clearTimeout(timer);
    try {
      sends = await api.assetSends(current.id, signal);
      loadError = null;
    } catch (err) {
      if (signal?.aborted) return;
      loadError = err;
    }
    draw();
    if (sends.some((s) => ACTIVE.has(s.status)) && !signal?.aborted) timer = setTimeout(load, document.hidden ? 10000 : 3000);
  };

  const draw = () => {
    if (loadError) {
      replace(list, stateBox({ kind: 'error', title: 'Envois indisponibles', message: loadError.message,
        actions: [h('button', { type: 'button', class: 'btn btn-small', onclick: load }, 'Réessayer')] }));
      return;
    }
    if (!sends.length) {
      replace(list, h('p', { class: 'help' }, 'Aucun envoi. « Send to » copie ce média, au format pivot, vers un stockage de playout.'));
      return;
    }
    replace(list, h('ul', { class: 'send-list' }, sends.map(sendItem)));
  };

  const sendItem = (s) => {
    const retry = s.can_retry ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-send': s.id,
      onclick: (e) => retrySend(s, e.currentTarget) }, icon('retry', { size: 14 }), 'Relancer') : null;
    return h('li', { class: `send-item is-${s.status}` },
      h('div', { class: 'send-head' },
        h('span', { class: `badge badge-${BADGE[s.status] || 'pending'}` }, s.status_label),
        h('strong', { class: 'send-dest' }, `${s.storage_name || 'Stockage supprimé'} › `, h('span', { class: 'mono' }, s.path)),
        retry),
      s.status === 'processing' && s.progress != null
        ? h('div', { class: 'send-progress' }, h('progress', { max: '100', value: String(s.progress), 'aria-label': `Avancement de l’envoi de ${s.filename}` }),
          h('span', { class: 'num' }, `${s.progress} %`), h('span', {}, s.detail || '')) : null,
      h('p', { class: 'help' }, [clipText(s, fps), s.status === 'pending' ? s.detail : null, s.mode ? MODE_LABELS[s.mode] : null,
        s.overwrite ? 'remplacement confirmé' : null,
        s.finished_at ? `${s.status === 'done' ? 'terminé' : 'arrêté'} le ${formatDate(s.finished_at)}` : `demandé le ${formatDate(s.created_at)}`]
        .filter(Boolean).join(' · ')),
      s.error ? h('details', { class: 'send-error' }, h('summary', {}, 'Détails de l’échec'), h('p', {}, s.error),
        s.attempts ? h('p', { class: 'help' }, `${s.attempts} tentative${s.attempts > 1 ? 's' : ''}.`) : null) : null,
      s.qc ? qcReport(s.qc) : null);
  };

  // Rapport de conformité PAD : contrôles (attendu, mesuré, référence), corrections appliquées, notes et limites.
  const qcReport = (qc) => h('details', { class: `send-qc ${qc.conform ? 'is-ok' : 'is-ko'}`, open: !qc.conform },
    h('summary', {}, h('span', { class: `badge badge-${qc.conform ? 'ready' : 'failed'}` }, qc.conform ? 'Conforme' : 'Non conforme'),
      ` ${qcSummary(qc)}`),
    h('p', { class: 'help' }, qc.profile_label),
    qc.analysis ? h('p', { class: 'help qc-engine' }, analysisText(qc.analysis)) : null,
    h('div', { class: 'table-wrap' }, h('table', { class: 'qc-table' },
      h('caption', { class: 'visually-hidden' }, 'Contrôles de conformité'),
      h('thead', {}, h('tr', {}, ['Contrôle', 'Attendu', 'Mesuré', 'Résultat', 'Référence'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, qc.checks.map((c) => h('tr', { class: c.ok ? '' : 'is-ko' },
        h('th', { scope: 'row' }, c.label), h('td', {}, c.expected), h('td', { class: 'mono' }, c.actual),
        h('td', {}, h('span', { class: `badge badge-${c.ok ? 'ready' : 'failed'}` }, c.ok ? 'OK' : 'Non conforme')),
        h('td', { class: 'help' }, c.ref)))))),
    qc.corrections?.length ? h('div', {}, h('h4', {}, 'Corrections appliquées'), h('ul', {}, qc.corrections.map((x) => h('li', {}, x)))) : null,
    qc.notes?.length ? h('div', {}, h('h4', {}, 'Notes'), h('ul', {}, qc.notes.map((x) => h('li', {}, x)))) : null,
    h('div', {}, h('h4', {}, 'Non vérifié automatiquement'), h('ul', { class: 'help' }, qc.limits.map((x) => h('li', {}, x)))));

  // Conflit de nom (409 « exists ») : remplacer explicitement, ou utiliser le nom proposé.
  const conflictChoice = (info, { onReplace, onRename }) => h('div', { class: 'notice notice-warn send-conflict', role: 'alert' },
    h('p', {}, `${info.message}. Le fichier existant n’a pas été modifié.`),
    h('div', { class: 'actions' },
      info.suggestion ? h('button', { type: 'button', class: 'btn btn-primary', onclick: () => onRename(info.suggestion) },
        `Utiliser « ${info.suggestion} »`) : null,
      h('button', { type: 'button', class: 'btn btn-danger', onclick: onReplace }, 'Remplacer le fichier existant')));

  const retrySend = async (s, btn, body = {}) => {
    busy(btn, true, 'Relance…');
    try {
      await api.retrySend(s.id, body);
      onMessage('ok', `Envoi de « ${s.filename} » relancé.`);
      announce(`Envoi de ${s.filename} relancé.`);
      await load();
    } catch (err) {
      busy(btn, false);
      if (err.info?.code === 'exists') {
        btn.closest('.send-item').append(conflictChoice(err.info, {
          onReplace: () => retrySend(s, btn, { overwrite: true }),
          onRename: (name) => retrySend(s, btn, { filename: name }),
        }));
      } else {
        onMessage('error', `Relance impossible : ${err.message}`);
      }
    }
  };

  async function openSendDialog(subclip) {
    let dialog;
    const body = h('div', { class: 'send-dialog' }, h('div', { class: 'state state-loading', role: 'status' },
      h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, 'Chargement des destinations…')));
    const cancel = h('button', { type: 'button', class: 'btn', onclick: () => dialog.close('cancel') }, 'Annuler');
    const submit = h('button', { type: 'button', class: 'btn btn-primary requires-online', disabled: true }, 'Envoyer');
    dialog = openDialog({ title: subclip ? `Send to — subclip « ${subclip.title} »` : `Send to — « ${current.title} »`,
      body, actions: [cancel, submit] });
    let options;
    try {
      options = await api.sendOptions(current.id, signal, subclip?.id || null);
    } catch (err) {
      replace(body, stateBox({ kind: err.kind === 'forbidden' ? 'denied' : 'error', title: 'Envoi impossible', message: err.message }));
      cancel.focus();
      return;
    }
    if (!options.targets.length) {
      replace(body, stateBox({ kind: 'empty', title: 'Aucun stockage de playout accessible',
        message: 'Un administrateur doit ajouter un stockage SMB ou NFS en mode « Playout (étiquette ply) », et vous donner le droit de dépôt dans son dossier.' }));
      cancel.focus();
      return;
    }
    const fid = (n) => `send-${n}`;
    const target = h('select', { id: fid('target') }, options.targets.map((t) => h('option', { value: t.id }, targetLabel(t))));
    const subdir = h('input', { type: 'text', id: fid('subdir'), maxlength: '200', placeholder: 'ex. Antenne/JT', autocomplete: 'off' });
    const filename = h('input', { type: 'text', id: fid('filename'), maxlength: '200', value: options.default_filename, autocomplete: 'off', spellcheck: 'false' });
    const msg = h('div', { 'aria-live': 'polite' });
    const conflict = h('div');
    const fld = (label, input, help) => h('div', { class: 'field' }, h('label', { for: input.id }, label), input,
      help ? h('p', { class: 'help', id: `${input.id}-help` }, help) : null);
    subdir.setAttribute('aria-describedby', `${subdir.id}-help`);
    filename.setAttribute('aria-describedby', `${filename.id}-help`);
    replace(body,
      subclip ? h('p', { class: 'notice' }, `Seul le segment ${formatTimecode(subclip.tc_in, fps)} → `
        + `${formatTimecode(subclip.tc_out, fps)} de « ${current.title} » est livré : il est extrait pendant l’envoi, `
        + 'en fichier physique sur le stockage de playout (le subclip reste virtuel dans Theia).') : null,
      h('p', { class: 'notice' }, sourceText(options.source)),
      fld('Destination (stockage de playout)', target),
      fld('Sous-dossier (facultatif)', subdir, 'Créé s’il n’existe pas. Lettres, chiffres, espaces, _ . - @ ( ) +, séparés par /.'),
      fld('Nom du fichier', filename, 'Si un fichier porte déjà ce nom, Theia demande quoi faire : rien n’est écrasé sans confirmation.'),
      conflict, msg);
    submit.disabled = false;
    target.focus();

    const send = async (overwrite = false) => {
      replace(conflict);
      formMessage(msg, null, '');
      body.querySelectorAll('.field-error').forEach((x) => x.remove());
      body.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const problem = filenameProblem(filename.value);
      if (problem) { markInvalid(filename, problem); filename.focus(); return; }
      busy(submit, true, 'Envoi…');
      try {
        const job = await api.sendAsset(current.id, { storage_id: target.value, storage_subdir: subdir.value.trim() || null,
          filename: filename.value.trim(), overwrite, ...(subclip ? { subclip_id: subclip.id } : {}) });
        dialog.close('sent');
        const text = job.status === 'pending' && job.detail?.startsWith('en attente :')
          ? `Envoi de « ${job.filename} » programmé : ${job.detail.replace('en attente : ', '')}.`
          : `Envoi de « ${job.filename} » vers « ${job.storage_name} » lancé : suivi des étapes ci-dessous et dans la page Jobs (type « Send to »). Le fichier n’apparaît à destination qu’une fois conforme et vérifié.`;
        onMessage('ok', text);
        announce(text);
        await load();
      } catch (err) {
        busy(submit, false);
        if (err.info?.code === 'exists') {
          replace(conflict, conflictChoice(err.info, {
            onReplace: () => send(true),
            onRename: (name) => { filename.value = name; send(false); },
          }));
          conflict.querySelector('button')?.focus();
        } else if (err.fields) {
          const map = { filename, storage_subdir: subdir, storage_id: target };
          for (const [k, t] of Object.entries(err.fields)) if (map[k]) markInvalid(map[k], t);
          body.querySelector('[aria-invalid="true"]')?.focus();
        } else {
          formMessage(msg, 'error', err.message);
        }
      }
    };
    submit.addEventListener('click', () => send(false));
    body.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target.tagName === 'INPUT') { e.preventDefault(); send(false); } });
  }

  load();
  return {
    node,
    button,
    /** Ouvre le dialogue « Send to » pour un subclip de ce média (même fonction que le bouton). */
    open: (subclip) => openSendDialog(subclip),
    reload: () => load(),
    update(fresh) { current = fresh; },
    destroy() { clearTimeout(timer); },
  };
}
