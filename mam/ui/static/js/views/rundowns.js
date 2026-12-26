// Conduites de la rédaction (MOS) : la liste, une conduite et l'état de ses vidéos, les vidéos attendues, les médias à glisser dans un sujet.
// Theia ne modifie jamais une conduite : la rédaction en reste maîtresse.
import { announce, busy, errorState, formMessage, h, loadingState, openDialog, pageHeader, replace, stateBox } from '../dom.js';
import { copyText, idWithCopy } from '../copy.js';
import { formatDate, formatDuration } from '../format.js';
import { icon } from '../icons.js';
import { hasCap } from '../perm.js';
import { buildHash } from '../router.js';

const REFRESH_MS = 10000;
export const STATES = { ready: ['ok', 'Prêt'], processing: ['processing', 'En traitement'], archived: ['warn', 'Archivé'], missing: ['error', 'Fichier absent'],
  waiting: ['warn', 'Vidéo attendue'], unknown: ['error', 'Inconnu de Theia'], other: ['pending', 'Autre serveur'] };

/** « 2026-12-25T20:00:00 » (heure locale de la rédaction) → « 20:00 », ou le texte tel quel. */
export const airClock = (text) => /T(\d\d:\d\d)/.exec(text || '')?.[1] || text || '';

/** Résumé d'une conduite (fonction pure, testée). */
export function readiness(card) {
  if (!card.videos) return { kind: 'pending', text: 'aucune vidéo de Theia' };
  if (!card.waiting) return { kind: 'ok', text: card.videos > 1 ? `${card.videos} vidéos prêtes` : '1 vidéo prête' };
  return { kind: 'warn', text: `${card.waiting} sur ${card.videos} à venir` };
}

const badge = ([kind, label]) => h('span', { class: `badge badge-${kind}` }, label);
const length = (s) => (s === null || s === undefined ? '' : formatDuration(s));

/** Média à glisser dans un sujet de la rédaction (référence MOS en texte), ou à copier. */
function mediaRow(m) {
  const copy = h('button', { type: 'button', class: 'btn btn-quiet', title: 'Copier la référence, à coller dans un sujet', onclick: async () => {
    try { await copyText(m.reference); announce('Référence copiée.'); replace(copy, icon('check'), 'Copié'); }
    catch { announce('Copie impossible : glissez le média.', true); }
  } }, icon('copy'), 'Copier');
  return h('li', { class: 'is-draggable', draggable: 'true', ondragstart: (e) => {
    e.dataTransfer.setData('text/plain', m.reference);
    e.dataTransfer.setData('text/xml', m.reference);
    e.dataTransfer.effectAllowed = 'copy';
  } }, h('div', {}, h('a', { href: `#/assets/${m.id}`, translate: 'no' }, m.title), h('div', { class: 'muted' }, idWithCopy(m.code), m.duration ? ` · ${length(m.duration)}` : '')),
  m.state === 'ready' ? null : badge(STATES[m.state]), copy);
}

export async function render({ api, state, main, params = {}, signal }) {
  const editor = hasCap(state.me, 'rundowns.edit');
  const body = h('div', {}, loadingState());
  const media = h('ul', { class: 'plain-list rd-media' });
  let timer = null;
  let q = '';

  const search = async () => {
    try {
      const items = await api.rundownMedia(q, signal);
      if (signal.aborted) return;
      replace(media, items.length ? items.map(mediaRow) : h('li', { class: 'muted' }, 'Aucun média proposé à la rédaction.'));
    } catch (err) { if (!signal.aborted) replace(media, h('li', {}, errorState(err, { what: 'les médias' }))); }
  };
  let typing = null;
  const box = h('input', { type: 'search', id: 'rd-q', placeholder: 'Titre ou ID', oninput: () => { q = box.value; clearTimeout(typing); typing = setTimeout(search, 250); } });
  const picker = h('section', { class: 'card rd-picker', 'aria-labelledby': 'h-rd-media' }, h('h2', { id: 'h-rd-media' }, 'Médias pour la conduite'),
    h('p', { class: 'help' }, 'Glissez un média dans un sujet de la rédaction, ou copiez sa référence.'),
    h('label', { class: 'visually-hidden', for: 'rd-q' }, 'Chercher un média'), box, media);

  const link = (p) => {
    const msg = h('div', { 'aria-live': 'polite' });
    const list = h('ul', { class: 'plain-list rd-media' });
    const input = h('input', { type: 'search', id: 'rd-link-q', placeholder: 'Titre ou ID', oninput: () => { clearTimeout(input.timer); input.timer = setTimeout(find, 250); } });
    const find = async () => {
      try {
        const r = await api.searchAssets({ q: input.value.trim() || undefined, limit: 12, sort: 'newest' }, signal);
        replace(list, r.items.length ? r.items.map((a) => {
          const pick = h('button', { type: 'button', class: 'btn requires-online', onclick: async () => {
            busy(pick, true);
            try { await api.linkWanted(p.id, a.id); dialog.close(); announce('Média associé. La rédaction est prévenue.'); await load(); }
            catch (err) { formMessage(msg, 'error', err.message); busy(pick, false); }
          } }, 'Associer');
          return h('li', {}, h('div', {}, h('span', { translate: 'no' }, a.title), h('div', { class: 'muted' }, idWithCopy(a.code), a.duration_seconds ? ` · ${length(a.duration_seconds)}` : '')), pick);
        }) : h('li', { class: 'muted' }, 'Aucun média trouvé.'));
      } catch (err) { formMessage(msg, 'error', err.message); }
    };
    const dialog = openDialog({ title: `Vidéo attendue : ${p.slug}`, body: h('div', {}, h('div', { class: 'field' }, h('label', { for: 'rd-link-q' }, 'Chercher un média'), input), list, msg) });
    find();
  };

  const wantedList = (wanted) => {
    const rows = wanted.filter((p) => !p.asset_title);
    const linked = wanted.filter((p) => p.asset_title);
    const row = (p) => {
      const drop = h('button', { type: 'button', class: 'btn btn-quiet requires-online', onclick: async () => {
        busy(drop, true);
        try { await api.dropWanted(p.id); await load(); } catch (err) { announce(err.message, true); busy(drop, false); }
      } }, 'Retirer');
      return h('li', {}, h('div', {}, h('strong', { translate: 'no' }, p.slug), p.duration ? h('span', { class: 'muted' }, ` ${length(p.duration)}`) : null,
        p.description ? h('div', { translate: 'no' }, p.description) : null,
        h('div', { class: 'muted' }, `Demandée le ${formatDate(p.created_at)}`, p.created_by ? ` par ${p.created_by}` : '', p.used_in.length ? ` · ${p.used_in.join(', ')}` : ''),
        p.asset_title ? h('div', {}, 'Média : ', p.asset_id ? h('a', { href: `#/assets/${p.asset_id}`, translate: 'no' }, p.asset_title) : p.asset_title) : null),
      editor ? h('div', { class: 'actions' }, h('button', { type: 'button', class: p.asset_title ? 'btn btn-quiet' : 'btn', onclick: () => link(p) }, p.asset_title ? 'Changer' : 'Associer un média'), drop) : null);
    };
    if (!wanted.length) return null;
    return h('section', { 'aria-labelledby': 'h-rd-wanted' }, h('h2', { id: 'h-rd-wanted' }, 'Vidéos attendues'),
      rows.length ? h('ul', { class: 'plain-list rd-wanted' }, rows.map(row)) : h('p', { class: 'muted' }, 'La rédaction n’attend aucune vidéo.'),
      linked.length ? h('details', { class: 'stat-details' }, h('summary', {}, `Déjà associées (${linked.length})`), h('ul', { class: 'plain-list rd-wanted' }, linked.map(row))) : null);
  };

  const listView = (d) => [
    d.items.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'rd-list' }, h('caption', { class: 'visually-hidden' }, 'Conduites'),
      h('thead', {}, h('tr', {}, ['Conduite', 'Début', 'Sujets', 'Vidéos', 'Modifiée'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, d.items.map((r) => {
        const st = readiness(r);
        return h('tr', {}, h('th', { scope: 'row' }, h('a', { href: buildHash('/rundowns', { id: r.id }), translate: 'no' }, r.slug), h('div', { class: 'muted' }, h('span', { translate: 'no' }, r.ncs), r.ready ? ' · validée' : '')),
          h('td', { class: 'num' }, airClock(r.starts_at)), h('td', { class: 'num' }, String(r.stories)), h('td', {}, badge([st.kind, st.text])), h('td', { class: 'nowrap' }, formatDate(r.updated_at)));
      }))))
      : stateBox({ title: 'Aucune conduite reçue', message: d.enabled ? 'Les conduites apparaissent ici dès que la rédaction les envoie.' : 'Le lien avec la rédaction n’est pas activé : Paramètres → Échanges → Conduites (MOS).' }),
    wantedList(d.wanted)];

  const detailView = (r) => {
    const st = readiness(r);
    return [
      h('p', { class: 'rd-head' }, h('a', { href: '#/rundowns' }, 'Toutes les conduites'), h('span', { class: 'num' }, airClock(r.starts_at)), badge([st.kind, st.text]), r.ready ? h('span', { class: 'badge badge-ok' }, 'Validée') : null),
      h('div', { class: 'table-wrap' }, h('table', { class: 'rd-rows' }, h('caption', { class: 'visually-hidden' }, 'Sujets, dans l’ordre de la conduite'),
        h('thead', {}, h('tr', {}, ['N°', 'Sujet', 'Vidéo', 'Durée', 'État'].map((c) => h('th', { scope: 'col' }, c)))),
        r.rows.map((s) => h('tbody', {}, (s.items.length ? s.items : [null]).map((i, k) => h('tr', { class: i && !['ready', 'other'].includes(i.state) ? 'rd-late' : null },
          k ? null : h('td', { class: 'num', rowspan: String(s.items.length || 1) }, s.num),
          k ? null : h('th', { scope: 'rowgroup', rowspan: String(s.items.length || 1), translate: 'no' }, s.text ? h('details', {}, h('summary', {}, s.slug), s.text.split('\n').map((t) => h('p', { class: 'rd-text' }, t))) : s.slug),
          h('td', { translate: 'no' }, i ? (i.asset_id ? h('a', { href: `#/assets/${i.asset_id}` }, i.title) : i.slug || i.object) : ''), h('td', { class: 'num' }, i ? length(i.duration) : ''),
          h('td', {}, i ? badge(STATES[i.state]) : ''))))))),
      h('p', { class: 'help' }, 'La rédaction garde la main sur l’ordre et le contenu : Theia montre seulement l’état des vidéos.')];
  };

  let shown = '';
  async function load() {
    clearTimeout(timer);
    try {
      const d = params.id ? await api.rundown(params.id, signal) : await api.rundowns(signal);
      if (signal.aborted) return;
      const print = JSON.stringify(d);
      if (print !== shown) {                                   // rien de changé : un texte de sujet ouvert le reste
        shown = print;
        const open = new Set([...body.querySelectorAll('details[open] summary')].map((x) => x.textContent));
        replace(body, params.id ? detailView(d) : listView(d));
        if (params.id) heading.textContent = d.slug;
        body.querySelectorAll('details').forEach((x) => { if (open.has(x.querySelector('summary').textContent)) x.open = true; });
      }
    } catch (err) {
      if (signal.aborted) return;
      shown = '';
      replace(body, errorState(err, { onRetry: load, what: 'les conduites' }));
    }
    const again = () => { timer = setTimeout(() => { if (signal.aborted) return; if (document.hidden) again(); else load(); }, REFRESH_MS); };
    again();
  }
  const header = pageHeader('Conduites');
  const heading = header.querySelector('h1') || header;
  replace(main, header, h('div', { class: 'rd-layout' }, body, picker));
  signal.addEventListener('abort', () => { clearTimeout(timer); clearTimeout(typing); });
  await Promise.all([load(), search()]);
}
