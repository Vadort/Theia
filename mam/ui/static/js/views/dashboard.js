// Tableau de bord : volumes par statut, derniers médias, état des services (données réelles uniquement).
import { errorState, h, loadingState, missingApi, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { formatDate, mediaTypeLabel, statusLabel } from '../format.js';
import { uploadableFolders } from '../perm.js';
import { serviceRows } from './activity.js';

const STATUSES = ['pending', 'processing', 'indexed', 'failed'];

export async function render({ api, state, main, signal }) {
  const canUpload = uploadableFolders(state.folders).length > 0;
  const header = pageHeader('Tableau de bord',
    canUpload ? h('a', { class: 'btn btn-primary', href: '#/upload' }, 'Déposer des médias') : null);
  if (!state.folders.length) {
    replace(main, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore de droits sur aucun dossier. Demandez un rôle à un administrateur ou au responsable d’un dossier.' }));
    return;
  }
  const counts = h('section', { 'aria-labelledby': 'h-counts' }, h('h2', { id: 'h-counts' }, 'Médias par statut'), loadingState());
  const recent = h('section', { 'aria-labelledby': 'h-recent' }, h('h2', { id: 'h-recent' }, 'Derniers médias'), loadingState());
  const services = h('section', { 'aria-labelledby': 'h-services' }, h('h2', { id: 'h-services' }, 'Services'), loadingState());
  replace(main, header, counts, recent, services);

  const load = async () => {
    const [byStatus, latest, ready] = await Promise.allSettled([
      Promise.all(STATUSES.map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ limit: 6, sort: 'newest' }, signal),
      api.ready(),
    ]);
    if (signal.aborted) return;
    renderCounts(byStatus);
    renderRecent(latest);
    const degraded = [byStatus, latest].some((r) => r.status === 'fulfilled' && [].concat(r.value).some((v) => v.degraded));
    replace(services, h('h2', { id: 'h-services' }, 'Services'),
      ready.status === 'fulfilled' ? serviceRows(ready.value, degraded) : errorState(ready.reason, { onRetry: load, what: 'l’état des services' }),
      h('p', {}, h('a', { href: '#/activity' }, 'Voir l’activité et les traitements')));
  };

  function renderCounts(result) {
    const title = h('h2', { id: 'h-counts' }, 'Médias par statut');
    if (result.status === 'rejected') { replace(counts, title, errorState(result.reason, { onRetry: load, what: 'les compteurs' })); return; }
    replace(counts, title, h('div', { class: 'cards' }, STATUSES.map((status, i) =>
      h('a', { class: 'card stat-link', href: `#/library?status=${status}` },
        h('span', {}, statusBadge(status)),
        h('p', { class: 'stat' }, String(result.value[i].total)),
        h('span', { class: 'visually-hidden' }, `médias ${statusLabel(status).toLowerCase()} — voir la liste`)))),
    h('p', { class: 'help' }, 'Comptes limités aux dossiers auxquels vous avez accès.'));
  }

  function renderRecent(result) {
    const title = h('h2', { id: 'h-recent' }, 'Derniers médias');
    if (result.status === 'rejected') { replace(recent, title, errorState(result.reason, { onRetry: load, what: 'les derniers médias' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(recent, title, stateBox({ kind: 'empty', title: 'Aucun média pour l’instant',
        actions: canUpload ? [h('a', { class: 'btn', href: '#/upload' }, 'Déposer un premier média')] : [] }));
      return;
    }
    replace(recent, title, h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', {}, 'Les 6 médias les plus récents'),
      h('thead', {}, h('tr', {}, ['Titre', 'Type', 'Statut', 'Déposé le'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, items.map((a) => h('tr', {},
        h('td', {}, h('a', { href: `#/assets/${a.id}` }, a.title)), h('td', {}, mediaTypeLabel(a.mime_type)),
        h('td', {}, statusBadge(a.status)), h('td', {}, formatDate(a.created_at))))))));
  }

  await load();
  main.append(missingApi('Files de traitement', 'l’API n’expose pas encore le nombre de tâches en file ni les tâches en échec par worker.'));
}
