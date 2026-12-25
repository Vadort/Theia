// Paramètres → « Logos » : images à incruster, choisies ensuite dans la brique « Incrustation ». Chaque action est
// enregistrée aussitôt. Remplacer l'image d'un logo le change dans tous les workflows qui l'emploient.
import { logoUrl } from './api.js';
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatBytes } from './format.js';
import { icon } from './icons.js';
import { mediaToken } from './store.js';

/** Nom proposé pour un logo d'après son fichier : « Logo_chaine-2.png » → « Logo chaine 2 ». Fonction pure (testée). */
export function logoName(filename) {
  return String(filename || '').replace(/\.[^.]*$/, '').replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 100) || 'Logo';
}

const ACCEPT = '.png,.jpg,.jpeg,image/png,image/jpeg';

export function logosCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-logos' }, 'Logos');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-logos' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  let token = null;
  const done = (text) => { formMessage(msg, 'ok', text); announce(text); };
  const load = async () => {
    items = (await api.logos(signal)).items;
    if (items.length) token = await mediaToken(api).catch(() => null);
    if (!signal.aborted) draw();
  };
  const filePicker = (onFiles, multiple = false) => {
    const input = h('input', { type: 'file', accept: ACCEPT, hidden: true, multiple: multiple || null, onchange: () => {
      const files = [...input.files];
      input.value = '';
      if (files.length) onFiles(files);
    } });
    return input;
  };
  const formOf = (file, name) => { const f = new FormData(); if (name) f.append('name', name); f.append('file', file); return f; };

  const add = async (files) => {
    const failed = [];
    for (const file of files) {
      try { await api.addLogo(formOf(file, logoName(file.name))).promise; } catch (err) { failed.push(`${file.name} : ${err.message}`); }
    }
    try { await load(); } catch (err) { failed.push(err.message); }
    if (failed.length) formMessage(msg, 'error', `Non ajouté — ${failed.join(' ; ')}`);
    else done(files.length > 1 ? `${files.length} logos ajoutés.` : 'Logo ajouté.');
  };

  const tile = (x) => {
    const act = async (button, label, fn, ok) => {
      busy(button, true, label);
      try { await fn(); await load(); done(ok); } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
    };
    const name = h('input', { type: 'text', id: `logo-name-${x.id}`, value: x.name, maxlength: '100', class: 'requires-online', onchange: async () => {
      const wanted = name.value.trim();
      if (!wanted || wanted === x.name) { name.value = x.name; return; }
      try { Object.assign(x, await api.renameLogo(x.id, wanted)); name.value = x.name; done('Logo renommé.'); }
      catch (err) { name.value = x.name; formMessage(msg, 'error', err.message); }
    } });
    const input = filePicker(([file]) => act(change, 'Envoi…', () => api.replaceLogo(x.id, formOf(file)).promise, 'Image remplacée.'));
    const change = h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-label': `Remplacer l’image du logo ${x.name}`, onclick: () => input.click() }, 'Remplacer');
    const used = x.used_by.length > 0;
    const del = h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', disabled: used || null, 'aria-label': `Supprimer le logo ${x.name}`,
      title: used ? 'Employé par un workflow' : 'Supprimer', onclick: async () => {
        if (await confirmDialog({ title: `Supprimer « ${x.name} » ?`, message: 'L’image sera effacée de Theia.', confirmLabel: 'Supprimer', danger: true }))
          act(del, '…', () => api.deleteLogo(x.id), 'Logo supprimé.');
      } }, icon('trash', { size: 14 }));
    return h('li', { class: 'logo-tile' },
      h('div', { class: 'logo-view' }, token ? h('img', { src: logoUrl(x.id, token, x.version), alt: `Logo ${x.name}`, loading: 'lazy', decoding: 'async' }) : icon('image', { size: 28 })),
      h('label', { class: 'visually-hidden', for: name.id }, 'Nom du logo'), name,
      h('p', { class: 'help' }, `${x.width} × ${x.height} · ${formatBytes(x.size_bytes)}`, x.alpha ? '' : ' · sans transparence'),
      h('p', { class: 'help logo-used' }, used ? `Employé par : ${x.used_by.join(', ')}` : 'Aucun workflow ne l’emploie'),
      h('div', { class: 'logo-actions' }, change, del, input));
  };

  const draw = () => {
    const input = filePicker(add, true);
    const button = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: () => input.click() }, icon('plus'), 'Ajouter un logo');
    const drop = h('div', { class: 'dropzone logo-drop' }, button, h('p', { class: 'help' }, 'ou déposez une image ici — PNG avec transparence de préférence, ou JPEG, 10 Mo au plus'), input);
    drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('drag'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('drag'));
    drop.addEventListener('drop', (e) => { e.preventDefault(); drop.classList.remove('drag'); if (e.dataTransfer.files.length) add([...e.dataTransfer.files]); });
    replace(card, title(),
      h('p', { class: 'help' }, 'Les logos se choisissent dans la brique « Incrustation » d’un workflow, où se règlent leur position, leur taille et leur opacité. Remplacer une image la change dans tous les workflows qui l’emploient.'),
      items.length ? h('ul', { class: 'logo-grid' }, items.map(tile)) : null, drop, msg);
  };

  load().catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les logos' })); });
  return card;
}
