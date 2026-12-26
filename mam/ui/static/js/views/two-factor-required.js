// Double authentification imposée par un administrateur : à activer avant tout autre usage (l'API refuse le reste, 403).
import { h, replace, setPageTitle } from '../dom.js';
import { authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';
import { enrollment } from '../two-factor.js';

export async function render({ api, main, navigate, state }) {
  if (!state.me.two_factor_required) { navigate('/'); return; }
  setPageTitle('Double authentification');
  const host = h('div', {});
  replace(main, authLayout({ heading: 'Protégez votre compte', lead: 'La double authentification est obligatoire : un code de votre téléphone sera demandé à chaque connexion.', content: [host] }));
  enrollment(api, host, { askPassword: false, doneLabel: 'Continuer', onDone: async () => { await loadSession(api); navigate('/'); } });
}
