// Point d'entrée : routage, garde d'authentification, navigation selon le profil, hors ligne.
import { createApi } from './api.js';
import { announce, clear, deniedState, errorState, h, loadingState, stateBox } from './dom.js';
import { accountLinks, canUpload, navFor } from './perm.js';
import { buildHash, matchRoute, parseHash } from './router.js';
import { loadSession, resetState, state } from './store.js';
import * as account from './views/account.js';
import * as activity from './views/activity.js';
import * as assetView from './views/asset.js';
import * as dashboard from './views/dashboard.js';
import * as explorer from './views/explorer.js';
import * as folders from './views/folders.js';
import * as ingest from './views/ingest.js';
import * as jobs from './views/jobs.js';
import * as library from './views/library.js';
import * as login from './views/login.js';
import * as passwordRequired from './views/password-required.js';
import * as settingsView from './views/settings.js';
import * as setup from './views/setup.js';
import * as storages from './views/storages.js';
import * as upload from './views/upload.js';
import * as users from './views/users.js';

function safeSessionStorage() {
  try { const s = window.sessionStorage; s.setItem('mam.t', '1'); s.removeItem('mam.t'); return s; } catch { return null; }
}

const routes = [
  { path: '/login', view: login, public: true },
  { path: '/setup', view: setup, public: true },
  { path: '/change-password', view: passwordRequired },
  { path: '/', view: dashboard, nav: 'dashboard' },
  { path: '/library', view: library, nav: 'library' },
  { path: '/assets/:id', view: assetView, nav: 'library' },
  { path: '/upload', view: upload, nav: 'upload' },
  { path: '/jobs', view: jobs, nav: 'jobs' },
  { path: '/ingest', view: ingest, nav: 'ingest' },
  { path: '/storages', view: storages, nav: 'storages', admin: true },
  { path: '/activity', view: activity, nav: 'activity' },
  { path: '/account', view: account, nav: 'account' },
  { path: '/folders', view: explorer, nav: 'folders' },
  { path: '/admin/folders', view: folders, nav: 'folders' },
  { path: '/admin/users', view: users, nav: 'users', admin: true },
  { path: '/admin/settings', view: settingsView, nav: 'settings', admin: true },
];

const main = document.getElementById('main');
const header = document.getElementById('app-header');
let current = { controller: null, cleanup: null };

const api = createApi({ storage: safeSessionStorage(), onUnauthorized: sessionExpired });

/** 401 sur une requête : session expirée ou révoquée → page de connexion, retour prévu ensuite. */
function sessionExpired() {
  const { path } = parseHash(location.hash);
  if (path === '/login' || path === '/setup') return;
  resetState();
  location.hash = buildHash('/login', { expired: '1', next: location.hash.slice(1) || '/' });
}

export function navigate(path, params) { location.hash = buildHash(path, params); }

function renderHeader(activeNav) {
  clear(header);
  if (!state.me) { header.hidden = true; return; }
  header.hidden = false;
  const locked = Boolean(state.me.must_change_password);   // mot de passe à changer : seulement la déconnexion
  const items = locked ? [] : navFor(state.me, state.folders || []);
  const navList = h('ul', { id: 'nav-list', class: 'nav-list' }, items.map((item) =>
    h('li', {}, h('a', { href: item.href, 'aria-current': item.id === activeNav ? 'page' : null }, item.label))));
  const toggle = h('button', { type: 'button', class: 'btn nav-toggle', 'aria-expanded': 'false', 'aria-controls': 'nav-list',
    onclick: () => {
      const open = toggle.getAttribute('aria-expanded') === 'true';
      toggle.setAttribute('aria-expanded', String(!open));
      navList.classList.toggle('open', !open);
    } }, 'Menu');
  const logout = h('button', { type: 'button', class: 'btn btn-quiet', onclick: async () => {
    logout.disabled = true;
    try { await api.logout(); } catch { /* jeton déjà effacé localement */ }
    resetState();
    navigate('/login', { bye: '1' });
  } }, 'Se déconnecter');
  // Recherche disponible sur toutes les pages (touche « / ») : ouvre les résultats dans « Médias ».
  const query = h('input', { type: 'search', name: 'q', id: 'global-search', placeholder: 'Rechercher un média…',
    'aria-label': 'Rechercher un média (raccourci : /)', autocomplete: 'off' });
  const search = h('form', { role: 'search', class: 'global-search', 'aria-label': 'Recherche' }, query,
    h('button', { type: 'submit', class: 'btn' }, 'Rechercher'));
  search.addEventListener('submit', (e) => {
    e.preventDefault();
    const q = query.value.trim();
    navigate('/library', q ? { q } : {});
  });
  const accountNav = locked ? null : h('ul', { class: 'account-links', 'aria-label': 'Compte' },
    accountLinks(state.me).map((l) => h('li', {}, h('a', { href: l.href, 'aria-current': l.id === activeNav ? 'page' : null }, l.label))));
  header.append(
    h('a', { class: 'brand', href: '#/' }, 'MAM'),
    locked ? null : toggle,
    h('nav', { 'aria-label': 'Navigation principale' }, navList),
    locked ? null : search,
    !locked && canUpload(state.folders || []) ? h('a', { class: 'btn btn-primary header-upload', href: '#/upload',
      'aria-current': activeNav === 'upload' ? 'page' : null }, 'Déposer') : null,
    h('div', { class: 'user-box' },
      h('span', { class: 'user-email' }, state.me.email),
      state.me.is_admin ? h('span', { class: 'badge badge-admin' }, 'Administrateur') : null,
      accountNav, logout));
}

async function render() {
  if (current.controller) current.controller.abort();
  if (current.cleanup) { try { current.cleanup(); } catch { /* ignoré */ } }
  current = { controller: new AbortController(), cleanup: null };
  const { signal } = current.controller;
  const { path, params } = parseHash(location.hash);
  const match = matchRoute(routes, path);

  if (!match) {
    renderHeader(null);
    clear(main).append(stateBox({ kind: 'empty', title: 'Page introuvable', message: 'Cette adresse ne correspond à aucune page.',
      actions: [h('a', { class: 'btn', href: '#/' }, 'Tableau de bord')] }));
    return;
  }
  const { route, args } = match;
  if (!route.public) {
    if (!api.hasSession()) { navigate('/login', { next: location.hash.slice(1) || '/' }); return; }
    if (!state.me) {
      clear(main).append(loadingState('Ouverture de la session…'));
      try { await loadSession(api); } catch (err) {
        if (signal.aborted || err.kind === 'unauthorized') return;
        clear(main).append(errorState(err, { onRetry: render, what: 'votre session' }));
        return;
      }
    }
  }
  if (!route.public && state.me.must_change_password && path !== '/change-password') { navigate('/change-password'); return; }
  renderHeader(route.public ? null : route.nav);
  if (route.admin && !state.me.is_admin) {
    clear(main).append(deniedState('Cette page est réservée aux administrateurs.'));
    focusTitle();
    return;
  }
  clear(main).append(loadingState());
  const ctx = { api, state, params, args, signal, main, navigate, refresh: render, refreshHeader: () => renderHeader(route.nav) };
  try {
    current.cleanup = (await route.view.render(ctx)) || null;
  } catch (err) {
    if (signal.aborted || (err && err.name === 'AbortError')) return;
    if (err && err.kind === 'unauthorized') return;  // redirection déjà faite
    clear(main).append(errorState(err, { onRetry: render }));
  }
  if (!signal.aborted) focusTitle();
}

/** Focus après navigation : élément marqué data-autofocus, sinon le titre de la page. */
function focusTitle() {
  const target = main.querySelector('[data-autofocus]') || document.getElementById('page-title');
  if (target) target.focus();
}

function updateOnline() {
  const offline = !navigator.onLine;
  document.getElementById('offline-banner').hidden = !offline;
  document.body.classList.toggle('is-offline', offline);
  announce(offline ? 'Connexion perdue : vous êtes hors ligne.' : 'Connexion rétablie.', offline);
}

// Raccourci « / » : aller à la recherche (sauf pendant une saisie).
document.addEventListener('keydown', (e) => {
  if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
  const el = document.activeElement;
  if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
  const field = document.getElementById('global-search');
  if (field) { e.preventDefault(); field.focus(); }
});
window.addEventListener('hashchange', render);
window.addEventListener('offline', updateOnline);
window.addEventListener('online', () => { updateOnline(); render(); });
if (!navigator.onLine) updateOnline();
render();
