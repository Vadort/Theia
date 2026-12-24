// Paramètres → « Sessions » : une ou plusieurs connexions en même temps par compte (mam/auth.py).
import { announce, errorState, formMessage, h, loadingState, replace } from './dom.js';

export function sessionsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-sessions-setting' }, 'Sessions');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-sessions-setting' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const draw = (single) => {
    const option = (value, label, help) => {
      const id = `ses-${value ? 'single' : 'many'}`;
      const input = h('input', { type: 'radio', name: 'sessions', id, checked: single === value, 'aria-describedby': `${id}-help`, onchange: async () => {
        try {
          const saved = await api.saveSessionsSetting({ single: value });
          single = saved.single;
          formMessage(msg, 'ok', 'Réglage enregistré.');
          announce('Réglage enregistré.');
        } catch (err) { draw(single); formMessage(msg, 'error', err.message); }
      } });
      return h('div', { class: 'radio-card' }, input, h('label', { for: id }, h('strong', {}, label)), h('p', { class: 'help', id: `${id}-help` }, help));
    };
    replace(card, title(),
      h('p', { class: 'help' }, 'Que faire quand une personne déjà connectée se connecte sur un autre poste ou un autre navigateur ?'),
      option(false, 'Garder toutes ses sessions ouvertes', 'Elle peut travailler sur plusieurs postes en même temps.'),
      option(true, 'Fermer la session précédente', 'Une seule session par compte : la dernière connexion l’emporte. L’autre poste revient à la page de connexion et une saisie non enregistrée y est perdue.'),
      h('p', { class: 'help' }, 'Appliqué à la prochaine connexion de chacun, administrateurs compris. Les tokens d’API ne sont pas concernés.'), msg);
  };
  api.sessionsSetting(signal).then((d) => draw(d.single)).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'le réglage des sessions' })); });
  return card;
}
