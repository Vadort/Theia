// Paramètres → Outils : liens vers les outils tiers réellement installés (GET /settings/tools) — Grafana (supervision :
// métriques, logs, traces, alertes), tableau de bord de Traefik (production) et la documentation de l'API. Ouverts
// dans un nouvel onglet, sans référent.
import { errorState, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';

const isIpLiteral = (hostname) => /^\d{1,3}(\.\d{1,3}){3}$/.test(hostname) || hostname.includes(':');

/** Adresse d'un outil : interface consultée par adresse IP et port prévu pour cela (production) → même adresse, ce
 *  port ; sinon adresse publique, sinon port publié sur l'hôte de l'interface, sinon chemin de l'API (même origine).
 *  `path` : page dans l'outil (défaut : sa page d'accueil). Fonction pure, testée. */
export function toolHref(tool, loc, path = tool.path || '/') {
  const onHost = (port) => {
    const host = loc.hostname.includes(':') ? `[${loc.hostname}]` : loc.hostname;   // IPv6 entre crochets
    return `${loc.protocol}//${host}:${port}${path}`;
  };
  if (tool.ip_port && isIpLiteral(loc.hostname)) return onHost(tool.ip_port);
  if (tool.url) return `${tool.url.replace(/\/+$/, '')}${path}`;
  if (tool.port) return onHost(tool.port);
  return path;
}

const external = (href, ...content) => h('a', { href, target: '_blank', rel: 'noopener noreferrer' }, ...content);

export function toolsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-tools' }, 'Outils');
  const host = h('section', { class: 'card', 'aria-labelledby': 'h-tools' }, title(), loadingState('Chargement…'));
  const load = async () => {
    let data;
    try { data = await api.tools(signal); } catch (err) {
      if (signal.aborted) return;
      replace(host, title(), errorState(err, { onRetry: load, what: 'la liste des outils' }));
      return;
    }
    const intro = h('p', { class: 'help' }, 'Consoles installées avec Theia ; elles s’ouvrent dans un nouvel onglet.');
    if (!data.tools.length) {
      replace(host, title(), intro, h('p', { class: 'help' }, 'Aucun outil publié : la supervision (Grafana) n’est pas installée '
        + 'et la documentation de l’API est désactivée (scripts/install.sh).'));
      return;
    }
    replace(host, title(), intro, h('ul', { class: 'tool-list' }, data.tools.map((tool) => h('li', { class: 'tool' },
      h('div', { class: 'tool-main' },
        h('div', { class: 'tool-name' }, external(toolHref(tool, location), tool.label, icon('open', { size: 14 }))),
        h('p', { class: 'help' }, tool.description)),
      tool.links.length ? h('div', { class: 'tool-links' }, tool.links.map((l) =>
        h('a', { class: 'btn btn-small', href: toolHref(tool, location, l.path), target: '_blank', rel: 'noopener noreferrer' },
          l.label, h('span', { class: 'visually-hidden' }, ` (${tool.label})`)))) : null))));
  };
  load();
  return host;
}
