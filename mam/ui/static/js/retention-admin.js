// Paramètres → « Suppression des jobs » : durée de vie des jobs terminés (mam/retention.py).
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';

/** Conséquences d'une durée plus courte, pour la confirmation ; vide : rien à supprimer. Fonction pure (testée). */
export function retentionLosses({ jobs = 0, workflows = 0 }) {
  return [
    jobs ? `${jobs} ${jobs > 1 ? 'jobs terminés seront supprimés' : 'job terminé sera supprimé'} (proxys, vignettes, pivots, envois) ; les fichiers restent.` : null,
    workflows ? `${workflows} ${workflows > 1 ? 'jobs de workflow terminés seront supprimés' : 'job de workflow terminé sera supprimé'}, avec les fichiers produits.` : null,
  ].filter(Boolean);
}

export function retentionCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-retention' }, 'Suppression des jobs');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-retention' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const draw = (d) => {
    const days = (id, value) => h('input', { type: 'number', id, min: '0', max: '3650', required: true, value });
    const jobs = days('rt-jobs', d.jobs_days);
    const workflows = days('rt-workflows', d.workflow_days);
    const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
    const form = h('form', { onsubmit: async (e) => {
      e.preventDefault();
      const body = { jobs_days: Number(jobs.value), workflow_days: Number(workflows.value) };
      busy(save, true, 'Enregistrement…');
      try {
        const losses = retentionLosses(await api.previewRetention(body));
        if (losses.length && !await confirmDialog({ title: 'Supprimer les anciens jobs ?', message: 'Avec ces durées, au prochain passage (dans l’heure) :',
          consequences: losses, confirmLabel: 'Enregistrer et supprimer' })) { busy(save, false); return; }
        draw(await api.saveRetention(body));
        formMessage(msg, 'ok', 'Réglages enregistrés.');
        announce('Réglages enregistrés.');
      } catch (err) { formMessage(msg, 'error', err.message); busy(save, false); }
    } },
    h('div', { class: 'form-grid' },
      h('div', { class: 'field' }, h('label', { for: 'rt-workflows' }, 'Jobs de workflow (jours)'), workflows,
        h('p', { class: 'help' }, 'Avec leurs étapes et les fichiers de travail produits par les briques.')),
      h('div', { class: 'field' }, h('label', { for: 'rt-jobs' }, 'Autres jobs (jours)'), jobs,
        h('p', { class: 'help' }, 'Proxys, vignettes, formes d’onde, formats pivot, envois « Send to » (contrôle PAD compris) et scans des stockages.'))),
    h('div', { class: 'actions' }, save));
    replace(card, title(),
      h('p', { class: 'help' }, 'Les jobs terminés, réussis, en échec ou annulés, sont supprimés après ce délai. 0 : jamais. Les médias, leurs proxys et vignettes, et les fichiers déjà livrés restent : seule la ligne du job disparaît.'),
      form, msg);
  };
  api.retention(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'la suppression des jobs' })); });
  return card;
}
