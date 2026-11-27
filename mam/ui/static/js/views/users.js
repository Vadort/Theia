// Administration des utilisateurs (administrateurs uniquement ; l'API l'exige aussi).
import { busy, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid, missingApi, openDialog, pageHeader, replace } from '../dom.js';
import { RULES_HELP, accessTable, groupChips } from '../access.js';
import { formatDate } from '../format.js';

export async function render({ api, state, main, refresh }) {
  const users = await api.users();
  const msg = h('div', { 'aria-live': 'polite' });
  const reload = () => refresh();

  const act = async (user, body, success) => {
    try { await api.updateUser(user.id, body); formMessage(msg, 'ok', success); reload(); }
    catch (err) { formMessage(msg, 'error', err.message); }
  };

  const rows = users.map((u) => {
    const self = u.id === state.me.id;
    const actions = self ? h('span', { class: 'help' }, 'Votre compte : non modifiable ici.') : h('div', { class: 'actions' },
      h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async () => {
        if (u.is_active) {
          const ok = await confirmDialog({ title: `Désactiver ${u.email} ?`, confirmLabel: 'Désactiver',
            consequences: ['Toutes ses sessions sont fermées immédiatement.', 'Ses tokens d’API sont refusés tant que le compte est désactivé.',
              'Ses droits sur les dossiers sont conservés et reviendront à la réactivation.'] });
          if (!ok) return;
        }
        act(u, { is_active: !u.is_active }, u.is_active ? `${u.email} désactivé.` : `${u.email} réactivé.`);
      } }, u.is_active ? 'Désactiver' : 'Réactiver'),
      h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async () => {
        const ok = await confirmDialog({ title: u.is_admin ? `Retirer les droits administrateur à ${u.email} ?` : `Nommer ${u.email} administrateur ?`,
          confirmLabel: 'Confirmer', danger: !u.is_admin,
          consequences: u.is_admin ? ['Cette personne ne gardera que ses droits par dossier.']
            : ['Cette personne aura tous les droits sur tous les dossiers, les utilisateurs et le journal d’audit.'] });
        if (ok) act(u, { is_admin: !u.is_admin }, 'Droits mis à jour.');
      } }, u.is_admin ? 'Retirer admin' : 'Nommer admin'),
      h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: () => resetPassword(api, u, msg) }, 'Réinitialiser le mot de passe'));
    const accessBtn = h('button', { type: 'button', class: 'btn btn-small', 'data-access': u.id, onclick: () => showAccess(api, u) }, 'Droits effectifs');
    return h('tr', {}, h('td', {}, u.email), h('td', {}, h('span', { class: `badge badge-${u.is_active ? 'ok' : 'error'}` }, u.is_active ? 'Actif' : 'Désactivé'),
        u.must_change_password ? h('span', { class: 'badge badge-warn' }, 'Mot de passe à changer') : null),
      h('td', {}, u.is_admin ? h('span', { class: 'badge badge-admin' }, 'Administrateur') : 'Utilisateur'),
      h('td', {}, groupChips(u.groups)),
      h('td', {}, formatDate(u.last_login_at)), h('td', {}, h('div', { class: 'actions' }, accessBtn, actions)));
  });

  replace(main, pageHeader('Utilisateurs'), msg, createForm(api, reload),
    h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', {}, `${users.length} compte${users.length > 1 ? 's' : ''}`),
      h('thead', {}, h('tr', {}, ['E-mail', 'État', 'Rôle global', 'Groupes', 'Dernière connexion', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, rows))),
    h('p', { class: 'help' }, 'Les droits sur les dossiers se gèrent dans « Dossiers et droits » (par personne) et dans ', h('a', { href: '#/admin/groups' }, 'Groupes'), ' (par groupe). « Droits effectifs » montre le résultat et son origine.'),
    missingApi('Sessions et tokens des autres utilisateurs', 'l’API ne permet pas de les lister ; désactiver un compte ferme ses sessions et bloque ses tokens.'),
    missingApi('Suppression de compte', 'non prévue par l’API ; désactivez le compte.'));
}

function createForm(api, reload) {
  const email = h('input', { type: 'email', required: true, autocomplete: 'off' });
  const password = h('input', { type: 'password', required: true, autocomplete: 'new-password', minlength: '12' });
  const admin = h('input', { type: 'checkbox' });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le compte');
  const msg = h('div', {});
  const form = h('form', { class: 'card', novalidate: true }, h('h2', {}, 'Nouveau compte'),
    h('div', { class: 'inline-form' }, field({ label: 'E-mail', input: email }),
      field({ label: 'Mot de passe initial', input: password, help: '12 caractères minimum ; à transmettre par un canal sûr. La personne devra le changer à sa première connexion.' })),
    h('div', { class: 'checks' }, h('label', {}, admin, 'Administrateur')), msg, submit);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!email.value.includes('@')) { markInvalid(email, 'Adresse e-mail invalide.'); email.focus(); return; }
    if (password.value.length < 12) { markInvalid(password, 'Au moins 12 caractères.'); password.focus(); return; }
    busy(submit, true, 'Création…');
    try { await api.createUser({ email: email.value.trim(), password: password.value, is_admin: admin.checked }); reload(); }
    catch (err) { busy(submit, false); formMessage(msg, 'error', err.message); }
  });
  return form;
}

function resetPassword(api, user, msg) {
  const input = h('input', { type: 'password', autocomplete: 'new-password', minlength: '12', 'data-autofocus': true });
  const local = h('div', {});
  let dialog;
  const save = h('button', { type: 'button', class: 'btn btn-primary', onclick: async () => {
    if (input.value.length < 12) { markInvalid(input, 'Au moins 12 caractères.'); input.focus(); return; }
    busy(save, true);
    try { await api.updateUser(user.id, { password: input.value }); dialog.close(); formMessage(msg, 'ok', `Mot de passe de ${user.email} réinitialisé ; ses sessions sont fermées.`); }
    catch (err) { busy(save, false); formMessage(local, 'error', err.message); }
  } }, 'Réinitialiser');
  dialog = openDialog({ title: `Nouveau mot de passe pour ${user.email}`,
    body: h('div', {}, field({ label: 'Nouveau mot de passe', input, help: 'Ses sessions actuelles seront fermées et elle devra changer ce mot de passe à sa prochaine connexion. Ses tokens sont refusés tant qu’elle ne l’a pas changé.' }), local),
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'), save] });
  input.focus();
}


/** Droits effectifs d'un compte et leur origine (accès direct, groupe, hérité), dans une boîte de dialogue. */
async function showAccess(api, user) {
  const body = h('div', {}, loadingState('Calcul des droits…'));
  let dialog;
  dialog = openDialog({ title: `Droits effectifs de ${user.email}`, body,
    actions: [h('button', { type: 'button', class: 'btn', 'data-autofocus': true, onclick: () => dialog.close() }, 'Fermer')] });
  try {
    const data = await api.userAccess(user.id);
    replace(body, h('p', {}, 'Groupes : ', groupChips(data.groups)), accessTable(data),
      h('details', {}, h('summary', {}, 'Règles appliquées'), h('ul', {}, RULES_HELP.map((t) => h('li', {}, t)))));
  } catch (err) { replace(body, errorState(err, { onRetry: () => { dialog.close(); showAccess(api, user); }, what: 'les droits' })); }
}
