// Installeurs de l'agent d'ingest à télécharger (Mon compte, et Paramètres → Postes d'ingest).
import { errorState, h, loadingState, replace } from './dom.js';
import { formatBytes } from './format.js';

const SYSTEMS = { windows: 'Windows', macos: 'macOS', linux: 'Linux' };
const ARCHS = { 'macos/arm64': 'Apple Silicon', 'macos/x86_64': 'Intel' };

export function agentDownloads(api, signal) {
  const node = h('div', {}, loadingState());
  const load = async () => {
    try {
      const items = await api.agentInstallers(signal);
      replace(node, items.length ? h('div', { class: 'actions' }, items.map((x) => h('a', { class: 'btn', href: `/integrations/ingest-agent/${encodeURIComponent(x.filename)}`, download: x.filename },
        `${SYSTEMS[x.system]} ${ARCHS[`${x.system}/${x.arch}`] || x.arch} · ${x.version} (${formatBytes(x.size_bytes)})`, x.beta ? [' ', h('span', { class: 'badge badge-warn' }, 'Bêta')] : null))) : h('p', { class: 'muted' }, 'Aucun installeur fourni avec cette version de Theia.'),
      h('p', { class: 'help' }, 'Au premier lancement, indiquez l’adresse de Theia puis connectez-vous avec votre compte. Adresse : ', h('code', {}, location.origin)),
      h('p', { class: 'help' }, 'L’installeur n’est pas signé : Windows affiche un avertissement (Informations complémentaires → Exécuter quand même).'),
      items.some((x) => x.system === 'macos') ? h('p', { class: 'help' }, 'macOS (bêta) : décompressez le fichier, ouvrez Terminal, tapez « sh » suivi d’une espace, glissez-y le fichier install.sh, puis validez.') : null);
    } catch (err) { if (!signal?.aborted) replace(node, errorState(err, { onRetry: load, what: 'les installeurs' })); }
  };
  load();
  return node;
}
