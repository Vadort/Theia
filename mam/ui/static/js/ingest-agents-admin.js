// Paramètres → « Postes d'ingest » : ordinateurs où l'agent d'ingest est installé, ce qu'ils font, et coupure de leur connexion (administrateurs).
import { announce, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { agentDownloads } from './agent-download.js';
import { formatBytes, formatDate } from './format.js';

const REFRESH = 5000;
const STATES = { online: ['Connecté', 'ok'], offline: ['Hors ligne', 'pending'], killed: ['Connexion coupée', 'failed'] };

/** Ce que fait un déchargement, en une ligne. Fonction pure, testée. */
export function offloadText(o) {
  switch (o.state) {
    case 'copying': return `Copie de la carte : ${o.percent} %`;
    case 'sending': return `Envoi vers Theia : ${o.clips_sent} / ${o.clips} (${o.percent} %)`;
    case 'copied': return 'Copié sur les disques, rien envoyé';
    case 'sent': return `Envoyé dans Theia : ${o.clips_sent}`;
    case 'failed': return o.error ? `En échec : ${o.error}` : 'En échec';
    default: return 'Annulé';
  }
}

export function ingestAgentsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-ingest-agents' }, 'Postes d’ingest');
  const list = h('div', {}, loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-ingest-agents' }, title(),
    h('p', { class: 'help' }, 'Ordinateurs où l’agent d’ingest est installé et connecté à Theia. Un poste apparaît ici dès sa première connexion.'), msg, list,
    h('h3', {}, 'Installer l’agent sur un poste'), agentDownloads(api, signal));
  const open = new Set();                 // postes dépliés, gardés d'une actualisation à l'autre
  let drawn = null;

  const act = async (run, text) => {
    try { await run(); formMessage(msg, 'ok', text); announce(text); } catch (err) { formMessage(msg, 'error', err.message); }
    await load();
  };
  const kill = async (a) => {
    const ok = await confirmDialog({ title: `Couper la connexion de « ${a.name} » ?`, confirmLabel: 'Kill',
      consequences: ['Son accès à Theia est révoqué tout de suite et l’envoi en cours s’arrête.', 'Les copies déjà faites sur ses disques ne sont pas touchées.',
        'La personne peut se reconnecter avec son mot de passe : pour l’en empêcher, désactivez aussi son compte.'] });
    if (ok) await act(() => api.killIngestAgent(a.id), `Connexion de « ${a.name} » coupée.`);
  };
  const forget = async (a) => {
    const ok = await confirmDialog({ title: `Retirer « ${a.name} » de la liste ?`, confirmLabel: 'Retirer',
      consequences: ['Son accès à Theia est révoqué.', 'Les médias déjà envoyés restent dans Theia.'] });
    if (ok) await act(() => api.forgetIngestAgent(a.id), `« ${a.name} » retiré.`);
  };

  const row = (a) => {
    const [label, cls] = STATES[a.state];
    const last = a.offloads[0];
    const line = (o) => h('li', {}, h('strong', {}, o.name), ` · ${o.kind ? `${o.kind} · ` : ''}${formatBytes(o.size)} · `, offloadText(o));
    const more = a.offloads.length > 1 ? h('details', { open: open.has(a.id), ontoggle: (e) => { if (e.target.open) open.add(a.id); else open.delete(a.id); } },
      h('summary', {}, `Autres déchargements (${a.offloads.length - 1})`), h('ul', {}, a.offloads.slice(1).map(line))) : null;
    const btn = (key, text, danger, action) => h('button', { type: 'button', class: `btn btn-small requires-online${danger ? ' btn-danger' : ''}`, 'data-key': `${key}-${a.id}`,
      'aria-label': `${text} : ${a.name}`, onclick: action }, text);
    return h('tr', {},
      h('td', {}, h('strong', {}, a.name), h('div', { class: 'help' }, `${a.platform} · agent ${a.version}${a.ip ? ` · ${a.ip}` : ''}`)),
      h('td', {}, a.username),
      h('td', {}, h('span', { class: `badge badge-${cls}` }, label), a.state === 'online' ? null : h('div', { class: 'help' }, formatDate(a.killed_at || a.last_seen_at))),
      h('td', {}, last ? h('ul', { class: 'plain-list' }, line(last)) : h('span', { class: 'muted' }, 'Aucun déchargement'), more),
      h('td', { class: 'actions-cell' }, a.state === 'killed' ? null : btn('kill', 'Kill', true, () => kill(a)), a.state === 'online' ? null : btn('forget', 'Retirer', false, () => forget(a))));
  };

  async function load() {
    try {
      const items = await api.ingestAgents(signal);
      const now = JSON.stringify(items.map((a) => (a.state === 'online' ? { ...a, last_seen_at: null } : a)));
      if (now === drawn) return;
      drawn = now;
      const focus = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      replace(list, items.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Postes d’ingest'),
        h('thead', {}, h('tr', {}, ['Poste', 'Compte', 'État', 'Activité', ''].map((c) => h('th', { scope: 'col' }, c)))), h('tbody', {}, items.map(row))))
        : h('p', { class: 'muted' }, 'Aucun poste pour l’instant.'));
      if (focus) list.querySelector(`[data-key="${focus}"]`)?.focus();
    } catch (err) {
      if (signal.aborted) return;
      drawn = null;
      replace(list, errorState(err, { onRetry: load, what: 'les postes d’ingest' }));
    }
  }
  const timer = setInterval(() => { if (card.isConnected && !document.hidden) load(); }, REFRESH);
  signal.addEventListener('abort', () => clearInterval(timer), { once: true });
  load();
  return card;
}
