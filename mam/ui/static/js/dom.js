// Composants d'interface réutilisables. Le texte est toujours inséré via textContent
// (jamais innerHTML) : aucune donnée serveur ne peut injecter de HTML.
import { statusLabel } from './format.js';

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) { while (el.firstChild) el.firstChild.remove(); return el; }

/** Remplace le contenu d'un élément ; ignore null / undefined / false (contrairement à replaceChildren). */
export function replace(el, ...children) { clear(el); return append(el, children); }

/** Message pour les technologies d'assistance (zones live déclarées dans index.html). */
export function announce(message, assertive = false) {
  const region = document.getElementById(assertive ? 'alerter' : 'announcer');
  if (!region) return;
  region.textContent = '';
  setTimeout(() => { region.textContent = message; }, 50);
}

export function setPageTitle(text) { document.title = `${text} — MAM`; }

/** Titre de page focalisé après navigation (annonce la nouvelle page au lecteur d'écran). */
export function pageHeader(title, ...extra) {
  setPageTitle(title);
  return h('div', { class: 'page-header' }, h('h1', { tabindex: '-1', id: 'page-title' }, title), ...extra);
}

const STATE_ICONS = { loading: '⏳', empty: '∅', error: '⚠', denied: '⛔', offline: '⇌', info: 'ℹ' };

export function stateBox({ kind = 'info', title, message, actions = [] }) {
  const role = kind === 'error' || kind === 'denied' || kind === 'offline' ? 'alert' : 'status';
  return h('section', { class: `state state-${kind}`, role },
    h('span', { class: 'state-icon', 'aria-hidden': 'true' }, STATE_ICONS[kind] || ''),
    h('div', {},
      title ? h('p', { class: 'state-title' }, title) : null,
      message ? h('p', {}, message) : null,
      actions.length ? h('div', { class: 'actions' }, actions) : null));
}

export const loadingState = (label = 'Chargement…') =>
  h('div', { class: 'state state-loading', role: 'status', 'aria-live': 'polite' },
    h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, label));

/** État d'erreur adapté au type d'erreur API, avec action de reprise. */
export function errorState(err, { onRetry, what = 'ces données' } = {}) {
  const retry = onRetry ? [h('button', { type: 'button', class: 'btn', onclick: onRetry }, 'Réessayer')] : [];
  switch (err && err.kind) {
    case 'forbidden':
      return stateBox({ kind: 'denied', title: 'Accès refusé', message: err.message,
        actions: [h('a', { class: 'btn', href: '#/' }, 'Retour au tableau de bord')] });
    case 'not_found':
      return stateBox({ kind: 'empty', title: 'Introuvable', message: err.message,
        actions: [h('a', { class: 'btn', href: '#/library' }, 'Retour à la bibliothèque')] });
    case 'network':
      return stateBox({ kind: 'offline', title: 'Hors ligne', message: err.message, actions: retry });
    case 'unavailable':
      return stateBox({ kind: 'error', title: 'Service indisponible', message: err.message, actions: retry });
    case 'unauthorized':
      return stateBox({ kind: 'denied', title: 'Session expirée', message: err.message,
        actions: [h('a', { class: 'btn', href: '#/login' }, 'Se reconnecter')] });
    default:
      return stateBox({ kind: 'error', title: `Impossible de charger ${what}`,
        message: (err && err.message) || 'Erreur inattendue.', actions: retry });
  }
}

export const deniedState = (message = 'Cette page est réservée aux personnes autorisées.') =>
  stateBox({ kind: 'denied', title: 'Accès refusé', message,
    actions: [h('a', { class: 'btn', href: '#/' }, 'Retour au tableau de bord')] });

/** Indication d'une fonction absente de l'API : jamais simulée. */
export const missingApi = (feature, detail) =>
  h('p', { class: 'notice notice-missing' }, h('strong', {}, `${feature} : non disponible. `), detail);

export function statusBadge(status) {
  return h('span', { class: `badge badge-${status}` }, statusLabel(status));
}

/** Message inline (succès, erreur) près d'un formulaire. */
export function formMessage(container, kind, text) {
  clear(container);
  if (!text) return;
  container.append(h('p', { class: `form-msg form-msg-${kind}`, role: kind === 'error' ? 'alert' : 'status' }, text));
}

// --- Dialogues (élément <dialog> natif : piège du focus et touche Échap gérés par le navigateur) ---

export function openDialog({ title, body, actions, onClose }) {
  const id = `dlg-${Math.random().toString(36).slice(2)}`;
  const trigger = document.activeElement;
  const dialog = h('dialog', { class: 'dialog', 'aria-labelledby': `${id}-t` },
    h('h2', { id: `${id}-t` }, title), body, h('div', { class: 'actions dialog-actions' }, actions));
  dialog.addEventListener('close', () => {
    dialog.remove();
    if (onClose) onClose(dialog.returnValue);
    if (trigger && trigger.isConnected) trigger.focus();
  });
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}

/** Confirmation d'action destructrice : conséquences explicites, bouton d'annulation par défaut. */
export function confirmDialog({ title, message, consequences = [], confirmLabel = 'Confirmer', danger = true }) {
  return new Promise((resolve) => {
    let dialog;
    const cancel = h('button', { type: 'button', class: 'btn', autofocus: true, onclick: () => dialog.close('cancel') }, 'Annuler');
    const ok = h('button', { type: 'button', class: danger ? 'btn btn-danger' : 'btn btn-primary',
      onclick: () => dialog.close('confirm') }, confirmLabel);
    dialog = openDialog({
      title,
      body: h('div', {}, message ? h('p', {}, message) : null,
        consequences.length ? h('ul', { class: 'consequences' }, consequences.map((c) => h('li', {}, c))) : null),
      actions: [cancel, ok],
      onClose: (v) => resolve(v === 'confirm'),
    });
  });
}

/** Champ de formulaire étiqueté, avec aide liée par aria-describedby. */
export function field({ label, input, help, id }) {
  const fid = id || input.id || `f-${Math.random().toString(36).slice(2)}`;
  input.id = fid;
  const helpEl = help ? h('p', { class: 'help', id: `${fid}-help` }, help) : null;
  if (helpEl) input.setAttribute('aria-describedby', `${fid}-help`);
  return h('div', { class: 'field' }, h('label', { for: fid }, label), input, helpEl);
}

export function markInvalid(input, message) {
  input.setAttribute('aria-invalid', 'true');
  let err = document.getElementById(`${input.id}-err`);
  if (!err) {
    err = h('p', { class: 'field-error', id: `${input.id}-err` });
    input.after(err);
    input.setAttribute('aria-describedby', `${input.getAttribute('aria-describedby') || ''} ${err.id}`.trim());
  }
  err.textContent = message;
}

export function busy(button, isBusy, busyLabel = 'Patientez…') {
  if (isBusy) {
    button.dataset.label = button.textContent;
    button.textContent = busyLabel;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
  } else {
    button.textContent = button.dataset.label || button.textContent;
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
}
