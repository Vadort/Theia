// Paramètres → « Journal de diffusion » : lecture des journaux d'antenne du playout (mam/airlog.py).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatDate } from './format.js';

const COLUMNS = [['date', 'Date'], ['start', 'Heure de début'], ['duration', 'Durée'], ['end', 'Heure de fin'], ['house_id', 'Identifiant ou fichier du média'], ['title', 'Titre'], ['channel', 'Chaîne'], ['status', 'État']];

export function airlogCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-airlog' }, 'Journal de diffusion');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-airlog' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  const done = (text) => { formMessage(msg, 'ok', text); announce(text); };
  const field = (label, input, help = null) => h('div', { class: 'field' }, h('label', { for: input.id }, label), input, help ? h('p', { class: 'help' }, help) : null);
  const text = (id, value, extra = {}) => h('input', { type: 'text', id, value: value || '', ...extra });
  const draw = (d) => {
    const enabled = h('input', { type: 'checkbox', id: 'al-on', checked: d.enabled ? true : null });
    const storage = h('select', { id: 'al-storage' }, h('option', { value: '' }, 'Choisir'), d.storages.map((s) => h('option', { value: s.id, selected: s.id === d.storage_id }, s.name)));
    const path = text('al-path', d.path, { placeholder: 'journaux' });
    const channel = text('al-channel', d.channel);
    const zone = text('al-zone', d.timezone);
    const cols = COLUMNS.map(([k, l]) => [k, l, text(`al-c-${k}`, d.columns[k])]);
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        draw(await api.saveAirlog({ enabled: enabled.checked, storage_id: storage.value || null, path: path.value, channel: channel.value, timezone: zone.value,
          columns: Object.fromEntries(cols.map(([k, , i]) => [k, i.value]).filter(([, v]) => v.trim())) }));
        done('Réglages enregistrés.');
      } catch (err) { formMessage(msg, 'error', err.message); busy(save, false); }
    } }, 'Enregistrer');
    const pick = h('input', { type: 'file', id: 'al-file', class: 'visually-hidden', accept: '.csv,.txt,.tsv,.log,.xml,.asrun', onchange: async () => {
      const file = pick.files[0];
      if (!file) return;
      busy(load, true, 'Lecture…');
      try {
        const form = new FormData();
        form.append('file', file);
        const r = await api.importAirlog(form);
        done(`${r.read} passages lus, ${r.added} nouveaux, dont ${r.matched} rattachés à un média.${r.skipped ? ` ${r.skipped} lignes ignorées.` : ''}`);
      } catch (err) { formMessage(msg, 'error', err.message); }
      busy(load, false);
      pick.value = '';
    } });
    const load = h('button', { type: 'button', class: 'btn requires-online', onclick: () => pick.click() }, 'Lire un fichier');
    replace(card, title(),
      h('p', { class: 'help' }, 'Le playout écrit un journal de ce qui est vraiment passé à l’antenne. Theia le lit et note les passages sur chaque fiche. Le média est reconnu par son ID court ou par le nom du fichier envoyé.'),
      d.error ? h('p', { class: 'notice notice-warn' }, d.error) : null,
      d.last_at ? h('p', {}, `Derniers passages ajoutés : ${d.last_added}, le ${formatDate(d.last_at)}.`) : null,
      h('div', { class: 'field field-check' }, enabled, h('label', { for: 'al-on' }, 'Lire automatiquement les journaux d’un dossier')),
      field('Stockage', storage), field('Dossier des journaux', path, 'Fichiers CSV, texte à colonnes ou XML, relus chaque minute. Theia n’y écrit rien.'),
      field('Chaîne', channel, 'Employée quand le journal ne donne pas la chaîne.'), field('Fuseau horaire du playout', zone),
      h('details', { class: 'stat-details', open: Object.keys(d.columns).length ? true : null }, h('summary', {}, 'Noms des colonnes'),
        h('p', { class: 'help' }, 'À remplir seulement si Theia ne reconnaît pas le journal : écrivez le nom exact de chaque colonne.'), cols.map(([, l, i]) => field(l, i))),
      h('div', { class: 'actions' }, save, load, pick), msg);
  };
  api.airlog(signal).then(draw).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'le journal de diffusion' })); });
  return card;
}
