// Composants d'interface réutilisables. Le texte est toujours inséré via textContent
// (jamais innerHTML) : aucune donnée serveur ne peut injecter de HTML.
import { statusLabel } from './format.js';
import { icon } from './icons.js';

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

export function setPageTitle(text) { document.title = `${text} — Theia`; }

/** Titre de page focalisé après navigation (annonce la nouvelle page au lecteur d'écran). */
export function pageHeader(title, ...extra) {
  setPageTitle(title);
  // États (badges) et aides « ? » restent collés au titre ; le reste (boutons, sous-titre) suit à droite.
  const flat = extra.flat(Infinity);
  const hints = flat.filter((x) => x instanceof Node && (x.classList?.contains('hint-wrap') || x.classList?.contains('badge')));
  return h('div', { class: 'page-header' },
    h('div', { class: 'page-title' }, h('h1', { tabindex: '-1', id: 'page-title' }, title), hints),
    flat.filter((x) => !hints.includes(x)));
}

let hintSeq = 0;
/** Aide discrète : bouton « ? » dont le texte s'affiche au survol ou au focus clavier (description accessible du
 * bouton). Remplace les paragraphes d'explication permanents : l'écran reste dense, l'aide reste à un geste. */
export function hint(...content) {
  const id = `hint-${(hintSeq += 1)}`;
  const toggle = (btn, open) => btn.setAttribute('aria-expanded', String(open));
  // Clic ou toucher : ouvre/ferme (écrans tactiles sans survol) ; Échap ou perte du focus : ferme.
  return h('span', { class: 'hint-wrap', onmouseleave: (e) => e.currentTarget.firstChild?.removeAttribute('data-dismissed') },
    h('button', { type: 'button', class: 'hint', 'aria-label': 'Aide', 'aria-describedby': id, 'aria-expanded': 'false',
      onclick: (e) => { e.preventDefault(); e.stopPropagation(); e.currentTarget.removeAttribute('data-dismissed');
        toggle(e.currentTarget, e.currentTarget.getAttribute('aria-expanded') !== 'true'); },
      // Échap ferme l'aide même sous le pointeur (WCAG 1.4.13) ; elle se rouvre au prochain survol.
      onkeydown: (e) => { if (e.key === 'Escape') { toggle(e.currentTarget, false); e.currentTarget.setAttribute('data-dismissed', ''); e.stopPropagation(); } },
      onblur: (e) => toggle(e.currentTarget, false) }, '?'),
    h('span', { class: 'hint-tip', role: 'tooltip', id }, ...content));
}

/** Bouton ou lien avec pictogramme (le texte reste le nom accessible ; l'icône est décorative). */
export function iconButton(label, name, attrs = {}) {
  return h(attrs.href ? 'a' : 'button', { type: attrs.href ? null : 'button', class: 'btn', ...attrs }, icon(name), label);
}

const STATE_ICONS = { empty: 'empty', error: 'alert', denied: 'lock', offline: 'wifi', info: 'info' };

export function stateBox({ kind = 'info', title, message, actions = [] }) {
  const role = kind === 'error' || kind === 'denied' || kind === 'offline' ? 'alert' : 'status';
  return h('section', { class: `state state-${kind}`, role },
    h('span', { class: 'state-icon', 'aria-hidden': 'true' }, icon(STATE_ICONS[kind] || 'info', { size: 20 })),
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

/** Confirmation renforcée : le bouton ne s'active qu'une fois le mot exact saisi (ex. « Supprimer »). Résout avec le
 *  mot saisi (à transmettre à l'API, qui le revérifie) ou null si l'utilisateur annule. */
export function typedConfirmDialog({ title, message, consequences = [], word = 'Supprimer', confirmLabel = 'Supprimer définitivement' }) {
  return new Promise((resolve) => {
    let dialog;
    const fid = `typed-${Math.random().toString(36).slice(2)}`;
    const input = h('input', { type: 'text', id: fid, autocomplete: 'off', spellcheck: 'false', 'aria-describedby': `${fid}-help` });
    const cancel = h('button', { type: 'button', class: 'btn', onclick: () => dialog.close('cancel') }, 'Annuler');
    const ok = h('button', { type: 'button', class: 'btn btn-danger', disabled: true, onclick: () => dialog.close('confirm') }, confirmLabel);
    const sync = () => { ok.disabled = input.value.trim() !== word; };
    input.addEventListener('input', sync);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !ok.disabled) { e.preventDefault(); dialog.close('confirm'); } });
    dialog = openDialog({
      title,
      body: h('div', {}, message ? h('p', {}, message) : null,
        consequences.length ? h('ul', { class: 'consequences' }, consequences.map((c) => h('li', {}, c))) : null,
        h('div', { class: 'field typed-confirm' }, h('label', { for: fid }, 'Pour confirmer, saisissez ', h('strong', {}, `« ${word} »`)),
          input, h('p', { class: 'help', id: `${fid}-help` }, 'Le bouton de suppression s’active quand le mot est saisi exactement (majuscule comprise).'))),
      actions: [cancel, ok],
      onClose: (v) => resolve(v === 'confirm' ? input.value.trim() : null),
    });
    input.focus();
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

// --- Menu contextuel ---------------------------------------------------------------------------
let openMenu = null;

/** Ferme le menu contextuel ouvert (le cas échéant) et rend le focus à son élément d'origine. */
export function closeContextMenu({ restoreFocus = true } = {}) {
  if (!openMenu) return;
  const { menu, returnFocus, cleanup } = openMenu;
  openMenu = null;
  cleanup();
  menu.remove();
  if (restoreFocus && returnFocus && document.contains(returnFocus)) returnFocus.focus();
}

export const isContextMenuOpen = () => openMenu !== null;

/**
 * Menu contextuel accessible (clic droit, touche Menu ou Maj+F10) : role="menu", flèches haut/bas,
 * Début/Fin, Entrée, Échap ou Tab pour fermer. Les actions restent aussi disponibles sans clic droit
 * dans la page (boutons) : le menu n'est jamais le seul moyen d'agir.
 * items : [{ label, action, disabled, hint, danger }] (danger : action destructrice, séparée et en rouge)
 */
export function openContextMenu({ x, y, label, items, returnFocus }) {
  closeContextMenu({ restoreFocus: false });
  const menu = h('div', { class: 'context-menu', role: 'menu', 'aria-label': label });
  const buttons = items.map((item) => {
    const b = h('button', { type: 'button', role: 'menuitem', class: `context-item${item.danger ? ' is-danger' : ''}`, tabindex: '-1',
      'aria-disabled': item.disabled ? 'true' : null, title: item.disabled ? item.hint || null : null }, item.label);
    b.addEventListener('click', () => {
      if (item.disabled) return;
      closeContextMenu({ restoreFocus: true });
      item.action();
    });
    return b;
  });
  append(menu, buttons);
  document.body.append(menu);
  const rect = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - rect.width - 8)) + window.scrollX}px`;
  menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - rect.height - 8)) + window.scrollY}px`;
  const focusAt = (i) => buttons[(i + buttons.length) % buttons.length].focus();
  const onKey = (e) => {
    const i = buttons.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); focusAt(i + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); focusAt(i - 1); }
    else if (e.key === 'Home') { e.preventDefault(); focusAt(0); }
    else if (e.key === 'End') { e.preventDefault(); focusAt(buttons.length - 1); }
    else if (e.key === 'Escape') { e.preventDefault(); closeContextMenu(); }
    else if (e.key === 'Tab') { e.preventDefault(); closeContextMenu(); }
  };
  const onOutside = (e) => { if (!menu.contains(e.target)) closeContextMenu({ restoreFocus: false }); };
  const onScroll = () => closeContextMenu({ restoreFocus: false });
  menu.addEventListener('keydown', onKey);
  document.addEventListener('pointerdown', onOutside, true);
  window.addEventListener('resize', onScroll);
  window.addEventListener('scroll', onScroll, true);
  openMenu = { menu, returnFocus, cleanup: () => {
    document.removeEventListener('pointerdown', onOutside, true);
    window.removeEventListener('resize', onScroll);
    window.removeEventListener('scroll', onScroll, true);
  } };
  focusAt(0);
  return menu;
}

/** Position d'ouverture au clavier : sous l'élément ciblé. */
export function menuAnchor(el) {
  const r = el.getBoundingClientRect();
  return { x: r.left + 24, y: r.bottom };
}
