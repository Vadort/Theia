// Paramètres → « Notifications » : canaux de la brique de workflow « Notification » (courriel SMTP, Matrix). Le secret
// (mot de passe SMTP, jeton d'accès Matrix) est en écriture seule : jamais renvoyé par l'API, seul « secret
// enregistré » est affiché ; champ vide = inchangé, « Retirer le secret » = supprimé.
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';
import { conventionId } from './naming-admin.js';

export const KIND_LABELS = { smtp: 'Courriel (SMTP)', matrix: 'Matrix' };
export const SECURITY_LABELS = { starttls: 'STARTTLS (port 587)', tls: 'TLS direct (port 465)', none: 'Aucune (réseau de confiance)' };

/** Corps envoyé à l'API : champs du type choisi, secret seulement s'il a été saisi (ou retiré). Fonction pure (testée). */
export function channelPayload(c) {
  const t = (v) => (v || '').trim() || null;
  const out = { id: c.id, name: (c.name || '').trim(), kind: c.kind || 'smtp' };
  if (out.kind === 'smtp') Object.assign(out, { host: t(c.host), port: c.port ? Number(c.port) : null, security: c.security || 'starttls',
    username: t(c.username), from_addr: t(c.from_addr), from_name: t(c.from_name) });
  else Object.assign(out, { homeserver: t(c.homeserver), room_id: t(c.room_id) });
  if (c.clearSecret) out.secret = '';
  else if (c.newSecret) out.secret = c.newSecret;
  return out;
}

export function notifyChannelsCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-notify' }, 'Notifications');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-notify' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let items = [];
  const draw = () => {
    const rows = items.map((c, i) => {
      const f = (key, label, attrs = {}) => {
        const inp = h('input', { type: 'text', id: `nc-${key}-${i}`, value: c[key] ?? '', ...attrs, oninput: () => { c[key] = inp.value; } });
        return h('div', { class: 'field' }, h('label', { for: inp.id }, label), inp);
      };
      const sel = (key, label, choices) => {
        const s = h('select', { id: `nc-${key}-${i}`, onchange: () => { c[key] = s.value; draw(); } },
          Object.entries(choices).map(([k, l]) => h('option', { value: k, selected: k === c[key] }, l)));
        return h('div', { class: 'field' }, h('label', { for: s.id }, label), s);
      };
      const secret = h('input', { type: 'password', id: `nc-secret-${i}`, autocomplete: 'new-password', value: c.newSecret || '',
        placeholder: c.secret_set ? 'secret enregistré — laisser vide pour le garder' : (c.kind === 'matrix' ? 'jeton d’accès' : 'mot de passe'),
        oninput: () => { c.newSecret = secret.value; c.clearSecret = false; } });
      const smtp = c.kind !== 'matrix';
      return h('fieldset', { class: 'api-endpoint' }, h('legend', {}, c.name || 'Nouveau canal', h('span', { class: 'muted mono' }, ` (${c.id})`)),
        f('name', 'Nom', { maxlength: '100' }), sel('kind', 'Type', KIND_LABELS),
        smtp ? [f('host', 'Serveur SMTP', { maxlength: '255', class: 'mono', placeholder: 'smtp.exemple.org' }),
          f('port', 'Port', { type: 'number', min: '1', max: '65535', placeholder: c.security === 'tls' ? '465' : '587' }),
          sel('security', 'Chiffrement', SECURITY_LABELS),
          f('from_addr', 'Adresse d’expéditeur', { maxlength: '320', placeholder: 'theia@exemple.org' }),
          f('from_name', 'Nom d’expéditeur', { maxlength: '100', placeholder: 'Theia' }),
          f('username', 'Identifiant (vide : sans authentification)', { maxlength: '200', autocomplete: 'off' })]
          : [f('homeserver', 'Serveur Matrix', { maxlength: '500', class: 'mono', placeholder: 'https://matrix.exemple.org' }),
            f('room_id', 'Salon', { maxlength: '400', class: 'mono', placeholder: '!identifiant:exemple.org' })],
        !smtp || c.username ? h('div', { class: 'field' }, h('label', { for: secret.id }, smtp ? 'Mot de passe' : 'Jeton d’accès'), secret,
          c.secret_set ? h('p', { class: 'help' }, 'Un secret est enregistré (jamais affiché). ',
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { c.clearSecret = true; c.newSecret = ''; c.secret_set = false; draw(); } }, 'Retirer le secret')) : null) : null,
        h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer le canal ${c.name}`,
          onclick: () => { items.splice(i, 1); draw(); } }, icon('trash'), 'Retirer')));
    });
    const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: async () => {
      busy(save, true, 'Enregistrement…');
      try {
        const out = await api.saveNotifyChannels(items.map(channelPayload));
        items = out.items.map((x) => ({ ...x }));
        formMessage(msg, 'ok', 'Canaux de notification enregistrés.');
        announce('Canaux de notification enregistrés.');
        draw();
      } catch (err) { formMessage(msg, 'error', `Canaux non enregistrés : ${err.message}`); busy(save, false); }
    } }, 'Enregistrer');
    replace(card, title(),
      h('p', { class: 'help' }, 'Canaux utilisés par la brique de workflow « Notification » : courriel (SMTP) ou salon Matrix. Les secrets sont chiffrés et ne sont jamais réaffichés.'),
      rows.length ? rows : h('p', { class: 'muted' }, 'Aucun canal : la brique « Notification » ne peut rien envoyer.'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: () => {
          items.push({ id: conventionId(`canal ${items.length + 1}`, items.map((x) => x.id)), name: `Canal ${items.length + 1}`, kind: 'smtp', security: 'starttls' });
          draw();
          document.getElementById(`nc-name-${items.length - 1}`)?.focus();
        } }, icon('edit'), 'Ajouter un canal'), save),
      msg);
  };
  api.notifyChannels(signal).then((data) => { items = data.items.map((x) => ({ ...x })); draw(); })
    .catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les canaux de notification' })); });
  return card;
}
