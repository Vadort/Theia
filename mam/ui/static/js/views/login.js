// Connexion. Messages distincts : session expirée, déconnexion, identifiants refusés, blocage, hors ligne.
import { busy, field, formMessage, h, replace, setPageTitle } from '../dom.js';
import { PRODUCT_NAME, authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';

export async function render({ api, params, main, navigate, state }) {
  const next = params.next && params.next.startsWith('/') ? params.next : '/';
  if (api.hasSession()) { navigate(next); return; }
  // Premier démarrage : aucun administrateur → page de configuration (sans bloquer la connexion si l'appel échoue).
  try { if ((await api.setupStatus()).needs_setup) { navigate('/setup'); return; } } catch { /* connexion classique */ }
  setPageTitle('Connexion');
  const email = h('input', { type: 'text', name: 'username', autocomplete: 'username', autocapitalize: 'none', spellcheck: 'false', required: true, 'data-autofocus': true });
  const password = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary btn-block' }, 'Se connecter');
  const msg = h('div', { 'aria-live': 'polite' });
  const form = h('form', { novalidate: true, 'aria-labelledby': 'page-title' }, field({ label: 'Identifiant', input: email, help: 'Votre identifiant de connexion (ou l’adresse e-mail de votre compte).' }),
    field({ label: 'Mot de passe', input: password }), msg, submit);

  const intro = [];
  if (params.expired) {
    intro.push(h('p', { class: 'notice notice-warn', role: 'alert' },
      'Votre session est terminée : elle a expiré, ou votre compte s’est connecté sur un autre poste. Reconnectez-vous pour reprendre là où vous étiez.'));
  } else if (params.bye) {
    intro.push(h('p', { class: 'notice', role: 'status' }, 'Vous êtes déconnecté.'));
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!email.value.trim() || !password.value) {
      formMessage(msg, 'error', 'Saisissez votre identifiant et votre mot de passe.');
      (email.value.trim() ? password : email).focus();
      return;
    }
    busy(submit, true, 'Connexion…');
    formMessage(msg, null, '');
    try {
      await api.login(email.value.trim(), password.value);
      await loadSession(api);
      navigate(state.me.must_change_password ? '/change-password' : next);
    } catch (err) {
      busy(submit, false);
      api.clearSession();
      state.me = null;
      const text = err.kind === 'unauthorized' ? 'Identifiant ou mot de passe incorrect.' : err.message;
      formMessage(msg, 'error', text);
      password.value = '';
      password.focus();
    }
  });

  replace(main, authLayout({ heading: 'Connexion', lead: `Accédez à ${PRODUCT_NAME} avec votre compte.`, content: [
    ...intro, form,
    h('p', { class: 'help' }, `Pas de compte ? Demandez-en un à un administrateur de ${PRODUCT_NAME}.`)] }));
}
