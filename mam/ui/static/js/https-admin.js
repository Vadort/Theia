// Paramètres → « HTTPS » : HTTPS imposé, ou HTTP accepté aussi (mam/api/https_routes.py). Pris en compte sans redéploiement.
import { announce, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';

const OPTIONS = [
  [true, 'on', 'Activé (conseillé)', 'Les connexions sont chiffrées. Une adresse en http:// est renvoyée vers https://.'],
  [false, 'off', 'Désactivé', 'Theia s’ouvre aussi en http://, sans certificat à installer. Rien n’est chiffré : mots de passe et médias circulent en clair.'],
];

export function httpsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-https' }, 'HTTPS');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-https' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const save = async (data, required, id) => {
    if (!required && !await confirmDialog({ title: 'Désactiver HTTPS ?', message: 'Theia acceptera les connexions non chiffrées.',
      consequences: ['Les mots de passe et les médias circuleront en clair : réseau interne seulement.', 'Les adresses en https:// continuent de répondre.'],
      confirmLabel: 'Désactiver HTTPS' })) { draw(data); document.getElementById('https-on')?.focus(); return; }
    try {
      data = await api.saveHttpsSetting({ required });
      draw(data);
      document.getElementById(id)?.focus();
      const text = 'Réglage enregistré, pris en compte en quelques secondes.';
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) { draw(data); formMessage(msg, 'error', err.message); }
  };
  const draw = (data) => replace(card, title(), data.available ? [
    OPTIONS.map(([value, key, label, help]) => {
      const id = `https-${key}`;
      const input = h('input', { type: 'radio', name: 'https', id, checked: data.required === value, 'aria-describedby': `${id}-help`, onchange: () => save(data, value, id) });
      return h('div', { class: 'radio-card' }, input, h('label', { for: id }, h('strong', {}, label)), h('p', { class: 'help', id: `${id}-help` }, help));
    }),
    data.required ? null : h('p', { class: 'help' }, 'Adresse sans certificat : ', h('a', { href: `http://${data.host}/` }, `http://${data.host}/`), '. Une nouvelle connexion y est demandée.'),
    h('p', { class: 'help' }, 'Grafana, Traefik et le compte d’entreprise restent en HTTPS.'), msg,
  ] : [h('p', { class: 'help' }, 'Theia est installé sans HTTPS. Pour l’ajouter, lancer sur le serveur : ', h('code', {}, 'scripts/install.sh --https NOM'), '. Le réglage apparaîtra ensuite ici.')]);
  api.httpsSetting(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'le réglage HTTPS' })); });
  return card;
}
