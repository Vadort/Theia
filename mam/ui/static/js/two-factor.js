// Double authentification du compte connecté : activation (QR code, codes de secours), désactivation. Utilisée par « Mon compte »
// et par l'écran imposé après la connexion (mam/mfa.py).
import { busy, errorState, field, formMessage, h, loadingState, openDialog, replace } from './dom.js';
import { copyText } from './copy.js';

export const codeInput = (extra = {}) => h('input', { type: 'text', autocomplete: 'one-time-code', autocapitalize: 'none', spellcheck: 'false', maxlength: '40', required: true, ...extra });

/** Codes de secours : affichés une seule fois, à enregistrer avant de continuer. */
function recoveryCodes(codes, onDone, doneLabel) {
  const text = codes.join('\n');
  const msg = h('div', { 'aria-live': 'polite' });
  return h('div', {},
    h('p', { class: 'notice notice-warn' }, 'Gardez ces codes de secours en lieu sûr. Chacun remplace une fois le code du téléphone, si vous le perdez. Ils ne seront plus affichés.'),
    h('pre', { class: 'recovery-codes', translate: 'no', tabindex: '0', 'aria-label': 'Codes de secours' }, text),
    h('div', { class: 'actions' },
      h('button', { type: 'button', class: 'btn', onclick: async () => {
        try { await copyText(text); formMessage(msg, 'ok', 'Codes copiés.'); } catch { formMessage(msg, 'error', 'Copie impossible : sélectionnez les codes à la main.'); }
      } }, 'Copier les codes'),
      h('button', { type: 'button', class: 'btn btn-primary', onclick: onDone }, doneLabel)), msg);
}

/** Étapes d'activation dans `host`. `askPassword` : mot de passe exigé d'abord ; `onDone` : une fois les codes de secours enregistrés. */
export function enrollment(api, host, { askPassword, onDone, doneLabel = 'J’ai gardé mes codes' }) {
  const scan = (start) => {
    const code = codeInput({ inputmode: 'numeric', maxlength: '7' });
    const msg = h('div', { 'aria-live': 'polite' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Activer');
    const form = h('form', { novalidate: true },
      h('p', {}, 'Scannez ce code avec une application d’authentification (Aegis, FreeOTP, Google Authenticator, Microsoft Authenticator…).'),
      h('img', { class: 'totp-qr', src: start.qr, alt: 'QR code à scanner', width: '200', height: '200' }),
      h('details', {}, h('summary', {}, 'Saisir la clé à la main'), h('p', { class: 'totp-key', translate: 'no' }, start.secret.match(/.{1,4}/g).join(' '))),
      field({ label: 'Code à 6 chiffres affiché par l’application', input: code }), msg, submit);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      busy(submit, true, 'Vérification…');
      try { replace(host, recoveryCodes((await api.confirmTotp(code.value)).recovery_codes, onDone, doneLabel)); } catch (err) {
        busy(submit, false);
        formMessage(msg, 'error', err.message);
        code.select();
      }
    });
    replace(host, form);
    code.focus();
  };
  const begin = async (password = '') => scan(await api.startTotp(password));
  if (!askPassword) {
    replace(host, loadingState());
    begin().catch((err) => replace(host, errorState(err, { onRetry: () => enrollment(api, host, { askPassword, onDone, doneLabel }), what: 'la double authentification' })));
    return;
  }
  const password = h('input', { type: 'password', autocomplete: 'current-password', required: true });
  const msg = h('div', { 'aria-live': 'polite' });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Continuer');
  const form = h('form', { novalidate: true }, field({ label: 'Mot de passe actuel', input: password }), msg, submit);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    busy(submit, true, 'Vérification…');
    try { await begin(password.value); } catch (err) { busy(submit, false); formMessage(msg, 'error', err.message); password.select(); }
  });
  replace(host, form);
  password.focus();
}

/** Fenêtre qui demande un code (et le mot de passe), puis appelle `run`. */
function codeDialog({ title, help, withPassword, label, danger, run }) {
  const password = h('input', { type: 'password', autocomplete: 'current-password' });
  const code = codeInput();
  const msg = h('div', { 'aria-live': 'polite' });
  const body = h('div', {}, h('p', {}, help), withPassword ? field({ label: 'Mot de passe actuel', input: password }) : null,
    field({ label: 'Code à 6 chiffres ou code de secours', input: code }), msg);
  const ok = h('button', { type: 'button', class: `btn ${danger ? 'btn-danger' : 'btn-primary'} requires-online`, onclick: async () => {
    busy(ok, true, 'Vérification…');
    try { await run({ code: code.value, password: password.value }, { body, dialog, ok }); } catch (err) { busy(ok, false); formMessage(msg, 'error', err.message); }
  } }, label);
  const dialog = openDialog({ title, body, actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'), ok] });
  (withPassword ? password : code).focus();
}

/** Section « Double authentification » de Mon compte ; vide si elle n'est pas proposée à ce compte. */
export async function loadTwoFactor(api, section) {
  const title = h('h2', { id: 'h-2fa' }, 'Double authentification');
  const reload = () => loadTwoFactor(api, section);
  let s;
  try { s = await api.totp(); } catch (err) { section.hidden = false; replace(section, title, errorState(err, { onRetry: reload, what: 'la double authentification' })); return; }
  section.hidden = !s.available;
  if (!s.available) return;
  const card = h('div', { class: 'card' });
  if (!s.enabled) {
    replace(card, h('p', {}, 'En plus du mot de passe, un code de votre téléphone est demandé à chaque connexion. Un mot de passe volé ne suffit plus.'),
      h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: () => enrollment(api, card, { askPassword: true, onDone: reload }) }, 'Activer'));
  } else {
    replace(card, h('p', {}, h('span', { class: 'badge badge-ok' }, 'Active'), ` Codes de secours restants : ${s.recovery_left}.`),
      s.required ? h('p', { class: 'help' }, 'Imposée par un administrateur : elle ne peut pas être désactivée.') : null,
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn requires-online', onclick: () => codeDialog({ title: 'Nouveaux codes de secours', help: 'Les anciens codes ne marcheront plus.', label: 'Créer les codes',
          run: async ({ code }, { body, dialog, ok }) => {
            const { recovery_codes: codes } = await api.renewRecoveryCodes(code);
            ok.remove();
            replace(body, recoveryCodes(codes, () => { dialog.close(); reload(); }, 'J’ai gardé mes codes'));
          } }) }, 'Nouveaux codes de secours…'),
        s.required ? null : h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: () => codeDialog({ title: 'Désactiver la double authentification', withPassword: true, danger: true,
          help: 'Votre mot de passe suffira de nouveau pour vous connecter.', label: 'Désactiver', run: async (v, { dialog }) => { await api.disableTotp(v.password, v.code); dialog.close(); reload(); } }) }, 'Désactiver…')));
  }
  replace(section, title, card);
}
