// Langue de l'interface : français (langue source, défaut) ou anglais. Choix personnel mémorisé dans le navigateur,
// comme le thème (Paramètres et Mon compte) ; changer de langue recharge la page.
//
// Les vues restent écrites en français : les textes affichés sont traduits au rendu, d'après le catalogue
// locales/en.js — correspondance exacte (texte sans espaces de bord) puis gabarits (« Supprimer « {0} » ? ») dont
// les valeurs insérées sont elles-mêmes traduites si elles figurent au catalogue. Un observateur traduit tout
// nœud texte et les attributs visibles (title, placeholder, aria-label, alt, aria-valuetext) dès leur insertion,
// quelle que soit la façon dont la vue les a créés. Un texte absent du catalogue reste en français ;
// tests/ui/i18n.test.mjs vérifie que tous les textes des vues y figurent.
const KEY = 'mam.lang';
export const LANGUAGES = [['fr', 'Français'], ['en', 'English']];

export function storedLang() {
  try { return localStorage.getItem(KEY) === 'en' ? 'en' : 'fr'; } catch { return 'fr'; }
}

export const LANG = storedLang();
// Catalogue anglais (un tiers du poids de l'interface) : téléchargé seulement en anglais, et hors navigateur (tests).
const { EN, EN_PATTERNS } = LANG === 'en' || !globalThis.document?.documentElement
  ? await import('./locales/en.js') : { EN: {}, EN_PATTERNS: {} };
/** Locale des dates et nombres (Intl). */
export const LOCALE = LANG === 'en' ? 'en-GB' : 'fr-FR';

export function setLang(lang) {
  try { localStorage.setItem(KEY, lang === 'en' ? 'en' : 'fr'); } catch { /* stockage indisponible */ }
  location.reload();
}

// --- Catalogue -------------------------------------------------------------------------------------------------

const exact = new Map(Object.entries(EN));
const escape = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Gabarits indexés par leur mot littéral le plus long : seuls les candidats plausibles sont essayés. */
function compile(patterns) {
  const index = new Map();
  for (const [fr, en] of Object.entries(patterns)) {
    const pieces = fr.split(/\{(\d+)\}/);
    const order = [];
    let source = '^';
    pieces.forEach((piece, i) => {
      if (i % 2) { order.push(Number(piece)); source += '([\\s\\S]*?)'; } else source += escape(piece);
    });
    // Ancre : préfixe (3 lettres) du plus long mot littéral ; préfixe, car une valeur insérée peut prolonger le mot
    // (« média{1} » → « médias »).
    const words = fr.replace(/\{\d+\}/g, ' ').match(/[\p{L}’']{3,}/gu) || [];
    const anchor = words.sort((a, b) => b.length - a.length)[0];
    if (!anchor) continue;
    const entry = { re: new RegExp(`${source}$`, 'u'), order, en, joined: fr.includes(' · '), weight: fr.replace(/\{\d+\}/g, '').length };
    const key = prefix(anchor);
    if (!index.has(key)) index.set(key, []);
    index.get(key).push(entry);
  }
  // Les plus précis d'abord : « {0} média{1} sélectionné{2}. » avant « {0} média{1} », dont la dernière valeur
  // absorberait la fin du texte.
  for (const list of index.values()) list.sort((x, y) => y.weight - x.weight);
  return index;
}
const prefix = (word) => word.slice(0, 3).toLowerCase();
const patterns = compile(EN_PATTERNS);

function fromPattern(text, depth, crossing = false) {
  const words = new Set((text.match(/[\p{L}’']{3,}/gu) || []).map(prefix));
  const candidates = [...words].flatMap((w) => patterns.get(w) || []).sort((x, y) => y.weight - x.weight);
  {
    for (const p of candidates) {
      const m = p.re.exec(text);
      if (!m) continue;
      // « Rushes · Tous les médias » n'est pas « {0} médias » : libellé composé, traduit segment par segment (bySegment).
      if (!crossing && !p.joined && m.slice(1).some((v) => v.includes(' · '))) continue;
      const values = [];
      p.order.forEach((n, i) => { values[n] = m[i + 1]; });
      // Valeur insérée : traduite si elle est elle-même au catalogue (message de l'API dans un message de l'interface).
      return p.en.replace(/\{(\d+)\}/g, (_, n) => translateCore(values[Number(n)] ?? '', depth + 1));
    }
  }
  return null;
}

/** Traduction d'un texte (anglais) ; texte inchangé si la langue est le français ou s'il est inconnu. */
export function translate(text, lang = LANG) {
  if (lang !== 'en' || !text) return text;
  return translateCore(text, 0);
}

function translateCore(text, depth) {
  const core = text.trim();
  if (!core || !/\p{L}/u.test(core)) return text;
  let out = lookup(core, depth);
  if (out == null && depth < 3) out = fromServerForm(core, depth);
  if (out == null && depth < 3) out = aroundVariables(core, depth);
  if (out == null && depth < 3) out = bySegment(core, depth);
  if (out == null && depth < 3 && core.includes(' · ')) out = fromPattern(core, depth, true);
  if (out == null) return text;
  return text.replace(core, () => out);
}
export const t = translate;

function lookup(core, depth) {
  const out = exact.get(core);
  if (out !== undefined) return out;
  return depth < 3 ? fromPattern(core, depth) : null;
}

/** Message du serveur tel que l'affiche api.js (messageFromBody : initiale capitalisée, point final ajouté) :
 *  le catalogue le connaît sous sa forme d'origine (« stockage introuvable »), une seule entrée suffit. */
function fromServerForm(core, depth) {
  const dot = core.endsWith('.') && !core.endsWith('..');
  const bare = dot ? core.slice(0, -1) : core;
  const lower = bare.charAt(0).toLowerCase() + bare.slice(1);
  const capital = lower !== bare;
  for (const candidate of new Set([lower, bare])) {
    if (candidate === core) continue;
    let out = lookup(candidate, depth);
    if (out == null) continue;
    if (capital) out = out.charAt(0).toUpperCase() + out.slice(1);
    if (dot && !/[.!?…]$/.test(out)) out += '.';
    return out;
  }
  return null;
}

/** Aide d'une brique : « phrase. Variables : {asset.code}… phrase. » — la liste des variables est au catalogue à part. */
const VARIABLE_LISTS = Object.keys(EN).filter((k) => k.startsWith('Variables : {asset')).sort((x, y) => y.length - x.length);
function aroundVariables(core, depth) {
  const list = VARIABLE_LISTS.find((v) => core.includes(v));
  if (!list || list === core) return null;
  const [before, after] = core.split(list);
  return translateCore(before, depth + 1) + exact.get(list) + translateCore(after, depth + 1);
}

/** Repli pour les textes composés « a · b · c » (libellés concaténés) : chaque segment est traduit seul,
 *  les segments inconnus (titres, noms, identifiants) restent tels quels. */
function bySegment(core, depth) {
  const status = /^(.+), ([^,]+)$/.exec(core);   // « titre, statut » (libellés accessibles des listes)
  if (status && exact.has(status[2])) return `${status[1]}, ${exact.get(status[2])}`;
  const kind = /^— ([^,]+), (.+)$/.exec(core);   // « — Vidéo, 09/12/2026 » (suite d'un lien : type, date)
  if (kind && exact.has(kind[1])) return `— ${exact.get(kind[1])}, ${kind[2]}`;
  // Erreurs de validation listées par api.js : « champ : message ; champ : message » (noms de champs inchangés).
  if (core.includes(' ; ')) {
    const parts = core.split(' ; ');
    const out = parts.map((part) => translateCore(part, depth + 1));
    return out.some((v, i) => v !== parts[i]) ? out.join('; ') : null;
  }
  const field = /^([\w.]+) : (.+)$/u.exec(core);
  if (field) {
    const msg = translateCore(field[2], depth + 1);
    return msg !== field[2] ? `${field[1]}: ${msg}` : null;
  }
  const label = /^([^:]+) : ([\s\S]+)$/.exec(core);   // « Média prêt : Rushes et sous-dossiers » (brique et son résumé)
  if (label && exact.has(label[1])) return `${exact.get(label[1])}: ${translateCore(label[2], depth + 1)}`;
  if (core.startsWith('· ')) {                   // suite d'un nom : « · Proxy vidéo »
    const out = translateCore(core.slice(2), depth + 1);
    return out !== core.slice(2) ? `· ${out}` : null;
  }
  if (!core.includes(' · ')) return null;
  const parts = core.split(' · ');
  const out = parts.map((part) => translateCore(part, depth + 1));
  return out.some((v, i) => v !== parts[i]) ? out.join(' · ') : null;
}

// --- Traduction du document -------------------------------------------------------------------------------------

const ATTRS = ['title', 'placeholder', 'aria-label', 'alt', 'aria-valuetext'];
const SKIP = new Set(['SCRIPT', 'STYLE', 'TEXTAREA', 'CODE', 'PRE']);
const done = new WeakMap();   // nœud texte → dernier texte écrit par la traduction (évite de retraduire)

function skipped(el) {
  return !el || SKIP.has(el.tagName) || el.isContentEditable || el.closest?.('[translate="no"]');
}

function translateText(node) {
  const value = node.nodeValue;
  if (done.get(node) === value || skipped(node.parentElement)) return;
  const out = translate(value);
  done.set(node, out);
  if (out !== value) node.nodeValue = out;
}

function translateAttrs(el) {
  if (skipped(el)) return;
  for (const name of ATTRS) {
    const value = el.getAttribute(name);
    if (value) {
      const out = translate(value);
      if (out !== value) el.setAttribute(name, out);
    }
  }
}

function translateTree(root) {
  if (root.nodeType === 3) { translateText(root); return; }
  if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
  if (root.nodeType === 1) translateAttrs(root);
  const walker = document.createTreeWalker(root, 5 /* éléments et textes */);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.nodeType === 3) translateText(n); else translateAttrs(n);
  }
}

/** Traduit le document puis tout ce qui y est ajouté ou modifié. Sans effet en français. */
export function startTranslation(doc = document) {
  doc.documentElement.lang = LANG;
  if (LANG !== 'en') return null;
  translateTree(doc.documentElement);
  const observer = new MutationObserver((records) => {
    for (const r of records) {
      if (r.type === 'childList') r.addedNodes.forEach(translateTree);
      else if (r.type === 'characterData') translateText(r.target);
      else if (r.type === 'attributes') translateAttrs(r.target);
    }
  });
  observer.observe(doc.documentElement, { subtree: true, childList: true, characterData: true, attributes: true,
    attributeFilter: ATTRS });
  return observer;
}
