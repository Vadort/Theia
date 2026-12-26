// Paramètres → « Double authentification » : qui doit saisir un code de téléphone à la connexion (mam/mfa.py).
import { announce, errorState, formMessage, h, loadingState, replace } from './dom.js';

const OPTIONS = [
  ['off', 'Désactivée', 'Le mot de passe suffit. Les comptes qui l’avaient activée ne sont plus interrogés, mais gardent leur réglage.'],
  ['optional', 'Au choix de chacun', 'Chaque personne peut l’activer dans « Mon compte ».'],
  ['admins', 'Obligatoire pour les administrateurs', 'Les autres peuvent l’activer s’ils le souhaitent.'],
  ['all', 'Obligatoire pour tous', 'Chaque personne l’active à sa prochaine connexion, avant de pouvoir utiliser Theia.'],
];

export function twoFactorCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-2fa-setting' }, 'Double authentification');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-2fa-setting' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const draw = (data) => replace(card, title(),
    h('p', { class: 'help' }, 'Un code à 6 chiffres, donné par une application du téléphone, en plus du mot de passe.'),
    data.problem ? h('p', { class: 'notice notice-warn' }, data.problem) : null,
    OPTIONS.map(([value, label, help]) => {
      const id = `tf-${value}`;
      const input = h('input', { type: 'radio', name: 'two-factor', id, checked: data.policy === value, 'aria-describedby': `${id}-help`, onchange: async () => {
        try {
          data = await api.saveTwoFactorSetting({ policy: value });
          draw(data);
          document.getElementById(id)?.focus();
          formMessage(msg, 'ok', 'Réglage enregistré.');
          announce('Réglage enregistré.');
        } catch (err) { draw(data); formMessage(msg, 'error', err.message); }
      } });
      return h('div', { class: 'radio-card' }, input, h('label', { for: id }, h('strong', {}, label)), h('p', { class: 'help', id: `${id}-help` }, help));
    }),
    h('p', { class: 'help' }, `Activée par ${data.enrolled} comptes sur ${data.accounts}. Appliqué à la prochaine connexion. Les tokens d’API et les comptes d’entreprise ne sont pas concernés. Téléphone perdu : Utilisateurs → Actions → Retirer la double authentification.`), msg);
  api.twoFactorSetting(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'le réglage de la double authentification' })); });
  return card;
}
