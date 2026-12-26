// Copier dans le presse-papiers : bouton à côté d'un ID de média, et `copyText` pour les autres boutons « Copier ».
import { announce, h, replace } from './dom.js';
import { icon } from './icons.js';

/** Copie `text`. En http://, le navigateur n'offre pas navigator.clipboard : copie par une zone de texte. Lève une erreur en cas d'échec. */
export async function copyText(text) {
  if (globalThis.navigator?.clipboard) { await navigator.clipboard.writeText(text); return; }
  const back = document.activeElement;
  const area = h('textarea', { class: 'visually-hidden', readonly: true, 'aria-hidden': 'true', tabindex: '-1' });
  area.value = text;
  (back?.closest?.('dialog') || document.body).append(area);     // fenêtre modale : le reste de la page ne prend pas le focus
  area.select();
  const ok = document.execCommand('copy');
  area.remove();
  back?.focus?.({ preventScroll: true });
  if (!ok) throw new Error('copie refusée par le navigateur');
}

/** Petit bouton « Copier l'ID » ; une ligne cliquable ou un raccourci clavier de la liste ne se déclenche pas avec lui. */
export function copyIdButton(code) {
  if (!code) return null;
  const show = (name, title) => { replace(button, icon(name, { size: 14 })); button.title = title; };
  const button = h('button', { type: 'button', class: 'copy-id', title: 'Copier l’ID', 'aria-label': `Copier l’ID ${code}`,
    ondblclick: (e) => e.stopPropagation(), onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') e.stopPropagation(); },
    onclick: async (e) => {
      e.preventDefault();
      e.stopPropagation();
      try { await copyText(code); show('check', 'ID copié'); announce('ID copié.'); }
      catch { show('close', 'Copie impossible'); announce('Copie impossible.', true); }
      setTimeout(() => show('copy', 'Copier l’ID'), 1500);
    } }, icon('copy', { size: 14 }));
  return button;
}

/** ID suivi de son bouton. */
export const idWithCopy = (code) => (code ? h('span', { class: 'id-copy' }, h('span', { translate: 'no' }, code), copyIdButton(code)) : null);
