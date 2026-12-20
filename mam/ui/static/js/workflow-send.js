// « Envoyer vers un workflow… » : lance un workflow choisi sur un média, depuis le menu contextuel (clic droit,
// touche Menu ou Maj+F10) des listes de médias. L'API revérifie le droit « workflows.manage » et la lecture du média ;
// les briques s'exécutent avec les droits du propriétaire du workflow.
import { busy, formMessage, h, openDialog, replace } from './dom.js';
import { icon } from './icons.js';
import { hasCap } from './perm.js';

/** Entrée du menu : absente sans le droit de lancer des workflows. */
export function workflowMenuItem({ api, asset, host, me }) {
  if (!me || !hasCap(me, 'workflows.manage')) return null;
  return { label: 'Envoyer vers un workflow…', action: () => sendToWorkflow({ api, asset, host }) };
}

/** Libellé d'un workflow dans la liste du dialogue. */
export function workflowOptionLabel(w) {
  return `${w.name}${w.enabled ? '' : ' (désactivé)'}${w.active_jobs ? ` · ${w.active_jobs} job(s) en cours` : ''}`;
}

export async function sendToWorkflow({ api, asset, host }) {
  let list;
  try { list = await api.workflows(); } catch (err) { formMessage(host, 'error', `Workflows indisponibles : ${err.message}`); return; }
  const out = h('div', { 'aria-live': 'polite' });
  let dialog;
  if (!list.length) {
    dialog = openDialog({ title: 'Envoyer vers un workflow',
      body: h('p', {}, 'Aucun workflow n’est configuré. ', h('a', { href: '#/workflows', onclick: () => dialog.close() }, 'Créer un workflow')),
      actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Fermer')] });
    return;
  }
  const sorted = [...list].sort((a, b) => Number(b.enabled) - Number(a.enabled) || a.name.localeCompare(b.name, 'fr'));
  const select = h('select', { id: 'wf-send-pick', 'aria-describedby': 'wf-send-help' },
    sorted.map((w) => h('option', { value: w.id }, workflowOptionLabel(w))));
  const go = async (e) => {
    const button = e.currentTarget;
    const wf = list.find((w) => w.id === select.value);
    busy(button, true, 'Envoi…');
    try {
      await api.startWorkflow(wf.id, { asset_id: asset.id });
      dialog.close();
      replace(host, h('p', { class: 'form-msg form-msg-ok', role: 'status' }, `« ${asset.title} » envoyé vers le workflow « ${wf.name} ». `,
        h('a', { href: `#/workflows?id=${encodeURIComponent(wf.id)}` }, 'Suivre le job')));
    } catch (err) {
      busy(button, false);
      formMessage(out, 'error', err.message);
    }
  };
  dialog = openDialog({ title: `Envoyer « ${asset.title} » vers un workflow`,
    body: h('div', {}, h('div', { class: 'field' }, h('label', { for: select.id }, 'Workflow'), select,
      h('p', { class: 'help', id: 'wf-send-help' }, 'Le workflow démarre tout de suite sur ce média, quel que soit son déclencheur. Les briques s’exécutent avec les droits du propriétaire du workflow.')), out),
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'),
      h('button', { type: 'button', class: 'btn btn-primary', onclick: go }, icon('flow'), 'Envoyer')] });
  select.focus();
}
