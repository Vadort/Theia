// Paramètres → « Conventions de nommage » : gabarits de titre utilisés par la brique de workflow « Renommer
// (convention) ». Ex. « {asset.fields.programme}_{date}_{asset.code} ». L'API vérifie les variables et l'unicité des
// identifiants ; un workflow désigne une convention par son identifiant (stable même si son nom change).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';

/** Identifiant stable proposé d'après le nom (minuscules sans accent, tirets). Fonction pure (testée). */
export function conventionId(name, taken = []) {
  const base = (name || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 24) || 'convention';
  let id = base;
  for (let i = 2; taken.includes(id); i += 1) id = `${base}-${i}`;
  return id;
}

/** Aperçu d'un gabarit sur un média d'exemple. Fonction pure (testée). */
export function previewPattern(pattern, sample) {
  return (pattern || '').replace(/\{([a-z_]+(?:\.[a-z0-9_]+){0,2})\}/g, (m, name) => {
    if (name.startsWith('asset.fields.')) return sample.fields?.[name.slice(13)] ?? `‹${name.slice(13)}›`;
    return sample[name] ?? m;
  });
}

const SAMPLE = { 'asset.code': 'K5L5WP', 'asset.title': 'Rush plateau', 'asset.filename': 'rush.mxf', 'asset.ext': 'mxf',
  'asset.kind': 'video', 'workflow.name': 'Rushes du JT', date: new Date().toISOString().slice(0, 10), time: '14:30:00',
  fields: { programme: 'JT20', author: 'Léa Martin' } };

export function namingCard({ api, signal }) {
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-naming' }, h('h2', { id: 'h-naming' }, 'Conventions de nommage'), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  let variables = {};
  const draw = () => {
    const rows = items.map((c, i) => {
      const name = h('input', { type: 'text', id: `nc-name-${i}`, maxlength: '100', value: c.name, oninput: () => { c.name = name.value; } });
      const pattern = h('input', { type: 'text', id: `nc-pat-${i}`, class: 'mono naming-pattern', maxlength: '255', value: c.pattern,
        'aria-describedby': `nc-prev-${i}`, oninput: () => { c.pattern = pattern.value; prev.textContent = previewPattern(c.pattern, SAMPLE); } });
      const prev = h('span', { id: `nc-prev-${i}`, class: 'muted mono' }, previewPattern(c.pattern, SAMPLE));
      return h('tr', {},
        h('td', {}, h('label', { for: name.id, class: 'visually-hidden' }, 'Nom'), name, h('div', { class: 'muted mono' }, c.id)),
        h('td', {}, h('label', { for: pattern.id, class: 'visually-hidden' }, 'Gabarit'), pattern, h('div', {}, 'Exemple : ', prev)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer la convention ${c.name}`,
          onclick: () => { items.splice(i, 1); draw(); } }, icon('trash'))));
    });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        const out = await api.saveNamingConventions(items.map(({ id, name, pattern }) => ({ id, name: name.trim(), pattern: pattern.trim() })));
        items = out.items.map((c) => ({ ...c }));
        formMessage(msg, 'ok', 'Conventions de nommage enregistrées.');
        announce('Conventions de nommage enregistrées.');
        draw();
      } catch (err) { formMessage(msg, 'error', `Conventions non enregistrées : ${err.message}`); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, h('h2', { id: 'h-naming' }, 'Conventions de nommage'),
      h('p', { class: 'help' }, 'Gabarits de titre appliqués par la brique de workflow « Renommer (convention) ». Variables : ',
        Object.keys(variables).map((v, i) => [i ? ', ' : '', h('code', {}, v)]), '.'),
      items.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('thead', {}, h('tr', {},
        h('th', { scope: 'col' }, 'Nom'), h('th', { scope: 'col' }, 'Gabarit du titre'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
      h('tbody', {}, rows))) : h('p', { class: 'muted' }, 'Aucune convention.'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: () => {
          items.push({ id: conventionId(`convention ${items.length + 1}`, items.map((c) => c.id)), name: `Convention ${items.length + 1}`,
            pattern: '{asset.fields.programme}_{date}_{asset.code}' });
          draw();
          document.getElementById(`nc-name-${items.length - 1}`)?.focus();
        } }, icon('edit'), 'Ajouter une convention'), save),
      msg);
  };
  api.namingConventions(signal).then((data) => { items = data.items.map((c) => ({ ...c })); variables = data.variables; draw(); })
    .catch((err) => { if (!signal.aborted) replace(card, h('h2', { id: 'h-naming' }, 'Conventions de nommage'), errorState(err, { what: 'les conventions' })); });
  return card;
}
