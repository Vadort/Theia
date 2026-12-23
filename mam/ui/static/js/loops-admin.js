// Paramètres → « Boucles de workflows » : arrêt d'un média qui repasse sans fin dans le même workflow (mam/workflows/loops.py).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';

export function loopsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-loops' }, 'Boucles de workflows');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-loops' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const draw = (d) => {
    const enabled = h('input', { type: 'checkbox', id: 'lp-on', checked: d.enabled ? true : null });
    const runs = h('input', { type: 'number', id: 'lp-runs', min: '1', max: '1000', value: d.max_runs });
    const minutes = h('input', { type: 'number', id: 'lp-minutes', min: '1', max: '1440', value: d.minutes });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        draw(await api.saveWorkflowLoops({ enabled: enabled.checked, max_runs: Number(runs.value), minutes: Number(minutes.value) }));
        formMessage(msg, 'ok', 'Réglages enregistrés.');
        announce('Réglages enregistrés.');
      } catch (err) { formMessage(msg, 'error', err.message); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Un média qui repasse trop souvent dans le même workflow tourne en rond : le passage suivant est arrêté et apparaît en échec dans la page Workflows, avec la raison.'),
      h('div', { class: 'field field-check' }, enabled, h('label', { for: 'lp-on' }, 'Arrêter les boucles')),
      h('div', { class: 'field' }, h('label', { for: 'lp-runs' }, 'Passages autorisés'), runs),
      h('div', { class: 'field' }, h('label', { for: 'lp-minutes' }, 'En combien de temps (minutes)'), minutes,
        h('p', { class: 'help' }, 'Allongez cette durée si vos workflows sont longs : une boucle lente passe sinon inaperçue. Les lancements à la main, planifiés et les sous-workflows ne sont pas comptés.')),
      h('div', { class: 'actions' }, save), msg);
  };
  api.workflowLoops(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les boucles de workflows' })); });
  return card;
}
