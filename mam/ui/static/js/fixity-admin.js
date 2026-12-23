// Paramètres → « Intégrité des médias » (administrateurs) : relecture lente des fichiers originaux, fichiers abîmés ou disparus.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatDate } from './format.js';
import { icon } from './icons.js';

const STATE = { changed: 'Contenu modifié ou abîmé', missing: 'Fichier disparu', unreadable: 'Fichier illisible' };

/** Avancement en une phrase. Fonction pure (testée). */
export function progressText(d) {
  if (!d.total) return 'Aucun fichier à contrôler.';
  const done = Math.min(d.total, d.ok + d.problems);
  const seen = done >= d.total ? `Les ${d.total} fichiers ont été contrôlés.` : `${done} fichiers contrôlés sur ${d.total}.`;
  return d.problems ? seen : `${seen} Aucun problème trouvé.`;
}

export function fixityCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-fixity' }, 'Intégrité des médias');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-fixity' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let d = null;
  const act = async (button, fn, done) => {
    busy(button, true);
    try { d = await fn(); draw(); formMessage(msg, 'ok', done); announce(done); } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };
  const row = (f) => {
    const again = h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: () => act(again, () => api.fixityFile(f.key, 'recheck'), 'Le fichier sera relu dans quelques minutes.') }, icon('retry'), 'Relire');
    const accept = f.state === 'changed' ? h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', onclick: async () => {
      if (await confirmDialog({ title: 'Accepter ce fichier ?', confirmLabel: 'Accepter', danger: false, message: 'Son contenu actuel deviendra la référence. À faire seulement si vous l’avez remplacé vous-même.' })) {
        act(accept, () => api.fixityFile(f.key, 'accept'), 'Contenu actuel accepté.');
      }
    } }, 'Accepter') : null;
    return h('tr', {}, h('td', {}, f.asset_id ? h('a', { href: `#/assets/${f.asset_id}` }, f.title) : 'Média inconnu', h('div', { class: 'muted mono' }, f.key)),
      h('td', {}, h('span', { class: 'badge badge-failed' }, STATE[f.state] || f.state)), h('td', {}, f.found_at ? formatDate(f.found_at) : '—'), h('td', {}, again, ' ', accept));
  };
  const draw = () => {
    const enabled = h('input', { type: 'checkbox', id: 'fx-on', checked: d.enabled ? true : null });
    const days = h('input', { type: 'number', id: 'fx-days', min: '1', max: '3650', value: d.days });
    const mbps = h('input', { type: 'number', id: 'fx-mbps', min: '1', max: '1000', value: d.mbps });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: () => act(save,
      () => api.saveFixity({ enabled: enabled.checked, days: Number(days.value), mbps: Number(mbps.value) }), 'Réglages enregistrés.') }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Theia garde l’empreinte de chaque fichier original et le relit lentement, pour signaler un fichier abîmé ou disparu. Aucune copie n’est faite, aucun fichier n’est modifié.'),
      h('p', {}, progressText(d)),
      d.damaged.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Fichiers en défaut'),
        h('thead', {}, h('tr', {}, ['Média', 'Problème', 'Constaté', 'Actions'].map((x) => h('th', { scope: 'col' }, x)))), h('tbody', {}, d.damaged.map(row)))) : null,
      h('div', { class: 'field field-check' }, enabled, h('label', { for: 'fx-on' }, 'Contrôler les fichiers')),
      h('div', { class: 'field' }, h('label', { for: 'fx-days' }, 'Relire chaque fichier tous les (jours)'), days),
      h('div', { class: 'field' }, h('label', { for: 'fx-mbps' }, 'Vitesse de lecture (Mo par seconde)'), mbps, h('p', { class: 'help' }, 'Quatre fois moins pendant les traitements.')),
      h('div', { class: 'actions' }, save), msg);
  };
  api.fixity(signal).then((data) => { d = data; draw(); }).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'l’intégrité des médias' })); });
  return card;
}
