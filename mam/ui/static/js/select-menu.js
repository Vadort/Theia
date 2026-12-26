// Listes de choix : le menu ouvert par le navigateur est remplacé par un menu au style de Theia, partout, sans rien changer
// aux vues. Le <select> reste la source de vérité (valeur, formulaire, événements input et change) et GARDE LE FOCUS : les
// actualisations automatiques, qui attendent la fin d'une saisie d'après l'élément actif, ne voient aucune différence.
// Souris : clic ; clavier : Espace, Entrée, Alt + flèches pour ouvrir, flèches, Début, Fin, Entrée, Échap ; taper filtre.
// Écran tactile : menu natif du téléphone, plus commode.
import { announce, h, replace } from './dom.js';
import { icon } from './icons.js';

const norm = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
const HINT_FROM = 9;                 // liste assez longue pour rappeler qu'on peut filtrer en tapant

/** Options dont le libellé contient tous les mots tapés, sans casse ni accents. Fonction pure (testée). */
export function matchOptions(labels, query) {
  const words = norm(query).split(/\s+/).filter(Boolean);
  return labels.map((l, i) => [norm(l), i]).filter(([l]) => words.every((w) => l.includes(w))).map(([, i]) => i);
}

/** Libellé d'un dossier « Rushes › Jour 1 » : le chemin parent à part. Fonction pure (testée). */
export function splitPath(label) {
  const i = label.lastIndexOf(' › ');
  return i < 0 ? ['', label] : [label.slice(0, i + 3), label.slice(i + 3)];
}

let menu = null;                     // { select, node, list, rows, active, query }

export function closeSelectMenu() {
  if (!menu) return;
  menu.node.remove();
  menu.select.classList.remove('is-open');
  menu = null;
}

function place() {
  const r = menu.select.getBoundingClientRect();
  const { style } = menu.node;
  const below = window.innerHeight - r.bottom - 12;
  const above = r.top - 12;
  const up = below < 200 && above > below;
  style.maxHeight = `${Math.min(340, Math.max(120, up ? above : below))}px`;
  style.minWidth = `${r.width}px`;
  style.left = `${Math.max(8, Math.min(r.left, window.innerWidth - menu.node.offsetWidth - 8))}px`;
  style.top = up ? 'auto' : `${r.bottom + 4}px`;
  style.bottom = up ? `${window.innerHeight - r.top + 4}px` : 'auto';
}

function setActive(i, { scroll = true, speak = true } = {}) {
  menu.rows.forEach(({ node }, n) => node.classList.toggle('is-active', n === i));
  menu.active = i;
  const row = menu.rows[i];
  if (!row) return;
  if (scroll) row.node.scrollIntoView({ block: 'nearest' });
  if (speak) announce(row.option.text);
}

function draw() {
  const { select, query } = menu;
  const options = [...select.options].filter((o) => !o.hidden);
  const shown = new Set(matchOptions(options.map((o) => o.text), query).map((i) => options[i]));
  menu.rows = [];
  let group = null;
  const items = [];
  for (const option of options) {
    if (!shown.has(option)) continue;
    const parent = option.parentElement.tagName === 'OPTGROUP' ? option.parentElement : null;
    if (parent && parent !== group) items.push(h('div', { class: 'select-group' }, parent.label));
    group = parent;
    const disabled = option.disabled || Boolean(parent?.disabled);
    const [path, name] = splitPath(option.text);
    const row = { option, disabled };
    row.node = h('div', { class: `select-option${option.selected ? ' is-selected' : ''}${disabled ? ' is-disabled' : ''}`, role: 'option',
      'aria-selected': String(option.selected), 'aria-disabled': disabled ? 'true' : null, title: option.title || null, translate: option.getAttribute('translate') },
    h('span', { class: 'select-label' }, path ? h('span', { class: 'select-path' }, path) : null, name || '\u00a0'), option.selected ? icon('check', { size: 14 }) : null);
    menu.rows.push(row);
    items.push(row.node);
  }
  replace(menu.list, items.length ? items : h('div', { class: 'select-none' }, 'Aucun résultat'));
  const typed = Boolean(query);
  menu.head.hidden = !typed && options.length < HINT_FROM;
  replace(menu.head, icon('search', { size: 13 }), typed ? h('span', { class: 'select-query', translate: 'no' }, query) : h('span', {}, 'Tapez pour filtrer'));
  const current = menu.rows.findIndex((r) => r.option.selected && !r.disabled);
  setActive(current >= 0 && !typed ? current : menu.rows.findIndex((r) => !r.disabled), { speak: typed });
  place();
}

function open(select) {
  closeSelectMenu();
  const head = h('div', { class: 'select-head' });
  const list = h('div', { role: 'listbox', 'aria-label': select.getAttribute('aria-label') || select.labels?.[0]?.textContent || null });
  const node = h('div', { class: 'select-menu' }, head, list);
  menu = { select, node, head, list, rows: [], active: -1, query: '' };
  select.classList.add('is-open');
  // Dans une boîte de dialogue modale, seul son contenu est utilisable ; « popover » : au-dessus de tout, jamais rogné.
  (select.closest('dialog') || document.body).append(node);
  if (node.showPopover) { node.setAttribute('popover', 'manual'); node.showPopover(); }
  draw();
  node.addEventListener('mousedown', (e) => e.preventDefault());       // le <select> garde le focus
  node.addEventListener('mousemove', (e) => {
    const i = menu ? menu.rows.findIndex((r) => r.node === e.target.closest('.select-option')) : -1;
    if (i >= 0 && i !== menu.active && !menu.rows[i].disabled) setActive(i, { scroll: false, speak: false });
  });
  node.addEventListener('click', (e) => {
    const i = menu ? menu.rows.findIndex((r) => r.node === e.target.closest('.select-option')) : -1;
    if (i >= 0) choose(i);
  });
}

function choose(i) {
  const row = menu?.rows[i];
  if (!row || row.disabled) return;
  const { select } = menu;
  closeSelectMenu();
  if (row.option.selected) return;
  row.option.selected = true;
  select.dispatchEvent(new Event('input', { bubbles: true }));
  select.dispatchEvent(new Event('change', { bubbles: true }));
}

function move(step) {
  const n = menu.rows.length;
  for (let k = 1, i = menu.active; k <= n; k += 1) {
    i = (i + step + n) % n;
    if (!menu.rows[i].disabled) { setActive(i); return; }
  }
}

function onKey(e) {
  const select = e.target;
  if (!usable(select)) return;
  if (!menu) {
    if (e.ctrlKey || e.metaKey) return;
    // Critère de recherche déjà choisi : Entrée lance la recherche (Espace ou Alt + ↓ rouvre la liste).
    if (e.key === 'Enter' && 'enterSubmits' in select.dataset && select.value && select.form) { e.preventDefault(); select.form.requestSubmit(); return; }
    if (e.key === ' ' || e.key === 'Enter' || e.key === 'F4' || (e.altKey && (e.key === 'ArrowDown' || e.key === 'ArrowUp'))) { e.preventDefault(); open(select); }
    return;
  }
  const first = () => menu.rows.findIndex((r) => !r.disabled);
  const last = () => menu.rows.length - 1 - [...menu.rows].reverse().findIndex((r) => !r.disabled);
  if (e.key === 'Tab') { closeSelectMenu(); return; }
  if (e.ctrlKey || e.metaKey) return;
  e.preventDefault();
  e.stopPropagation();                  // Échap ne ferme que la liste, pas la boîte de dialogue ; aucun raccourci de page
  if (e.key === 'Escape') closeSelectMenu();
  else if (e.key === 'Enter' || (e.key === ' ' && !menu.query)) choose(menu.active);
  else if (e.key === 'ArrowDown') move(1);
  else if (e.key === 'ArrowUp') move(-1);
  else if (e.key === 'Home') setActive(first());
  else if (e.key === 'End') setActive(last());
  else if (e.key === 'Backspace') { menu.query = menu.query.slice(0, -1); draw(); }
  else if (e.key.length === 1) { menu.query += e.key; draw(); }
}

const usable = (el) => el?.tagName === 'SELECT' && !el.multiple && el.size <= 1 && !el.disabled;

/** Active les menus pour toutes les listes de la page, présentes et à venir. */
export function enhanceSelects(doc = document) {
  let touch = false;
  doc.addEventListener('pointerdown', (e) => { touch = e.pointerType === 'touch'; }, true);
  doc.addEventListener('mousedown', (e) => {
    const select = e.target.closest?.('select');
    if (menu && (select === menu.select || !menu.node.contains(e.target))) {
      const same = select === menu.select;
      closeSelectMenu();
      if (same) { e.preventDefault(); return; }
    }
    if (touch || e.button !== 0 || !usable(select)) return;
    e.preventDefault();                 // empêche le menu du navigateur
    select.focus({ preventScroll: true });
    open(select);
  }, true);
  doc.addEventListener('keydown', onKey, true);
  doc.addEventListener('focusout', (e) => { if (menu && e.target === menu.select) closeSelectMenu(); }, true);
  doc.addEventListener('scroll', (e) => { if (menu && !menu.node.contains(e.target)) closeSelectMenu(); }, { capture: true, passive: true });
  window.addEventListener('resize', closeSelectMenu);
  window.addEventListener('hashchange', closeSelectMenu);
}
