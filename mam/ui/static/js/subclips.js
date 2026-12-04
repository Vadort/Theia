// Subclips de la fiche média : extraits virtuels IN/OUT d'une vidéo (aucun fichier, aucun réencodage).
// Points posés au lecteur (touches I / O, ou boutons) ou saisis en timecode ; liste avec lecture du segment dans le
// lecteur, modification, suppression et « Send to » (la fonction d'envoi existante : seul l'envoi produit un fichier
// physique du segment). Droits revérifiés par l'API : lecture pour voir, modification du dossier pour écrire.
import { announce, busy, confirmDialog, formMessage, h, loadingState, markInvalid, replace, stateBox } from './dom.js';
import { icon } from './icons.js';
import { formatDuration } from './format.js';
import { formatTimecode } from './player.js';

const TC_RE = /^(\d{1,2}):([0-5]\d):([0-5]\d)[:;.](\d{1,2})$/;

/** Timecode HH:MM:SS:II → secondes (début de l'image), ou null s'il est invalide (fonction pure, testée). */
export function parseTimecode(text, fps = 25) {
  const m = TC_RE.exec((text || '').trim());
  if (!m) return null;
  const base = Math.max(1, Math.round(fps || 25));
  const [hh, mm, ss, ff] = m.slice(1).map(Number);
  if (ff >= base) return null;
  // Arrondi à la milliseconde supérieure : formatTimecode (troncature) redonne la même image, à 25 comme à 29,97 i/s.
  return Math.ceil((((hh * 3600 + mm * 60 + ss) * base + ff) / (fps || 25)) * 1000 - 1e-6) / 1000;
}

/** Problème d'un segment (même règle que l'API), ou null (fonction pure, testée). */
export function rangeProblem(tcIn, tcOut, duration, fps = 25) {
  if (tcIn == null) return { field: 'in', text: 'Point d’entrée invalide : format HH:MM:SS:II.' };
  if (tcOut == null) return { field: 'out', text: 'Point de sortie invalide : format HH:MM:SS:II.' };
  if (tcOut - tcIn < 1 / (fps || 25) - 1e-6) return { field: 'out', text: 'Le point de sortie doit suivre le point d’entrée d’au moins une image.' };
  if (duration && tcOut > duration + 0.001) return { field: 'out', text: `Le point de sortie dépasse la durée du média (${formatTimecode(duration, fps)}).` };
  return null;
}

export function subclipSection({ api, asset, signal, fps = 25, canEdit, canSend, getVideo, onSend, onMessage }) {
  let clips = null;
  let loadError = null;
  let editing = null;                  // subclip en cours de modification (formulaire), ou null
  let stopPlayback = null;
  const duration = asset.duration_seconds || null;
  const list = h('div', { 'aria-live': 'polite' }, loadingState('Chargement des subclips…'));
  const msg = h('div', { 'aria-live': 'polite' });
  const say = (kind, text) => { formMessage(msg, kind, text); if (kind === 'ok') announce(text); };

  // --- Formulaire (droit de modification) -----------------------------------------------------------
  const fid = (n) => `subclip-${n}`;
  const title = h('input', { type: 'text', id: fid('title'), maxlength: '255', autocomplete: 'off', placeholder: 'ex. Interview — réponse 2' });
  const tcIn = h('input', { type: 'text', id: fid('in'), class: 'mono tc-input', inputmode: 'numeric', autocomplete: 'off',
    placeholder: '00:00:00:00', 'aria-describedby': fid('help') });
  const tcOut = h('input', { type: 'text', id: fid('out'), class: 'mono tc-input', inputmode: 'numeric', autocomplete: 'off',
    placeholder: '00:00:00:00', 'aria-describedby': fid('help') });
  const markBtn = (which, input) => h('button', { type: 'button', class: 'btn btn-small', title: `Position du lecteur (touche ${which === 'in' ? 'I' : 'O'})`,
    onclick: () => mark(which) }, which === 'in' ? 'IN' : 'OUT', h('kbd', {}, which === 'in' ? 'I' : 'O'));
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le subclip');
  const cancelEdit = h('button', { type: 'button', class: 'btn', hidden: true, onclick: () => resetForm() }, 'Annuler la modification');
  const fld = (label, input, extra) => h('div', { class: 'field' }, h('label', { for: input.id }, label),
    extra ? h('div', { class: 'tc-field' }, input, extra) : input);
  const form = canEdit ? h('form', { class: 'subclip-form', 'aria-label': 'Nouveau subclip' },
    h('div', { class: 'form-row' },
      fld('Point d’entrée (IN)', tcIn, markBtn('in', tcIn)),
      fld('Point de sortie (OUT)', tcOut, markBtn('out', tcOut)),
      fld('Titre', title)),
    h('p', { class: 'help', id: fid('help') }, `Timecode HH:MM:SS:II (${String(fps).replace('.', ',')} i/s). Dans le lecteur, `,
      h('kbd', {}, 'I'), ' et ', h('kbd', {}, 'O'), ' posent les points à l’image affichée. Le subclip est virtuel : aucun fichier n’est créé ; « Send to » produit le fichier du segment.'),
    h('div', { class: 'actions' }, submit, cancelEdit)) : null;

  const mark = (which, time) => {
    if (!form) return;
    const t = time ?? getVideo()?.currentTime;
    if (t == null || !Number.isFinite(t)) { say('error', 'Lecteur indisponible : saisissez le timecode.'); return; }
    const input = which === 'in' ? tcIn : tcOut;
    input.value = formatTimecode(t, fps);
    input.removeAttribute('aria-invalid');
    announce(`Point ${which === 'in' ? 'd’entrée' : 'de sortie'} : ${input.value}`);
  };
  const onMark = (e) => { if (form?.isConnected) mark(e.detail.which, e.detail.time); };
  document.addEventListener('player-mark', onMark);

  const resetForm = () => {
    editing = null;
    if (!form) return;
    form.reset();
    form.setAttribute('aria-label', 'Nouveau subclip');
    replace(submit, 'Créer le subclip');
    cancelEdit.hidden = true;
    form.querySelectorAll('.field-error').forEach((x) => x.remove());
    form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
  };

  form?.addEventListener('submit', async (e) => {
    e.preventDefault();
    form.querySelectorAll('.field-error').forEach((x) => x.remove());
    form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
    formMessage(msg, null, '');
    const a = parseTimecode(tcIn.value, fps);
    const b = parseTimecode(tcOut.value, fps);
    const problem = rangeProblem(a, b, duration, fps);
    if (problem) { const input = problem.field === 'in' ? tcIn : tcOut; markInvalid(input, problem.text); input.focus(); return; }
    const name = title.value.trim() || `${asset.title} — ${formatTimecode(a, fps)}`;
    busy(submit, true, editing ? 'Enregistrement…' : 'Création…');
    try {
      const body = { title: name, tc_in: a, tc_out: b };
      const saved = editing ? await api.updateSubclip(editing.id, body) : await api.createSubclip(asset.id, body);
      busy(submit, false);
      say('ok', `${editing ? 'Subclip modifié' : 'Subclip créé'} : « ${saved.title} » (${formatTimecode(saved.tc_in, fps)} → ${formatTimecode(saved.tc_out, fps)}).`);
      resetForm();
      await load();
    } catch (err) {
      busy(submit, false);
      if (err.fields) {
        const map = { tc_in: tcIn, tc_out: tcOut, title };
        let marked = false;
        for (const [k, t] of Object.entries(err.fields)) if (map[k]) { markInvalid(map[k], t); marked = true; }
        if (marked) { form.querySelector('[aria-invalid="true"]')?.focus(); return; }
      }
      say('error', err.info?.code === 'duplicate' ? `${err.info.message}.` : `Enregistrement impossible : ${err.message}`);
    }
  });

  // --- Liste ---------------------------------------------------------------------------------------
  const play = (c) => {
    const video = getVideo();
    if (!video) { say('error', 'Aperçu vidéo indisponible : le proxy n’est pas encore prêt.'); return; }
    stopPlayback?.();
    const onTime = () => { if (video.currentTime >= c.tc_out) { video.pause(); video.currentTime = c.tc_out; stopPlayback?.(); } };
    stopPlayback = () => { video.removeEventListener('timeupdate', onTime); stopPlayback = null; };
    video.currentTime = c.tc_in;
    video.addEventListener('timeupdate', onTime);
    video.play().catch(() => {});
    video.scrollIntoView?.({ block: 'nearest' });
  };

  const edit = (c) => {
    if (!form) return;
    editing = c;
    title.value = c.title;
    tcIn.value = formatTimecode(c.tc_in, fps);
    tcOut.value = formatTimecode(c.tc_out, fps);
    form.setAttribute('aria-label', `Modifier le subclip « ${c.title} »`);
    replace(submit, 'Enregistrer les modifications');
    cancelEdit.hidden = false;
    tcIn.focus();
  };

  const remove = async (c, btn) => {
    const ok = await confirmDialog({ title: `Supprimer le subclip « ${c.title} » ?`,
      consequences: ['Le média d’origine n’est pas modifié (le subclip n’a pas de fichier propre).',
        'Les envois déjà demandés et les fichiers déjà livrés sur les stockages de playout sont conservés.'],
      confirmLabel: 'Supprimer le subclip' });
    if (!ok) return;
    busy(btn, true, 'Suppression…');
    try {
      await api.deleteSubclip(c.id);
      if (editing?.id === c.id) resetForm();
      say('ok', `Subclip « ${c.title} » supprimé.`);
      await load();
    } catch (err) { busy(btn, false); say('error', `Suppression impossible : ${err.message}`); }
  };

  const item = (c) => h('li', { class: 'subclip-item' },
    h('div', { class: 'subclip-head' },
      h('strong', {}, c.title),
      h('span', { class: 'mono subclip-range' }, `${formatTimecode(c.tc_in, fps)} → ${formatTimecode(c.tc_out, fps)}`),
      h('span', { class: 'help' }, formatDuration(c.duration))),
    h('div', { class: 'actions subclip-actions', role: 'group', 'aria-label': `Actions sur le subclip « ${c.title} »` },
      h('button', { type: 'button', class: 'btn btn-small', onclick: () => play(c), 'aria-label': `Lire le subclip « ${c.title} »` },
        icon('play', { size: 14 }), 'Lire'),
      canSend ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-haspopup': 'dialog',
        onclick: () => onSend(c), 'aria-label': `Send to — subclip « ${c.title} »` }, icon('send', { size: 14 }), 'Send to') : null,
      canEdit ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => edit(c), 'aria-label': `Modifier le subclip « ${c.title} »` }, icon('edit', { size: 14 }), 'Modifier') : null,
      canEdit ? h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online', 'aria-label': `Supprimer le subclip « ${c.title} »`,
        onclick: (e) => remove(c, e.currentTarget) }, icon('trash', { size: 14 }), 'Supprimer') : null));

  const draw = () => {
    if (loadError) {
      replace(list, stateBox({ kind: loadError.kind === 'forbidden' ? 'denied' : 'error', title: 'Subclips indisponibles', message: loadError.message,
        actions: [h('button', { type: 'button', class: 'btn btn-small', onclick: load }, 'Réessayer')] }));
      return;
    }
    if (!clips.length) {
      replace(list, h('p', { class: 'help' }, canEdit ? 'Aucun subclip. Posez un point d’entrée et un point de sortie, puis « Créer le subclip ».'
        : 'Aucun subclip pour ce média.'));
      return;
    }
    replace(list, h('ul', { class: 'subclip-list' }, clips.map(item)));
  };

  async function load() {
    try { clips = await api.subclips(asset.id, signal); loadError = null; } catch (err) {
      if (signal?.aborted) return;
      loadError = err;
    }
    draw();
  }

  load();
  return {
    node: h('div', { class: 'subclips' }, form, msg, list),
    editing: () => Boolean(editing) || Boolean(form && (document.activeElement && form.contains(document.activeElement))),
    destroy() { stopPlayback?.(); document.removeEventListener('player-mark', onMark); },
  };
}
