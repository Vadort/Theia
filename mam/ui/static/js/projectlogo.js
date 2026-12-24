// Projets de montage : logiciel reconnu à l'extension, et son repère à la place d'un aperçu ou d'une vignette.
// Repères dessinés pour Theia (aucune image chargée, aucun fichier des éditeurs).
const NS = 'http://www.w3.org/2000/svg';
export const PROJECT_KINDS = { prproj: 'Premiere Pro', aep: 'After Effects', aepx: 'After Effects', drp: 'DaVinci Resolve' };
export const extensionOf = (name) => (/\.([^.]+)$/.exec(name || '')?.[1] || '').toLowerCase();
/** Logiciel d'un fichier de projet, ou null. */
export const projectKind = (name) => PROJECT_KINDS[extensionOf(name)] || null;

const el = (name, attrs, text) => {
  const node = document.createElementNS(NS, name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  if (text) node.textContent = text;
  return node;
};
const PETAL = 'M24 23.5c-5-3.2-6.6-7.2-5.3-10.2a5.8 5.8 0 0 1 10.6 0c1.3 3-.3 7-5.3 10.2z';

/** Repère du logiciel de `filename` (décoratif), ou null si ce n'est pas un projet. */
export function projectLogo(filename, size = 40) {
  const kind = projectKind(filename);
  if (!kind || typeof document === 'undefined') return null;
  const svg = el('svg', { viewBox: '0 0 48 48', width: size, height: size, 'aria-hidden': 'true', focusable: 'false', class: 'project-logo' });
  if (kind === 'DaVinci Resolve') {
    svg.append(el('rect', { width: 48, height: 48, rx: 10, fill: '#17202b' }),
      ...['#4db6d6', '#e9566a', '#e8c14a'].map((fill, i) => el('path', { d: PETAL, fill, transform: `rotate(${i * 120} 24 25)` })));
  } else {
    svg.append(el('rect', { width: 48, height: 48, rx: 10, fill: '#0a0a4a' }),
      el('text', { x: 24, y: 32, fill: '#a5a5ff', 'text-anchor': 'middle', 'font-size': 23, 'font-weight': 700, 'font-family': 'inherit' },
        kind === 'Premiere Pro' ? 'Pr' : 'Ae'));
  }
  return svg;
}
