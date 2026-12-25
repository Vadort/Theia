// Paramètres → « Conduites (MOS) » : lien avec la conduite d'une salle de rédaction (mam/mos.py).
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatAgo } from './format.js';

const ENCODINGS = [['utf-16-be', 'UCS-2 (norme MOS)'], ['utf-8', 'UTF-8']];
const blank = () => ({ id: '', name: '', host: '', lower: 10540, upper: 10541, encoding: 'utf-16-be' });

export function mosCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-mos' }, 'Conduites (MOS)');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-mos' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let data = null;
  const field = (id, label, input, help = null) => h('div', { class: 'field' }, h('label', { for: id }, label), input, help ? h('p', { class: 'help' }, help) : null);

  const newsroom = (n, i) => {
    const text = (key, label, extra = {}) => {
      const id = `mos-${i}-${key}`;
      const input = h('input', { type: 'text', id, value: n[key], required: true, ...extra, oninput: () => { n[key] = extra.type === 'number' ? Number(input.value) : input.value; } });
      return field(id, label, input);
    };
    const st = data.states.find((x) => x.id === n.id);
    const encoding = h('select', { id: `mos-${i}-encoding`, onchange: () => { n.encoding = encoding.value; } }, ENCODINGS.map(([v, l]) => h('option', { value: v, selected: v === n.encoding }, l)));
    return h('fieldset', { class: 'mos-ncs' }, h('legend', {}, n.name || 'Nouvelle rédaction'),
      st ? h('p', {}, h('span', { class: `badge badge-${st.connected ? 'ok' : 'error'}` }, st.connected ? 'Reliée' : 'Hors ligne'),
        ` ${st.last_seen_seconds === null ? 'Aucun échange pour le moment.' : `Dernier échange ${formatAgo(st.last_seen_seconds)}.`}`,
        st.pending ? ` ${st.pending} messages en attente d’envoi.` : '') : null,
      st?.error ? h('p', { class: 'notice notice-warn' }, st.error) : null,
      text('name', 'Nom'), text('id', 'Identifiant de la rédaction (ncsID)', { placeholder: 'ncs.redaction' }), text('host', 'Adresse', { placeholder: '10.0.0.20' }),
      h('details', { class: 'stat-details' }, h('summary', {}, 'Ports et encodage'), text('lower', 'Port des médias', { type: 'number', min: '1', max: '65535' }),
        text('upper', 'Port des conduites', { type: 'number', min: '1', max: '65535' }), field(encoding.id, 'Encodage', encoding)),
      h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => { data.ncs.splice(i, 1); draw(); } }, 'Retirer cette rédaction'));
  };

  const draw = () => {
    const enabled = h('input', { type: 'checkbox', id: 'mos-on', checked: data.enabled ? true : null, onchange: () => { data.enabled = enabled.checked; } });
    const name = h('input', { type: 'text', id: 'mos-id', value: data.mos_id, oninput: () => { data.mos_id = name.value; } });
    const picked = new Set(data.folder_ids);
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        data = await api.saveMosSettings({ enabled: data.enabled, mos_id: data.mos_id, folder_ids: data.folder_ids, ncs: data.ncs });
        draw();
        const text = data.enabled ? 'Réglages enregistrés. La liaison se fait dans les 10 secondes ; rechargez la page pour voir le menu Conduites.' : 'Réglages enregistrés.';
        formMessage(msg, 'ok', text);
        announce(text);
      } catch (err) { formMessage(msg, 'error', err.message); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Relie Theia au logiciel de conduite de la rédaction (ENPS, iNEWS, Octopus…) par le protocole ouvert MOS. Le journaliste choisit un média de Theia dans sa conduite ; Theia lui dit s’il est prêt et montre les vidéos qui manquent.'),
      data.enabled && !data.online ? h('p', { class: 'notice notice-warn' }, 'Le service « mos-gateway » ne répond pas.') : null,
      h('div', { class: 'field field-check' }, enabled, h('label', { for: 'mos-on' }, 'Activer le lien avec la rédaction')),
      field('mos-id', 'Identifiant de Theia (mosID)', name, 'Le même que dans le logiciel de la rédaction.'),
      h('fieldset', { class: 'mos-folders' }, h('legend', {}, 'Dossiers proposés à la rédaction'),
        h('p', { class: 'help' }, 'Leurs sous-dossiers sont compris. La rédaction reçoit le titre, la durée et l’état des médias, jamais le fichier.'),
        h('div', { class: 'mos-folder-list' }, data.folders.map((f) => {
          const box = h('input', { type: 'checkbox', checked: picked.has(f.id) ? true : null, onchange: () => {
            if (box.checked) picked.add(f.id); else picked.delete(f.id);
            data.folder_ids = [...picked];
          } });
          return h('label', {}, box, h('span', { translate: 'no' }, f.label));
        }))),
      data.ncs.map(newsroom),
      h('p', { class: 'help' }, 'MOS n’a ni mot de passe ni chiffrement : Theia n’accepte que les adresses inscrites ici. Gardez cette liaison sur un réseau interne.'),
      h('div', { class: 'actions' }, save, h('button', { type: 'button', class: 'btn', onclick: () => { data.ncs.push(blank()); draw(); document.getElementById(`mos-${data.ncs.length - 1}-name`)?.focus(); } }, 'Ajouter une rédaction')), msg);
  };
  api.mosSettings(signal).then((d) => { data = d; draw(); }).catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les réglages MOS' })); });
  return card;
}
