// Paramètres (administrateurs) : langue de l'interface (préférence personnelle, language.js), format pivot de Theia — profil (aucun par défaut) et génération
// automatique pour les nouvelles vidéos (changer de profil ne retraite pas les médias existants) ; contrôle PAD des
// envois « Send to » (pad-qc.js : analyse EBU R 103 sur GPU ou CPU) ; champs de métadonnées descriptives (fields-admin.js) ; conventions de nommage des workflows (naming-admin.js) ; hôtes d'API des workflows (api-endpoints-admin.js) ;
// en bas, liens vers les outils tiers installés (tools.js : Grafana, documentation de l'API).
import { announce, busy, errorState, formMessage, h, loadingState, pageHeader, replace } from '../dom.js';
import { fieldsAdmin } from '../fields-admin.js';
import { namingCard } from '../naming-admin.js';
import { apiEndpointsCard } from '../api-endpoints-admin.js';
import { dbBackupCard } from '../backup-admin.js';
import { fixityCard } from '../fixity-admin.js';
import { loopsCard } from '../loops-admin.js';
import { constantsCard } from '../constants-admin.js';
import { deliveryTargetsCard } from '../delivery-admin.js';
import { notifyChannelsCard } from '../notify-admin.js';
import { padQcCard } from '../pad-qc.js';
import { toolsCard } from '../tools.js';
import { languageCard } from '../language.js';
import { LOCALE } from '../i18n.js';

/** Texte d'estimation d'espace pour un profil. */
export function sizeHint(mbPerMinute) {
  const perHour = (mbPerMinute * 60) / 1000;
  return `≈ ${mbPerMinute.toLocaleString(LOCALE)} Mo par minute de vidéo (${perHour.toLocaleString(LOCALE, { maximumFractionDigits: 1 })} Go par heure)`;
}

export async function render({ api, state, main, signal }) {
  replace(main, pageHeader('Paramètres'), loadingState('Chargement des paramètres…'));
  let data;
  try { data = await api.pivotSettings(signal); } catch (err) {
    if (signal.aborted) return;
    replace(main, pageHeader('Paramètres'), errorState(err, { onRetry: () => render({ api, state, main, signal }), what: 'les paramètres' }));
    return;
  }
  const msg = h('div', { 'aria-live': 'polite' });
  const option = (id, label, description, extra) => {
    const input = h('input', { type: 'radio', name: 'profile', id: `pv-${id}`, value: id, checked: data.profile === id,
      'aria-describedby': `pv-${id}-help` });
    return h('div', { class: 'radio-card' }, input,
      h('label', { for: input.id }, h('strong', {}, label), id === data.default_profile ? h('span', { class: 'badge badge-ok' }, 'Par défaut') : null),
      h('p', { class: 'help', id: `pv-${id}-help` }, description, extra ? h('br') : null, extra));
  };
  const auto = h('input', { type: 'checkbox', id: 'pv-auto', checked: data.auto, 'aria-describedby': 'pv-auto-help' });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
  const form = h('form', { class: 'card', 'aria-labelledby': 'h-pivot' },
    h('h2', { id: 'h-pivot' }, 'Format pivot'),
    h('p', { class: 'help' }, 'Version normalisée produite pour chaque vidéo, à côté de l’original (toujours conservé tel quel) : '
      + '1920×1080, cadence de diffusion conservée (sinon 25 i/s), audio PCM 24 bits 48 kHz. Une vidéo déjà au format pivot n’est pas '
      + 'transcodée : l’original sert de pivot. Le transcodage passe par les conteneurs FFmpeg (nombre limité en parallèle) et n’est lancé que si '
      + 'l’espace disque le permet.'),
    h('p', { class: 'help', id: 'pv-proxy-note' }, 'Ce réglage ne change pas les proxys de visionnage : ils sont toujours en H.264 '
      + 'dans un fichier MP4, lisible dans le navigateur, quel que soit le format pivot.'),
    h('fieldset', {}, h('legend', {}, 'Profil'),
      data.profiles.map((p) => option(p.id, p.label, p.description, sizeHint(p.mb_per_minute))),
      option('none', 'Aucun format pivot', 'Seuls la vignette et le proxy de visionnage sont produits.')),
    h('div', { class: 'field field-check' }, auto, h('label', { for: auto.id }, 'Générer automatiquement le pivot des nouvelles vidéos')),
    h('p', { class: 'help', id: 'pv-auto-help' }, 'Sinon, le pivot se demande média par média depuis sa fiche. Les vidéos existantes ne sont pas '
      + 'retraitées lors d’un changement de profil : régénérez leur pivot depuis leur fiche si nécessaire.'),
    msg, h('div', { class: 'actions' }, submit));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const chosen = form.querySelector('input[name=profile]:checked')?.value;
    busy(submit, true, 'Enregistrement…');
    try {
      data = await api.savePivotSettings(chosen, auto.checked);
      const label = chosen === 'none' ? 'aucun format pivot' : data.profiles.find((p) => p.id === chosen).label;
      const text = `Paramètres enregistrés : ${label}${chosen !== 'none' ? (auto.checked ? ', génération automatique.' : ', à la demande.') : '.'}`;
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) { formMessage(msg, 'error', `Paramètres non enregistrés : ${err.message}`); }
    busy(submit, false);
  });
  replace(main, pageHeader('Paramètres'), languageCard(), form, padQcCard({ api, signal }), fieldsAdmin({ api, signal }),
    namingCard({ api, signal }), constantsCard({ api, signal }), loopsCard({ api, signal }), apiEndpointsCard({ api, signal }), deliveryTargetsCard({ api, signal }),
    state?.me?.is_admin ? dbBackupCard({ api, signal }) : null, state?.me?.is_admin ? fixityCard({ api, signal }) : null, notifyChannelsCard({ api, signal }), toolsCard({ api, signal }));
  return undefined;
}
