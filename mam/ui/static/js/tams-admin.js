// Paramètres → « TAMS » : API TAMS en lecture seule (mam/api/tams_routes.py).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';

export function tamsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-tams' }, 'TAMS');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-tams' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const draw = (d) => {
    const enabled = h('input', { type: 'checkbox', id: 'tm-on', checked: d.enabled ? true : null });
    const days = h('input', { type: 'number', id: 'tm-days', min: '0', max: '365', value: d.live_days });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        draw(await api.saveTamsSettings({ enabled: enabled.checked, live_days: Number(days.value) }));
        formMessage(msg, 'ok', 'Réglages enregistrés.');
        announce('Réglages enregistrés.');
      } catch (err) { formMessage(msg, 'error', err.message); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Ouvre les médias de Theia aux logiciels compatibles TAMS (Time-addressable Media Store, norme ouverte de la BBC), en lecture seule. Ils se connectent avec un token d’API et voient les mêmes dossiers que son propriétaire ; aucun fichier n’est copié.'),
      h('div', { class: 'field field-check' }, enabled, h('label', { for: 'tm-on' }, 'Activer l’API TAMS')),
      h('p', {}, 'Adresse à donner : ', h('code', {}, `${globalThis.location?.origin || ''}/tams`)),
      h('div', { class: 'field' }, h('label', { for: 'tm-days' }, 'Garder les segments des directs (jours)'), days,
        h('p', { class: 'help' }, '0 : supprimés dès que le proxy définitif est prêt. Sinon, ils occupent environ la taille du proxy en plus.')),
      h('p', { class: 'help' }, 'Pour envoyer vers un serveur TAMS ou en importer un média, ajoutez-le dans Destinations.'),
      h('div', { class: 'actions' }, save), msg);
  };
  api.tamsSettings(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les réglages TAMS' })); });
  return card;
}
