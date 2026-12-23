// Pop-up sur le côté quand un workflow ou un proxy lancé par l'utilisateur échoue ; elle disparaît seule après 3 s (elle reste
// tant que la souris ou le clavier est dessus). Plusieurs échecs d'un coup : une seule pop-up.
import { announce, h } from './dom.js';
import { icon } from './icons.js';
import { startPolling } from './polling.js';

export const SHOW_MS = 3000;
export const EVERY_MS = 10000;

/** « Titre · ID court » du média. */
const media = (x) => [x.title, x.code].filter(Boolean).join(' · ');

/** Contenu de la pop-up pour les échecs reçus. Fonction pure (testée). */
export function failureToast(items) {
  if (!items.length) return null;
  if (items.length > 1) {
    const only = (kind) => items.every((x) => x.kind === kind);
    return { title: `${items.length} traitements en échec`, text: [...new Set(items.map((x) => media(x) || x.name).filter(Boolean))].slice(0, 3).join(', '),
      href: only('workflow') ? '#/workflows' : '#/jobs' };
  }
  const [x] = items;
  return x.kind === 'workflow'
    ? { title: 'Workflow en échec', text: [x.name, media(x)].filter(Boolean).join(' — '), href: `#/workflows?id=${encodeURIComponent(x.workflow_id)}` }
    : { title: 'Proxy en échec', text: media(x), href: '#/jobs' };
}

function region() {
  let node = document.getElementById('toasts');
  if (!node) { node = h('div', { id: 'toasts', class: 'toasts' }); document.body.append(node); }
  return node;
}

export function showToast({ title, text, href }, { ms = SHOW_MS } = {}) {
  let timer = null;
  const node = h('div', { class: 'toast' }, icon('alert'),
    h('a', { href, onclick: () => node.remove() }, h('strong', {}, title), text ? h('span', {}, text) : null),
    h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': 'Fermer', onclick: () => node.remove() }, '×'));
  const leave = () => { clearTimeout(timer); timer = setTimeout(() => node.remove(), ms); };
  const stay = () => clearTimeout(timer);
  node.addEventListener('mouseenter', stay);
  node.addEventListener('focusin', stay);
  node.addEventListener('mouseleave', leave);
  node.addEventListener('focusout', leave);
  region().append(node);
  announce(text ? `${title} : ${text}` : title, true);
  leave();
  return node;
}

/** Suit les échecs de l'utilisateur connecté. Les échecs antérieurs à l'ouverture de la page ne sont pas montrés. */
export function watchFailures({ api, signal }) {
  let since = null;
  const check = async () => {
    const out = await api.failures(since, signal);
    if (signal.aborted) return;
    const toast = since ? failureToast(out.items) : null;
    since = out.until;
    if (toast) showToast(toast);
  };
  check().catch(() => { /* réessayé par le suivi */ });
  return startPolling(check, { every: EVERY_MS, signal });
}
