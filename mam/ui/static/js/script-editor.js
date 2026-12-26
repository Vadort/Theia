// Brique « Script » : éditeur en grand et essai du code avant l'enregistrement du workflow (POST /workflows/script-tests).
// L'essai s'exécute comme en production ; son résultat est montré, rien n'est écrit dans Theia.
import { announce, formMessage, h, openDialog, replace } from './dom.js';
import { icon } from './icons.js';

const POLL_MS = 800;
let lastCode = null;                    // média du dernier essai, repris à l'ouverture suivante

/** Numéros de ligne affichés à côté du code. */
export const lineNumbers = (code) => Array.from({ length: code.split('\n').length }, (_, i) => i + 1).join('\n');

/** Lignes choisies décalées de quatre espaces (`back` : ramenées), ou quatre espaces au curseur. Renvoie { text, start, end }. */
export function indent(text, start, end, back = false) {
  if (start === end && !back) return { text: `${text.slice(0, start)}    ${text.slice(end)}`, start: start + 4, end: start + 4 };
  const from = text.lastIndexOf('\n', start - 1) + 1;
  const lines = text.slice(from, end).split('\n');
  const moved = lines.map((l) => (back ? l.replace(/^ {1,4}/, '') : l && `    ${l}`));
  const first = moved[0].length - lines[0].length;
  const block = moved.join('\n');
  return { text: text.slice(0, from) + block + text.slice(end), start: Math.max(from, start + first), end: from + block.length };
}

/** Ce qu'un essai montre : [libellé, texte] dans l'ordre d'affichage, sans les parties vides. */
export function trialParts(t) {
  const json = (v) => (typeof v === 'string' ? v : JSON.stringify(v, null, 2));
  const calls = (t.calls || []).map((c) => `${c.method} ${c.host}:${c.port}${c.allowed ? '' : ` · refusée : ${c.reason}`}`).join('\n');
  return [['Erreur', t.error], ['Message', t.message], ['Métadonnées à écrire', t.fields && json(t.fields)], ['Refusé', t.fields_error],
    ['Données', t.data === null || t.data === undefined ? null : json(t.data)], ['Connexions réseau', calls], ['Journal', t.log]].filter(([, v]) => v);
}

/** `params` : réglages actuels de la brique ; `onCode(code)` : chaque modification ; `focusTest` : ouvert par « Tester ». */
export async function openScriptEditor({ api, params, workflowId, onCode, focusTest = false }) {
  const gutter = h('pre', { class: 'script-gutter', 'aria-hidden': 'true' });
  const area = h('textarea', { class: 'wf-code script-area', maxlength: '20000', spellcheck: 'false', autocapitalize: 'off', 'aria-label': 'Script Python' }, params.code || '');
  const changed = () => { gutter.textContent = lineNumbers(area.value); onCode(area.value); };
  area.addEventListener('input', changed);
  area.addEventListener('scroll', () => { gutter.scrollTop = area.scrollTop; });
  area.addEventListener('keydown', (e) => {
    if (e.key === 'Tab' && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      const next = indent(area.value, area.selectionStart, area.selectionEnd, e.shiftKey);
      area.value = next.text;
      area.setSelectionRange(next.start, next.end);
      changed();
    } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); run(); }
  });
  const media = h('input', { type: 'text', id: 'script-media', class: 'mono', maxlength: '6', autocomplete: 'off', spellcheck: 'false', placeholder: 'K5L5WP' });
  const out = h('div', { class: 'script-result', 'aria-live': 'polite' });
  const label = h('span', {}, 'Tester');
  const button = h('button', { type: 'button', class: 'btn btn-primary', title: 'Ctrl + Entrée', onclick: () => (current ? stop() : run()) }, icon('play', { size: 16 }), label);
  let current = null;                   // essai en cours : { id }
  let closed = false;
  const idle = () => { current = null; label.textContent = 'Tester'; };
  const cancel = (t) => t.id && api.cancelScriptTest(t.id).catch(() => {});
  const stop = () => { cancel(current); idle(); formMessage(out, 'info', 'Essai arrêté.'); };
  const show = (t) => {
    const done = t.status === 'done' && t.ok;
    formMessage(out, done ? 'ok' : 'error', `${done ? 'Réussi' : 'En échec'}${t.seconds ? ` en ${t.seconds.toLocaleString('fr')} s` : ''}`);
    out.append(...trialParts(t).map(([name, text]) => h('section', {}, h('h3', {}, name), h('pre', { translate: 'no' }, text))));
  };
  const run = async () => {
    if (current) return;
    const mine = current = { id: null };
    label.textContent = 'Arrêter';
    formMessage(out, 'info', 'Essai en cours…');
    lastCode = media.value.trim();
    try {
      let t = await api.startScriptTest({ code: area.value, timeout: params.timeout || 60, network: params.network || 'none', file: params.file || 'none',
        asset_code: lastCode || null, workflow_id: workflowId || null });
      mine.id = t.id;
      if (current !== mine || closed) { cancel(mine); return; }
      while (t.status === 'pending' || t.status === 'processing') {
        await new Promise((r) => { setTimeout(r, POLL_MS); });
        if (current !== mine || closed) return;
        t = await api.scriptTest(t.id);
      }
      if (current !== mine || closed) return;
      show(t);
      announce('Essai du script terminé.');
    } catch (err) { if (current === mine) formMessage(out, 'error', err.message); }
    if (current === mine) idle();
  };
  const dialog = openDialog({ title: 'Script',
    body: h('div', { class: 'script-editor' }, h('div', { class: 'script-code' }, gutter, area),
      h('div', { class: 'script-side' },
        h('div', { class: 'field' }, h('label', { for: media.id }, 'ID du média'), h('div', { class: 'script-run' }, media, button)),
        h('p', { class: 'help' }, 'Rien n’est écrit dans Theia. Les appels réseau, eux, sont réels.'), out)),
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Fermer')],
    onClose: () => { closed = true; if (current) cancel(current); } });
  gutter.textContent = lineNumbers(area.value);
  (focusTest ? button : area).focus();
  if (!focusTest) area.setSelectionRange(0, 0);
  if (lastCode !== null) { media.value = lastCode; return; }
  try {                                 // premier essai : le média le plus récent
    const { items } = await api.searchAssets({ limit: 1 });
    if (!media.value && items?.[0]) media.value = items[0].code;
  } catch { /* sans proposition : l'ID se tape */ }
}
