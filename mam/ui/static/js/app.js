// Point d'entrée : routage, garde d'authentification, navigation selon le profil, hors ligne.
import { createApi } from './api.js';
import { announce, append, clear, deniedState, errorState, h, loadingState, openDialog, stateBox } from './dom.js';
import { icon, logo } from './icons.js';
import { THEMES, applyTheme, setTheme, storedTheme } from './theme.js';
import { startTranslation } from './i18n.js';
import { accountLinks, canUpload, capLabel, hasCap, navFor } from './perm.js';
import { buildHash, matchRoute, parseHash } from './router.js';
import { enhanceSelects } from './select-menu.js';
import { loadSession, resetState, state } from './store.js';
import { watchFailures } from './toasts.js';
import { jobsBadge, workflowsBadge } from './jobs-count.js';

function safeSessionStorage() {
  try { const s = window.sessionStorage; s.setItem('mam.t', '1'); s.removeItem('mam.t'); return s; } catch { return null; }
}

// Chaque page est téléchargée à sa première ouverture (ou au survol de son lien) : l'ouverture de Theia reste légère.
const routes = [
  { path: '/login', load: () => import('./views/login.js'), public: true },
  { path: '/setup', load: () => import('./views/setup.js'), public: true },
  { path: '/change-password', load: () => import('./views/password-required.js') },
  { path: '/two-factor', load: () => import('./views/two-factor-required.js') },
  { path: '/', load: () => import('./views/dashboard.js'), nav: 'dashboard' },
  { path: '/library', load: () => import('./views/library.js'), nav: 'library' },
  { path: '/assets/:id', load: () => import('./views/asset.js'), nav: 'library' },
  { path: '/upload', load: () => import('./views/upload.js'), nav: 'upload' },
  { path: '/jobs', load: () => import('./views/jobs.js'), nav: 'jobs' },
  { path: '/ingest', load: () => import('./views/ingest.js'), nav: 'ingest', cap: 'ingest.view' },
  { path: '/workflows', load: () => import('./views/workflows.js'), nav: 'workflows', cap: 'workflows.view' },
  { path: '/mxl', load: () => import('./views/mxl.js'), nav: 'mxl', cap: 'mxl.view' },
  { path: '/storages', load: () => import('./views/storages.js'), nav: 'storages', cap: 'storages.view' },
  { path: '/rundowns', load: () => import('./views/rundowns.js'), nav: 'rundowns', cap: 'rundowns.view' },
  { path: '/activity', load: () => import('./views/activity.js'), nav: 'activity', cap: ['activity.view', 'stats.view'] },
  { path: '/account', load: () => import('./views/account.js'), nav: 'account' },
  { path: '/folders', load: () => import('./views/explorer.js'), nav: 'folders' },
  { path: '/admin/folders', load: () => import('./views/folders.js'), nav: 'folders' },
  { path: '/admin/users', load: () => import('./views/users.js'), nav: 'users', cap: 'users.manage' },
  { path: '/admin/groups', load: () => import('./views/groups.js'), nav: 'groups', cap: 'groups.manage' },
  { path: '/admin/directory', load: () => import('./views/directory.js'), nav: 'directory', cap: 'directory.manage' },
  { path: '/admin/settings', load: () => import('./views/settings.js'), nav: 'settings', cap: 'settings.manage' },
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

/** Compte limité à une étape imposée : mot de passe à changer, ou double authentification à activer. */
const locked = (me) => Boolean(me.must_change_password || me.two_factor_required);

export function navigate(path, params) { location.hash = buildHash(path, params); }

const NAV_ICONS = { dashboard: 'home', library: 'media', jobs: 'jobs', ingest: 'ingest', workflows: 'flow', rundowns: 'list', mxl: 'activity', storages: 'storage', folders: 'folder',
  activity: 'activity', users: 'users', groups: 'users', directory: 'lock', settings: 'settings', account: 'user' };
const sidebar = document.getElementById('app-sidebar');
let badgeTimer = null;

function showBadge(nav, badge) {
  const link = sidebar.querySelector(`a[data-nav="${nav}"]`);
  const desc = document.getElementById(`${nav}-badge-desc`);
  if (link) {
    if (badge) { link.dataset.badge = badge.text; link.dataset.badgeKind = badge.kind; } else { delete link.dataset.badge; delete link.dataset.badgeKind; }
  }
  if (desc) desc.textContent = badge ? badge.label : '';
}
const showJobsBadge = (counts) => showBadge('jobs', jobsBadge(counts));
document.addEventListener('mam:jobs-counts', (e) => showJobsBadge(e.detail));

// Pop-up « workflow ou proxy en échec » : suivi pendant toute la session, quelle que soit la page.
let failures = null;
function followFailures() {
  const user = state.me && !locked(state.me) ? state.me.id : null;
  if (failures?.user === user) return;
  failures?.stop.abort();
  failures = user ? { user, stop: new AbortController() } : null;
  if (failures) watchFailures({ api, signal: failures.stop.signal });
}

async function refreshJobsBadge() {
  clearTimeout(badgeTimer);
  if (!state.me || locked(state.me)) return;
  try {
    const counts = await api.activeJobs();
    showJobsBadge(counts);
    showBadge('workflows', workflowsBadge(counts.workflows));
  } catch { /* pastille facultative : erreurs ignorées (la page Jobs les affiche) */ }
  if (!document.hidden) badgeTimer = setTimeout(refreshJobsBadge, 30000);
}

function themeSwitch() {
  const pref = storedTheme();
  const group = h('div', { class: 'theme-switch', role: 'group', 'aria-label': 'Thème d’affichage' });
  for (const [value, label] of THEMES) {
    const b = h('button', { type: 'button', 'aria-pressed': String(value === pref), title: `Thème ${label.toLowerCase()}`,
      onclick: () => {
        setTheme(value);
        group.querySelectorAll('button').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
      } }, value === 'light' ? icon('sun', { size: 14 }) : value === 'dark' ? icon('moon', { size: 14 }) : null, label);
    group.append(b);
  }
  return group;
}

function renderHeader(activeNav) {
  followFailures();
  clear(header);
  clear(sidebar);
  document.body.classList.toggle('logged-out', !state.me);
  if (!state.me) { header.hidden = true; sidebar.hidden = true; return; }
  header.hidden = false;
  sidebar.hidden = false;
  const limited = locked(state.me);   // seulement la déconnexion
  const items = limited ? [] : navFor(state.me, state.folders || []);
  const link = (item) => h('li', {}, h('a', { href: item.href, 'data-nav': item.id, 'aria-current': item.id === activeNav ? 'page' : null,
    'aria-describedby': ['jobs', 'workflows'].includes(item.id) ? `${item.id}-badge-desc` : null }, icon(NAV_ICONS[item.id]), item.label));
  const navList = h('ul', { id: 'nav-list', class: 'nav-list' }, items.map(link));
  const admin = limited ? [] : accountLinks(state.me).filter((l) => l.id !== 'account');
  const toggle = h('button', { type: 'button', class: 'btn btn-quiet nav-toggle', 'aria-expanded': 'false', 'aria-controls': 'nav-list',
    onclick: () => {
      const open = toggle.getAttribute('aria-expanded') === 'true';
      toggle.setAttribute('aria-expanded', String(!open));
      navList.classList.toggle('open', !open);
      sidebar.classList.toggle('open', !open);
    } }, icon('menu'), 'Menu');
  append(sidebar, [
    h('a', { class: 'brand', href: '#/' }, logo({ size: 26 }), h('span', { class: 'brand-name' }, 'Theia')),
    h('div', { class: 'nav-group' }, h('p', { class: 'nav-group-title', 'aria-hidden': 'true' }, 'Production'), navList),
    admin.length ? h('div', { class: 'nav-group' }, h('p', { class: 'nav-group-title', id: 'admin-nav-title' }, 'Administration'),
      h('ul', { id: 'admin-nav', class: 'nav-list', 'aria-labelledby': 'admin-nav-title' }, admin.map(link))) : null,
    h('span', { id: 'jobs-badge-desc', class: 'visually-hidden' }), h('span', { id: 'workflows-badge-desc', class: 'visually-hidden' }),
    h('div', { class: 'sidebar-foot' }, themeSwitch(),
      h('p', { class: 'shortcut-hint' }, h('kbd', {}, '/'), ' recherche · ', h('kbd', {}, '?'), ' raccourcis'))]);

  const logout = h('button', { type: 'button', class: 'btn btn-quiet', onclick: async () => {
    logout.disabled = true;
    try { await api.logout(); } catch { /* jeton déjà effacé localement */ }
    clearTimeout(badgeTimer);
    resetState();
    navigate('/login', { bye: '1' });
  }, title: 'Se déconnecter' }, icon('logout'), h('span', { class: 'account-label' }, 'Se déconnecter'));
  // Recherche disponible sur toutes les pages (touche « / ») : ouvre les résultats dans « Médias ».
  const query = h('input', { type: 'search', name: 'q', id: 'global-search', placeholder: 'Rechercher un média (titre, nom de fichier, ID)…',
    'aria-label': 'Rechercher un média (raccourci : /)', autocomplete: 'off' });
  const search = h('form', { role: 'search', class: 'global-search', 'aria-label': 'Recherche' }, icon('search'), query,
    h('kbd', { 'aria-hidden': 'true' }, '/'), h('button', { type: 'submit', class: 'btn' }, 'Rechercher'));
  search.addEventListener('submit', (e) => {
    e.preventDefault();
    const q = query.value.trim();
    const before = location.hash;
    navigate('/library', q ? { q } : {});
    if (location.hash === before) window.dispatchEvent(new HashChangeEvent('hashchange'));     // même recherche relancée
  });
  const accountNav = limited ? null : h('ul', { class: 'account-links', 'aria-label': 'Compte' },
    h('li', {}, h('a', { href: '#/account', 'aria-current': activeNav === 'account' ? 'page' : null, title: 'Mon compte' }, icon('user'), h('span', { class: 'account-label' }, 'Mon compte'))));
  append(header, [
    limited ? null : toggle,
    // Nom et logo dans la barre du haut sur petit écran (la barre latérale, qui les porte, y est repliée).
    h('a', { class: 'brand topbar-brand', href: '#/' }, logo({ size: 22 }), h('span', { class: 'brand-name' }, 'Theia')),
    limited ? null : search,
    h('div', { class: 'topbar-actions' },
      !limited && canUpload(state.folders || []) ? h('a', { class: 'btn btn-primary header-upload', href: '#/upload',
        'aria-current': activeNav === 'upload' ? 'page' : null }, icon('upload'), 'Déposer') : null,
      h('div', { class: 'user-box' },
        h('span', { class: 'user-email', title: state.me.email || state.me.username }, state.me.username),
        state.me.is_admin ? h('span', { class: 'badge badge-admin' }, 'Administrateur') : null,
        accountNav, logout))]);
  if (!limited) refreshJobsBadge();
}

/** Aide des raccourcis clavier (touche « ? »). */
function shortcutsHelp() {
  if (document.querySelector('dialog[open]')) return;
  const rows = [['/', 'Aller à la recherche'], ['?', 'Afficher cette aide'],
    ['↑ ↓', 'Médias : changer de média sélectionné (aperçu)'], ['Entrée', 'Médias : ouvrir la fiche du média sélectionné'],
    ['E', 'Médias : replier / déplier les dossiers'], ['Échap', 'Fermer l’aperçu, un menu ou une fenêtre'],
    ['Espace / K', 'Lecteur : lecture / pause'], ['J / L', 'Lecteur : reculer / avancer de 5 s'],
    ['← →', 'Lecteur : image précédente / suivante'], ['Maj + ← →', 'Lecteur : reculer / avancer d’1 s'],
    ['Début / Fin', 'Lecteur : début / fin du média'], ['M', 'Lecteur : couper / rétablir le son'], ['↑ / ↓', 'Lecteur (survolé) : volume ±5 %'],
    ['I / O', 'Fiche média : point d’entrée / de sortie (en lecture ou à l’arrêt)'], ['Maj + I / O', 'Fiche média : aller au point d’entrée / de sortie'],
    ['Menu, Maj+F10', 'Jobs : actions de la ligne (comme le clic droit)'],
    ['E / D', 'Workflows : replier / déplier le panneau de gauche (workflows, briques) / de droite (détails)']];
  let dialog;
  dialog = openDialog({ title: 'Raccourcis clavier',
    body: h('table', { class: 'shortcuts-table' }, h('tbody', {}, rows.map(([k, v]) => h('tr', {}, h('td', {}, h('kbd', {}, k)), h('td', {}, v))))),
    actions: [h('button', { type: 'button', class: 'btn', autofocus: true, onclick: () => dialog.close() }, 'Fermer')] });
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
  if (!route.public && state.me.two_factor_required && !state.me.must_change_password && path !== '/two-factor') { navigate('/two-factor'); return; }
  renderHeader(route.public ? null : route.nav);
  const caps = [route.cap || []].flat();
  if (caps.length && !caps.some((c) => hasCap(state.me, c))) {
    clear(main).append(deniedState(`Cette page demande le droit « ${capLabel(caps[0])} ». Demandez-le à un administrateur.`));
    focusTitle();
    return;
  }
  clear(main).append(loadingState());
  const ctx = { api, state, params, args, signal, main, navigate, refresh: render, refreshHeader: () => renderHeader(route.nav) };
  try {
    const view = await loadView(route);
    if (signal.aborted) return;
    main.classList.add('page-enter');                 // fondu à l'arrivée seulement, jamais lors d'une actualisation
    setTimeout(() => main.classList.remove('page-enter'), 700);
    current.cleanup = (await view.render(ctx)) || null;
  } catch (err) {
    if (signal.aborted || (err && err.name === 'AbortError')) return;
    if (err && err.kind === 'unauthorized') return;  // redirection déjà faite
    clear(main).append(errorState(err, { onRetry: render }));
  }
  if (!signal.aborted) focusTitle();
}

/** Code d'une page. Téléchargement impossible (réseau coupé, ou Theia mis à jour depuis l'ouverture de l'onglet) : dit quoi faire. */
async function loadView(route) {
  try { return await route.load(); } catch (cause) {
    throw Object.assign(new Error('La page n’a pas pu être téléchargée. Vérifiez la connexion puis rechargez l’onglet.'), { cause });
  }
}

/** Survol ou focus d'un lien : sa page est préparée, le clic paraît immédiat. */
function preload(e) {
  const href = e.target.closest?.('a[href^="#/"]')?.getAttribute('href');
  const route = href && matchRoute(routes, parseHash(href).path)?.route;
  if (route && navigator.onLine) route.load().catch(() => {});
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

// Raccourcis globaux (sauf pendant une saisie) : « / » recherche, « ? » aide des raccourcis.
document.addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey || (e.key !== '/' && e.key !== '?')) return;
  const el = document.activeElement;
  if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
  if (e.key === '?') { if (state.me) { e.preventDefault(); shortcutsHelp(); } return; }
  const field = document.getElementById('global-search');
  if (field) { e.preventDefault(); field.focus(); }
});
enhanceSelects();
document.addEventListener('pointerover', preload, { passive: true });
document.addEventListener('focusin', preload);
document.addEventListener('visibilitychange', () => { if (!document.hidden && state.me) refreshJobsBadge(); });
applyTheme();
startTranslation();   // langue de l'interface : traduit le document puis tout ce qui y est ajouté (i18n.js)
window.addEventListener('hashchange', render);
window.addEventListener('offline', updateOnline);
window.addEventListener('online', () => { updateOnline(); render(); });
if (!navigator.onLine) updateOnline();
render();
