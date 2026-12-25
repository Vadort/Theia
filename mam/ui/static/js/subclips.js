// Subclips de la fiche média : extraits virtuels IN/OUT d'une vidéo (aucun fichier, aucun réencodage).
// Points posés au lecteur — touches I / O en lecture comme à l'arrêt, boutons, drapeaux déplaçables de la timeline
// (markers.js) — ou saisis en timecode ; liste des subclips (aussi tracés sur la timeline) avec lecture du segment,
// modification, suppression et « Send to » (la fonction d'envoi existante : seul l'envoi produit un fichier).
// Droits revérifiés par l'API : lecture pour voir, modification du dossier pour écrire.
import { announce, busy, confirmDialog, formMessage, h, loadingState, markInvalid, replace, stateBox } from './dom.js';
import { icon } from './icons.js';
import { formatTimecode } from './player.js';
import { mediaUrl } from './api.js';
import { mediaToken } from './store.js';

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
  if (tcIn == null) return { field: 'in', text: 'Point d’entrée manquant ou invalide : touche I, ou timecode HH:MM:SS:II.' };
  if (tcOut == null) return { field: 'out', text: 'Point de sortie manquant ou invalide : touche O, ou timecode HH:MM:SS:II.' };
  if (tcOut - tcIn < 1 / (fps || 25) - 1e-6) return { field: 'out', text: 'Le point de sortie doit suivre le point d’entrée d’au moins une image.' };
  if (duration && tcOut > duration + 0.001) return { field: 'out', text: `Le point de sortie dépasse la durée du média (${formatTimecode(duration, fps)}).` };
  return null;
}

/** Durée IN→OUT affichée (timecode), ou « — » (fonction pure, testée). */
export function rangeDuration(tcIn, tcOut, fps = 25) {
  if (tcIn == null || tcOut == null || tcOut <= tcIn) return '—';
  return formatTimecode(tcOut - tcIn + 1e-6, fps);
}

export function subclipSection({ api, asset, signal, fps = 25, canEdit, canSend, getMarkers, onSend, onWorkflow = null }) {
  let clips = null;
  let loadError = null;
  let editing = null;                  // subclip en cours de modification, ou null
  const duration = asset.duration_seconds || null;
  const tc = (t) => formatTimecode(t, fps);
  const list = h('div', { 'aria-live': 'polite' }, loadingState('Chargement des subclips…'));
  const msg = h('div', { 'aria-live': 'polite' });
  const say = (kind, text) => { formMessage(msg, kind, text); if (kind === 'ok') announce(text); };
  const markers = () => getMarkers?.() || null;

  // --- Points IN / OUT (droit de modification) -------------------------------------------------------
  const fid = (n) => `subclip-${n}`;
  const tcInput = (which) => h('input', { type: 'text', id: fid(which), class: 'mono tc-input', inputmode: 'numeric', autocomplete: 'off',
    spellcheck: 'false', placeholder: '--:--:--:--', 'data-mark-keys': '', 'aria-describedby': fid('help') });
  const tcIn = tcInput('in');
  const tcOut = tcInput('out');
  const durOut = h('output', { class: 'mono mark-dur-value', id: fid('dur') }, '—');
  const title = h('input', { type: 'text', id: fid('title'), maxlength: '255', autocomplete: 'off', placeholder: 'ex. Interview — réponse 2' });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le subclip');
  const cancelEdit = h('button', { type: 'button', class: 'btn', hidden: true, onclick: () => resetForm() }, 'Annuler la modification');
  const modeLabel = h('span', { class: 'subclip-mode' }, 'Nouveau subclip');

  const markCard = (which, input) => {
    const isIn = which === 'in';
    const what = isIn ? 'd’entrée' : 'de sortie';
    return h('div', { class: `mark-card mark-${which}` },
      h('label', { for: input.id, class: 'mark-label' }, h('span', { class: `tl-flag-icon ${which}`, 'aria-hidden': 'true' }),
        isIn ? 'IN' : 'OUT', h('span', { class: 'visually-hidden' }, isIn ? ' (point d’entrée)' : ' (point de sortie)')),
      input,
      h('div', { class: 'mark-btns' },
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => mark(which), 'data-mark': which,
          title: `Poser le point ${what} à l’image affichée` }, 'Marquer', h('kbd', {}, isIn ? 'I' : 'O')),
        h('button', { type: 'button', class: 'btn btn-small btn-ghost', onclick: () => goto(which),
          title: `Aller au point ${what}` }, 'Aller', h('kbd', {}, isIn ? '⇧I' : '⇧O'))));
  };

  const form = canEdit ? h('form', { class: 'subclip-editor', 'aria-label': 'Nouveau subclip', novalidate: true },
    h('div', { class: 'subclip-editor-head' }, modeLabel,
      h('span', { class: 'help', id: fid('help') }, 'Touches ', h('kbd', {}, 'I'), ' / ', h('kbd', {}, 'O'),
        ' en lecture ou à l’arrêt, ou glissez les drapeaux sur la timeline du lecteur.')),
    h('div', { class: 'mark-panel' },
      markCard('in', tcIn), markCard('out', tcOut),
      h('div', { class: 'mark-card mark-duration' }, h('span', { class: 'mark-label' }, 'Durée'), durOut,
        h('div', { class: 'mark-btns' },
          h('button', { type: 'button', class: 'btn btn-small', onclick: () => playMarks() }, icon('play', { size: 14 }), 'Lire IN → OUT'),
          h('button', { type: 'button', class: 'btn btn-small btn-ghost', onclick: () => clearMarks() }, 'Effacer')))),
    h('div', { class: 'subclip-save' },
      h('div', { class: 'field' }, h('label', { for: title.id }, 'Titre du subclip'), title),
      h('div', { class: 'actions' }, submit, cancelEdit))) : null;

  const readFields = () => ({ a: parseTimecode(tcIn.value, fps), b: parseTimecode(tcOut.value, fps) });
  const refreshDuration = () => { const { a, b } = readFields(); durOut.textContent = rangeDuration(a, b, fps); };
  const pushToTimeline = () => { const { a, b } = readFields(); markers()?.set(a, b); refreshDuration(); };
  const clearInvalid = () => {
    form?.querySelectorAll('.field-error').forEach((x) => x.remove());
    form?.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
  };

  const mark = (which) => {
    const m = markers();
    if (!m) { say('error', 'Lecteur indisponible (proxy pas encore prêt) : saisissez le timecode.'); return; }
    pushToTimeline();                               // garde l'autre point saisi à la main
    m.mark(which);                                  // émet player-marks → champs mis à jour (onMarks)
  };
  const goto = (which) => {
    const m = markers();
    if (!m) return;
    pushToTimeline();
    if (!m.goto(which)) say('error', `Aucun point ${which === 'in' ? 'd’entrée' : 'de sortie'} posé.`);
  };
  const playMarks = () => {
    const { a, b } = readFields();
    const problem = rangeProblem(a, b, duration, fps);
    if (problem) { say('error', problem.text); return; }
    play({ tc_in: a, tc_out: b });
  };
  const clearMarks = () => { tcIn.value = ''; tcOut.value = ''; clearInvalid(); markers()?.clear(); refreshDuration(); };

  const onMarks = (e) => {
    if (!form?.isConnected) return;
    const { tcIn: a, tcOut: b } = e.detail;
    tcIn.value = a == null ? '' : tc(a);
    tcOut.value = b == null ? '' : tc(b);
    clearInvalid();
    refreshDuration();
    for (const [el, v] of [[tcIn, a], [tcOut, b]]) {
      if (v == null) continue;
      el.classList.remove('is-set');
      void el.offsetWidth;                          // relance l'animation de confirmation
      el.classList.add('is-set');
    }
    if (a != null || b != null) announce([a != null ? `IN ${tc(a)}` : null, b != null ? `OUT ${tc(b)}` : null].filter(Boolean).join(', '));
  };
  document.addEventListener('player-marks', onMarks);
  for (const input of [tcIn, tcOut]) {
    input.addEventListener('change', pushToTimeline);
    input.addEventListener('input', refreshDuration);
  }

  const resetForm = () => {
    editing = null;
    if (!form) return;
    form.reset();
    clearInvalid();
    form.setAttribute('aria-label', 'Nouveau subclip');
    modeLabel.textContent = 'Nouveau subclip';
    form.classList.remove('is-editing');
    submit.textContent = 'Créer le subclip';
    cancelEdit.hidden = true;
    markers()?.set(null, null);
    refreshDuration();
    drawList();
  };

  form?.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearInvalid();
    formMessage(msg, null, '');
    const { a, b } = readFields();
    const problem = rangeProblem(a, b, duration, fps);
    if (problem) { const input = problem.field === 'in' ? tcIn : tcOut; markInvalid(input, problem.text); input.focus(); return; }
    const name = title.value.trim() || `${asset.title} — ${tc(a)}`;
    busy(submit, true, editing ? 'Enregistrement…' : 'Création…');
    try {
      const body = { title: name, tc_in: a, tc_out: b };
      const saved = editing ? await api.updateSubclip(editing.id, body) : await api.createSubclip(asset.id, body);
      busy(submit, false);
      say('ok', `${editing ? 'Subclip modifié' : 'Subclip créé'} : « ${saved.title} » (${tc(saved.tc_in)} → ${tc(saved.tc_out)}).`);
      resetForm();
      await load(saved.id);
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
    const m = markers();
    if (!m) { say('error', 'Aperçu vidéo indisponible : le proxy n’est pas encore prêt.'); return; }
    m.playRange(c.tc_in, c.tc_out);
  };

  const edit = (c) => {
    if (!form) return;
    editing = c;
    title.value = c.title;
    tcIn.value = tc(c.tc_in);
    tcOut.value = tc(c.tc_out);
    clearInvalid();
    pushToTimeline();
    markers()?.goto('in');
    form.setAttribute('aria-label', `Modifier le subclip « ${c.title} »`);
    modeLabel.textContent = `Modification de « ${c.title} »`;
    form.classList.add('is-editing');
    submit.textContent = 'Enregistrer les modifications';
    cancelEdit.hidden = false;
    drawList();
    tcIn.focus();
  };

  const remove = async (c, btn) => {
    const ok = await confirmDialog({ title: `Supprimer le subclip « ${c.title} » ?`,
      consequences: ['Sa fiche, son proxy, sa vignette et ses métadonnées sont supprimés ; le média d’origine et son fichier ne sont pas modifiés.',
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

  // Vignette du média enfant ; pas encore prête (subclip tout juste créé) : icône, puis nouvel essai pendant une minute.
  const thumb = (c) => {
    const box = h('span', { class: 'subclip-thumb', 'aria-hidden': 'true' });
    const symbol = icon('film', { size: 20 });
    const time = h('span', { class: 'subclip-dur mono' }, rangeDuration(c.tc_in, c.tc_out, fps));
    replace(box, symbol, time);
    let tries = 0;
    const load = async () => {
      if (signal?.aborted || (tries && !box.isConnected)) return;
      tries += 1;
      let token;
      try { token = await mediaToken(api); } catch { return; }
      const img = h('img', { src: `${mediaUrl(c.child_id, 'thumbnail', token)}&v=${encodeURIComponent(c.updated_at || '')}-${tries}`, alt: '', decoding: 'async' });
      img.addEventListener('load', () => replace(box, img, time));
      img.addEventListener('error', () => { if (tries < 12) setTimeout(load, 5000); });
    };
    if (c.child_id) load();
    return box;
  };

  const item = (c) => h('li', { class: `subclip-card${editing?.id === c.id ? ' is-editing' : ''}`, 'data-subclip': c.id },
    h(c.child_id ? 'a' : 'div', { class: 'subclip-open', ...(c.child_id ? { href: `#/assets/${c.child_id}`, title: 'Ouvrir la fiche du subclip' } : {}) },
      thumb(c),
      h('span', { class: 'subclip-body' },
        h('strong', { class: 'subclip-title' }, c.title),
        h('span', { class: 'subclip-range' },
          h('span', { class: 'tl-flag-icon in', 'aria-hidden': 'true' }), h('span', { class: 'mono' }, tc(c.tc_in)),
          h('span', {}, ' → '),
          h('span', { class: 'tl-flag-icon out', 'aria-hidden': 'true' }), h('span', { class: 'mono' }, tc(c.tc_out))))),
    h('div', { class: 'subclip-actions', role: 'group', 'aria-label': `Actions sur le subclip « ${c.title} »` },
      h('button', { type: 'button', class: 'btn btn-small', onclick: () => play(c), 'aria-label': `Lire le subclip « ${c.title} »` },
        icon('play', { size: 14 }), 'Lire'),
      canSend ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-haspopup': 'dialog',
        onclick: () => onSend(c), 'aria-label': `Send to — subclip « ${c.title} »` }, icon('send', { size: 14 }), 'Send to') : null,
      onWorkflow ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-haspopup': 'dialog',
        onclick: () => onWorkflow(c), 'aria-label': `Envoyer le subclip « ${c.title} » vers un workflow` }, icon('flow', { size: 14 }), 'Workflow') : null,
      canEdit ? h('button', { type: 'button', class: 'btn btn-small btn-ghost', onclick: () => edit(c), 'aria-label': `Modifier le subclip « ${c.title} »` },
        icon('edit', { size: 14 }), 'Modifier') : null,
      canEdit ? h('button', { type: 'button', class: 'btn btn-small btn-ghost subclip-delete requires-online', 'aria-label': `Supprimer le subclip « ${c.title} »`,
        title: 'Supprimer', onclick: (e) => remove(c, e.currentTarget) }, icon('trash', { size: 14 })) : null));

  function drawList(highlight) {
    if (clips == null) return;
    if (loadError) {
      replace(list, stateBox({ kind: loadError.kind === 'forbidden' ? 'denied' : 'error', title: 'Subclips indisponibles', message: loadError.message,
        actions: [h('button', { type: 'button', class: 'btn btn-small', onclick: () => load() }, 'Réessayer')] }));
      return;
    }
    markers()?.setClips(clips);
    if (!clips.length) {
      replace(list, h('p', { class: 'help subclip-empty' }, canEdit ? 'Aucun subclip. Posez IN et OUT (touches I et O), donnez un titre, puis « Créer le subclip ».'
        : 'Aucun subclip pour ce média.'));
      return;
    }
    replace(list, h('ol', { class: 'subclip-list', 'aria-label': `${clips.length} subclip${clips.length > 1 ? 's' : ''}` }, clips.map((c) => item(c))));
    if (highlight) list.querySelector(`[data-subclip="${highlight}"]`)?.classList.add('is-new');
  }

  async function load(highlight) {
    try { clips = await api.subclips(asset.id, signal); loadError = null; } catch (err) {
      if (signal?.aborted) return;
      clips = clips || [];
      loadError = err;
    }
    drawList(highlight);
  }

  load();
  return {
    node: h('div', { class: 'subclips' }, form, msg, h('h3', { class: 'subclip-list-title' }, 'Subclips du média'), list),
    editing: () => Boolean(editing) || Boolean(form && document.activeElement && form.contains(document.activeElement)),
    /** Lecteur recréé (aperçu rechargé) : reporte les points saisis et les subclips sur la nouvelle timeline. */
    sync() { if (form) pushToTimeline(); if (clips) markers()?.setClips(clips); },
    destroy() { document.removeEventListener('player-marks', onMarks); },
  };
}
