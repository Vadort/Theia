// Changement de mot de passe imposé (mot de passe fixé par un administrateur). Tant qu'il n'est pas
// fait, l'API refuse toute autre action (403) ; l'interface n'affiche que cet écran et la déconnexion.
import { h, replace, setPageTitle } from '../dom.js';
import { authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';
import { passwordSection } from './account.js';

export async function render({ api, main, navigate, state }) {
  if (!state.me.must_change_password) { navigate('/'); return; }
  setPageTitle('Changer votre mot de passe');
  replace(main, authLayout({ heading: 'Changez votre mot de passe', content: [
    h('p', { class: 'notice notice-warn', role: 'alert' },
      'Votre mot de passe a été défini par un administrateur. Choisissez-en un nouveau pour accéder à Theia.'),
    passwordSection(api, {
      title: 'Nouveau mot de passe',
      onChanged: async () => { await loadSession(api); navigate('/'); },
    })] }));
}
