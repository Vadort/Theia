// Configuration initiale : création du premier administrateur. Accessible seulement tant que l'API
// indique qu'aucun administrateur n'existe ; l'API refuse de toute façon (409) une fois la configuration faite.
import { busy, errorState, field, formMessage, h, markInvalid, replace, setPageTitle } from '../dom.js';
import { authLayout } from '../auth-layout.js';
import { loadSession } from '../store.js';

export async function render({ api, main, navigate, state }) {
  if (api.hasSession()) { navigate('/'); return; }
  let status;
  try { status = await api.setupStatus(); } catch (err) {
    replace(main, errorState(err, { onRetry: () => render({ api, main, navigate, state }), what: 'l’état de la configuration' }));
    return;
  }
  if (!status.needs_setup) { navigate('/login'); return; }
  setPageTitle('Configuration initiale');

  const email = h('input', { type: 'email', autocomplete: 'username', required: true, 'data-autofocus': true });
  const password = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: '12' });
  const confirm = h('input', { type: 'password', autocomplete: 'new-password', required: true });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le compte administrateur');
  const msg = h('div', {});
  const form = h('form', { class: 'card', novalidate: true },
    field({ label: 'Adresse e-mail de l’administrateur', input: email }),
    field({ label: 'Mot de passe', input: password, help: '12 caractères minimum. Choisissez un mot de passe personnel : les mots de passe connus sont refusés.' }),
    field({ label: 'Confirmer le mot de passe', input: confirm }), msg, h('div', { class: 'actions' }, submit));

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    [email, password, confirm].forEach((i) => i.removeAttribute('aria-invalid'));
    if (!email.value.includes('@')) { markInvalid(email, 'Adresse e-mail invalide.'); email.focus(); return; }
    if (password.value.length < 12) { markInvalid(password, 'Au moins 12 caractères.'); password.focus(); return; }
    if (password.value !== confirm.value) { markInvalid(confirm, 'Les deux saisies sont différentes.'); confirm.focus(); return; }
    busy(submit, true, 'Création…');
    formMessage(msg, null, '');
    try {
      await api.setup(email.value.trim(), password.value);
    } catch (err) {
      busy(submit, false);
      if (err.kind === 'conflict') {
        formMessage(msg, 'error', 'Un administrateur existe déjà : la configuration initiale est fermée. Connectez-vous.');
        return;
      }
      formMessage(msg, 'error', err.message);
      return;
    }
    try {
      await api.login(email.value.trim(), password.value);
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
