// Connexion. Messages distincts : session expirée, déconnexion, identifiants refusés, blocage, hors ligne.
import { busy, field, formMessage, h, replace, setPageTitle } from '../dom.js';
import { PRODUCT_NAME, authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';
import { codeInput } from '../two-factor.js';

// Raisons renvoyées par l'API après une connexion d'entreprise refusée (mam/oidc.py).
const SSO_ERRORS = {
  denied: 'La connexion a été refusée ou annulée chez votre fournisseur.', expired: 'La demande de connexion a expiré. Recommencez.',
  unknown: 'Vous n’avez pas encore de compte dans Theia. Demandez-en un à un administrateur.',
  exists: 'Un compte Theia porte déjà votre identifiant. Demandez à un administrateur de le rattacher.',
  username: 'Votre fournisseur ne donne pas d’identifiant utilisable. Prévenez un administrateur.', disabled: 'Votre compte est désactivé dans Theia.',
  off: 'La connexion d’entreprise est désactivée.',
};
const SSO_FAILED = 'La connexion d’entreprise ne fonctionne pas pour le moment. Prévenez un administrateur, ou utilisez votre mot de passe Theia.';

export async function render({ api, params, main, navigate, state }) {
  const next = params.next && params.next.startsWith('/') ? params.next : '/';
  const opened = async () => {
    await loadSession(api);
    navigate(state.me.must_change_password ? '/change-password' : state.me.two_factor_required ? '/two-factor' : next);
  };
  let ssoError = params.sso ? SSO_ERRORS[params.sso] || SSO_FAILED : null;
  if (params.ticket) {
    history.replaceState(null, '', '#/login');               // le ticket ne reste pas dans l'historique du navigateur
    try { await api.loginTicket(params.ticket); await opened(); return; } catch (err) { api.clearSession(); state.me = null; ssoError = err.message; }
  }
  if (api.hasSession()) { navigate(next); return; }
  // Premier démarrage : aucun administrateur → page de configuration (sans bloquer la connexion si l'appel échoue).
  try { if ((await api.setupStatus()).needs_setup) { navigate('/setup'); return; } } catch { /* connexion classique */ }
  const methods = await api.loginMethods().catch(() => ({ oidc: null }));
  setPageTitle('Connexion');
  const email = h('input', { type: 'text', name: 'username', autocomplete: 'username', autocapitalize: 'none', spellcheck: 'false', required: true, 'data-autofocus': true });
  const password = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true });
  const code = codeInput({ name: 'code' });
  const codeField = field({ label: 'Code de votre téléphone', input: code, help: 'Les 6 chiffres de votre application d’authentification, ou un code de secours.' });
  codeField.hidden = true;
  const submit = h('button', { type: 'submit', class: 'btn btn-primary btn-block' }, 'Se connecter');
  const msg = h('div', { 'aria-live': 'polite' });
  const form = h('form', { novalidate: true, 'aria-labelledby': 'page-title' }, field({ label: 'Identifiant', input: email, help: 'Votre identifiant de connexion (ou l’adresse e-mail de votre compte).' }),
    field({ label: 'Mot de passe', input: password }), codeField, msg, submit);

  const intro = [];
  if (ssoError) intro.push(h('p', { class: 'notice notice-warn', role: 'alert' }, ssoError));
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
      await api.login(email.value.trim(), password.value, codeField.hidden ? null : code.value.trim());
      await opened();
    } catch (err) {
      busy(submit, false);
      api.clearSession();
      state.me = null;
      if (err.info?.code === 'totp_required' || err.info?.code === 'totp_invalid') {   // mot de passe accepté : reste le code
        const first = codeField.hidden;
        codeField.hidden = false;
        code.value = '';
        code.focus();
        formMessage(msg, first ? null : 'error', first ? '' : 'Code incorrect ou déjà utilisé. Attendez le suivant.');
        return;
      }
      codeField.hidden = true;
      code.value = '';
      const text = err.kind === 'unauthorized' ? 'Identifiant ou mot de passe incorrect.' : err.message;
      formMessage(msg, 'error', text);
      password.value = '';
      password.focus();
    }
  });

  replace(main, authLayout({ heading: 'Connexion', lead: `Accédez à ${PRODUCT_NAME} avec votre compte.`, content: [
    ...intro, form,
    methods.oidc ? h('a', { class: 'btn btn-block auth-sso', href: `/auth/oidc/login?next=${encodeURIComponent(next)}` }, h('span', { translate: 'no' }, methods.oidc)) : null,
    h('p', { class: 'help' }, `Pas de compte ? Demandez-en un à un administrateur de ${PRODUCT_NAME}.`)] }));
}
