// « Envoyer vers un workflow… » : lance un workflow choisi sur un ou plusieurs médias, depuis le menu contextuel
// (clic droit, touche Menu ou Maj+F10) des listes de médias ou la barre d'actions de la sélection (page Médias). L'API revérifie le droit « workflows.run » (ou « workflows.manage ») et la lecture du média ;
// les briques s'exécutent avec les droits du propriétaire du workflow.
import { busy, formMessage, h, openDialog, replace } from './dom.js';
import { icon } from './icons.js';
import { canRunWorkflows, hasCap } from './perm.js';
import { state } from './store.js';
import { projectKind } from './projectlogo.js';
import { runEach, summarizeBulk, failureDetails } from './bulk.js';

/** Entrée du menu : absente sans le droit de lancer des workflows, et pour un projet de montage. */
export function workflowMenuItem({ api, asset, host, me }) {
  if (!me || !canRunWorkflows(me) || projectKind(asset.filename)) return null;
  return { label: 'Envoyer vers un workflow…', action: () => sendToWorkflow({ api, asset, host }) };
}

/** Libellé d'un workflow dans la liste du dialogue. */
export function workflowOptionLabel(w) {
  return `${w.name}${w.enabled ? '' : ' (désactivé)'}${w.active_jobs ? ` · ${w.active_jobs} job(s) en cours` : ''}`;
}

/** Titre du dialogue et compte-rendu : un média nommé, un subclip, ou « N médias ». */
export function sendTitle(assets, subclip = null) {
  if (subclip) return `Envoyer le subclip « ${subclip.title} » vers un workflow`;
  return assets.length === 1 ? `Envoyer « ${assets[0].title} » vers un workflow` : `Envoyer ${assets.length} médias vers un workflow`;
}

/** Corps de la requête de lancement : le subclip (segment du média) ou le média. */
export function runBody(assetId, subclip = null) {
  return subclip ? { subclip_id: subclip.id } : { asset_id: assetId };
}

export async function sendToWorkflow({ api, asset, assets: many, subclip = null, host, onDone = () => {} }) {
  const assets = many || [asset];
  let list;
  const manage = hasCap(state.me, 'workflows.manage');
  try { list = (await api.workflows()).filter((w) => w.enabled || manage); } catch (err) { formMessage(host, 'error', `Workflows indisponibles : ${err.message}`); return; }
  const out = h('div', { 'aria-live': 'polite' });
  let dialog;
  if (!list.length) {
    dialog = openDialog({ title: 'Envoyer vers un workflow',
      body: h('p', {}, manage ? 'Aucun workflow n’est configuré. ' : 'Aucun workflow actif pour l’instant.',
        manage ? h('a', { href: '#/workflows', onclick: () => dialog.close() }, 'Créer un workflow') : null),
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
    if (assets.length === 1) {
      try {
        await api.startWorkflow(wf.id, runBody(assets[0].id, subclip));
        dialog.close();
        replace(host, h('p', { class: 'form-msg form-msg-ok', role: 'status' }, `${subclip ? `Subclip « ${subclip.title} »` : `« ${assets[0].title} »`} envoyé vers le workflow « ${wf.name} ». `,
          hasCap(state.me, 'workflows.view') ? h('a', { href: `#/workflows?id=${encodeURIComponent(wf.id)}` }, 'Suivre le job') : null));
        onDone();
      } catch (err) {
        busy(button, false);
        formMessage(out, 'error', err.message);
      }
      return;
    }
    // Plusieurs médias : un job chacun, l'un après l'autre ; un refus (droit de lecture…) n'arrête pas les autres.
    const result = await runEach(assets.map((a) => a.id), (id) => api.startWorkflow(wf.id, { asset_id: id }));
    dialog.close();
    const nameOf = (id) => `« ${assets.find((a) => a.id === id)?.title ?? id} »`;
    const { kind, text, reasons } = summarizeBulk(result, { verb: 'envoyé', where: ` vers « ${wf.name} »`, one: 'média', many: 'médias', nameOf });
    replace(host, h('p', { class: `form-msg form-msg-${kind === 'ok' ? 'ok' : 'error'}`, role: kind === 'ok' ? 'status' : 'alert' }, text, ' ',
      result.succeeded.length && hasCap(state.me, 'workflows.view') ? h('a', { href: `#/workflows?id=${encodeURIComponent(wf.id)}` }, 'Suivre les jobs') : null), failureDetails(reasons));
    onDone(result);
  };
  dialog = openDialog({ title: sendTitle(assets, subclip),
    body: h('div', {}, h('div', { class: 'field' }, h('label', { for: select.id }, 'Workflow'), select,
      h('p', { class: 'help', id: 'wf-send-help' }, subclip ? 'Le workflow démarre tout de suite et ne traite que le segment du subclip (analyses, traitements, Send to) ; les briques qui copient l’original (dépôt, copie, empreinte, conformité) portent sur le fichier entier. Les briques s’exécutent avec les droits du propriétaire du workflow.'
        : assets.length === 1 ? 'Le workflow démarre tout de suite sur ce média, quel que soit son déclencheur. Les briques s’exécutent avec les droits du propriétaire du workflow.' : `Un job par média (${assets.length}), lancés tout de suite quel que soit le déclencheur. Les briques s’exécutent avec les droits du propriétaire du workflow.`)), out),
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'),
      h('button', { type: 'button', class: 'btn btn-primary', onclick: go }, icon('flow'), 'Envoyer')] });
  select.focus();
}
