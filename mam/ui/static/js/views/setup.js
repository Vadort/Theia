// Configuration initiale : création du premier administrateur. Accessible seulement tant que l'API
// indique qu'aucun administrateur n'existe ; l'API refuse de toute façon (409) une fois la configuration faite.
import { busy, errorState, field, formMessage, h, markInvalid, replace, setPageTitle } from '../dom.js';
import { authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';
import { USERNAME_HELP, isEmail, usernameError } from '../format.js';

export async function render({ api, main, navigate, state }) {
  if (api.hasSession()) { navigate('/'); return; }
  let status;
  try { status = await api.setupStatus(); } catch (err) {
    replace(main, errorState(err, { onRetry: () => render({ api, main, navigate, state }), what: 'l’état de la configuration' }));
    return;
  }
  if (!status.needs_setup) { navigate('/login'); return; }
  setPageTitle('Configuration initiale');

  const code = h('input', { type: 'text', id: 'setup-code', autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false', required: true, maxlength: '64', 'data-autofocus': true });
  const username = h('input', { type: 'text', id: 'setup-username', autocomplete: 'username', autocapitalize: 'none', spellcheck: 'false', required: true, maxlength: '64' });
  const email = h('input', { type: 'email', id: 'setup-email', autocomplete: 'email' });
  const password = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: '12' });
  const confirm = h('input', { type: 'password', autocomplete: 'new-password', required: true });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le compte administrateur');
  const msg = h('div', {});
  const form = h('form', { class: 'card', novalidate: true },
    field({ label: 'Code d’installation', input: code, help: 'Affiché sur le serveur par « python -m mam.cli setup-code » (Docker Compose : docker compose exec api python -m mam.cli setup-code). Il prouve que vous administrez ce serveur.' }),
    field({ label: 'Identifiant de l’administrateur', input: username, help: USERNAME_HELP }),
    field({ label: 'Adresse e-mail (facultative)', input: email, help: 'Contact ; elle permet aussi de se connecter.' }),
    field({ label: 'Mot de passe', input: password, help: '12 caractères minimum. Choisissez un mot de passe personnel : les mots de passe connus sont refusés.' }),
    field({ label: 'Confirmer le mot de passe', input: confirm }), msg, h('div', { class: 'actions' }, submit));

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    [code, username, email, password, confirm].forEach((i) => i.removeAttribute('aria-invalid'));
    if (!code.value.trim()) { markInvalid(code, 'Saisissez le code d’installation.'); code.focus(); return; }
    const uerr = usernameError(username.value);
    if (uerr) { markInvalid(username, uerr); username.focus(); return; }
    if (email.value.trim() && !isEmail(email.value)) { markInvalid(email, 'Adresse e-mail invalide.'); email.focus(); return; }
    if (password.value.length < 12) { markInvalid(password, 'Au moins 12 caractères.'); password.focus(); return; }
    if (password.value !== confirm.value) { markInvalid(confirm, 'Les deux saisies sont différentes.'); confirm.focus(); return; }
    busy(submit, true, 'Création…');
    formMessage(msg, null, '');
    try {
      await api.setup(username.value.trim(), password.value, email.value.trim(), code.value.trim());
    } catch (err) {
      busy(submit, false);
      if (err.kind === 'conflict') {
        formMessage(msg, 'error', 'Un administrateur existe déjà : la configuration initiale est fermée. Connectez-vous.');
        return;
      }
      if (err.status === 403) { markInvalid(code, 'Code d’installation incorrect.'); code.focus(); }
      formMessage(msg, 'error', err.message);
      return;
    }
    try {
      await api.login(username.value.trim(), password.value);
      await loadSession(api);
      navigate('/');
    } catch {
      navigate('/login');  // compte créé ; la connexion sera faite à la main
    }
  });

  replace(main, authLayout({ heading: 'Configuration initiale de Theia', content: [
    h('p', { class: 'notice', role: 'status' },
      'Aucun administrateur n’existe encore. Créez le premier compte administrateur ; cette page sera ensuite fermée définitivement. Les autres comptes se créent depuis « Utilisateurs ».'),
    form] }));
}
