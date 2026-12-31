// Paramètres : un menu de rubriques à gauche, une rubrique affichée à la fois (adresse partageable : ?section=…), recherche par nom de réglage.
// Chaque carte vient de son propre module et ne charge ses données qu'à l'ouverture de sa rubrique ; une saisie en cours survit au
// changement de rubrique.
import { announce, busy, errorState, formMessage, h, loadingState, pageHeader, replace } from '../dom.js';
import { icon } from '../icons.js';
import { buildHash } from '../router.js';
import { fieldsAdmin } from '../fields-admin.js';
import { namingCard } from '../naming-admin.js';
import { mosCard } from '../mos-admin.js';
import { airlogCard } from '../airlog-admin.js';
import { apiEndpointsCard } from '../api-endpoints-admin.js';
import { dbBackupCard } from '../backup-admin.js';
import { encodeProfilesCard } from '../encode-profiles-admin.js';
import { ingestAgentsCard } from '../ingest-agents-admin.js';
import { fixityCard } from '../fixity-admin.js';
import { logosCard } from '../logos-admin.js';
import { loopsCard } from '../loops-admin.js';
import { constantsCard } from '../constants-admin.js';
import { deliveryTargetsCard } from '../delivery-admin.js';
import { notifyChannelsCard } from '../notify-admin.js';
import { retentionCard } from '../retention-admin.js';
import { sessionsCard } from '../sessions-admin.js';
import { twoFactorCard } from '../two-factor-admin.js';
import { httpsCard } from '../https-admin.js';
import { oidcCard } from '../oidc-admin.js';
import { tamsCard } from '../tams-admin.js';
import { padQcCard } from '../pad-qc.js';
import { toolsCard } from '../tools.js';
import { languageCard } from '../language.js';
import { LOCALE, t } from '../i18n.js';

/** Rubriques et cartes. `admin` : réservé aux administrateurs ; `words` : mots trouvés par la recherche, en plus du titre. */
export const SECTIONS = [
  { id: 'general', label: 'Général', icon: 'settings', help: 'Langue de l’interface et liens vers les outils installés.', cards: [
    { title: 'Langue de l’interface', words: 'francais anglais french english', build: () => languageCard() },
    { title: 'Outils', words: 'grafana api documentation', build: toolsCard }] },
  { id: 'security', label: 'Connexions', icon: 'lock', help: 'Comment les personnes se connectent à Theia.', cards: [
    { title: 'Sessions', words: 'connexion simultanee multiple securite deconnexion login', admin: true, build: sessionsCard },
    { title: 'Double authentification', words: '2fa mfa totp code telephone securite two-factor', admin: true, build: twoFactorCard },
    { title: 'Compte d’entreprise (OpenID Connect)', words: 'sso oidc keycloak entra azure google authentik connexion unique', admin: true, build: oidcCard },
    { title: 'HTTPS', words: 'http certificat chiffrement ssl tls securite certificate encryption', admin: true, build: httpsCard }] },
  { id: 'media', label: 'Médias', icon: 'film', help: 'Ce qui est produit, contrôlé et renseigné pour chaque média.', cards: [
    { title: 'Format pivot', words: 'mxf prores xdcam transcodage transcoding', build: pivotCard },
    { title: 'Champs de métadonnées', words: 'fiche formulaire form', build: fieldsAdmin },
    { title: 'Contrôle PAD (Send to)', words: 'ebu r103 qc gpu', build: padQcCard },
    { title: 'Intégrité des médias', words: 'empreinte checksum fichiers abimes corruption', admin: true, build: fixityCard }] },
  { id: 'workflows', label: 'Workflows', icon: 'flow', help: 'Réglages communs à tous les workflows.', cards: [
    { title: 'Profils d’encodage', words: 'profil personnalise reglages transcodage transcoder incrustation codec debit preset profile encoding', build: encodeProfilesCard },
    { title: 'Conventions de nommage', words: 'nom fichier file name', build: namingCard },
    { title: 'Variables', words: 'constantes constants', build: constantsCard },
    { title: 'Boucles de workflows', words: 'anti-boucle loop', build: loopsCard }] },
  { id: 'logos', label: 'Logos', icon: 'image', help: 'Images à incruster dans les vidéos, à choisir dans la brique « Incrustation » des workflows.', cards: [
    { title: 'Logos', words: 'image incrustation incruster filigrane png habillage watermark overlay', build: logosCard }] },
  { id: 'exchanges', label: 'Échanges', icon: 'send', help: 'Serveurs et logiciels avec lesquels Theia échange des fichiers ou des données.', cards: [
    { title: 'Postes d’ingest', words: 'agent carte camera rushes poste ordinateur kill couper connexion offload card station', admin: true, build: ingestAgentsCard },
    { title: 'Destinations', words: 'sftp ftp s3 tams livraison archive serveur delivery server', build: deliveryTargetsCard },
    { title: 'Hôtes d’API', words: 'appel http', build: apiEndpointsCard },
    { title: 'Conduites (MOS)', words: 'enps inews octopus redaction nrcs ncs rundown newsroom jt journal', build: mosCard },
    { title: 'Journal de diffusion', words: 'as-run asrun playout antenne passages droits auteurs log', build: airlogCard },
    { title: 'TAMS', words: 'bbc segments direct live', build: tamsCard }] },
  { id: 'notifications', label: 'Notifications', icon: 'alert', help: 'Où et quand Theia prévient les administrateurs.', cards: [
    { title: 'Notifications', words: 'alertes mail smtp matrix canal alerts channel', build: notifyChannelsCard }] },
  { id: 'retention', label: 'Nettoyage et sauvegardes', icon: 'storage', help: 'Suppression automatique des anciens jobs et copies de la base.', cards: [
    { title: 'Suppression des jobs', words: 'purge retention conservation jours proxy vignette historique days delete history', build: retentionCard },
    { title: 'Sauvegardes de la base', words: 'restauration postgres dump restore', admin: true, build: dbBackupCard }] },
];

/** Rubriques visibles pour cette personne. */
export const visibleSections = (isAdmin) => SECTIONS.map((s) => ({ ...s, cards: s.cards.filter((c) => !c.admin || isAdmin) })).filter((s) => s.cards.length);

const plain = (text) => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

/** Réglages dont le titre, la rubrique ou les mots associés contiennent tous les mots cherchés : [{ section, title }]. `tr` : traduction. */
export function findSettings(sections, query, tr = (x) => x) {
  const words = plain(query).split(/\s+/).filter(Boolean);
  if (!words.length) return [];
  return sections.flatMap((s) => s.cards.map((c) => ({ section: s.id, title: c.title, text: plain([c.title, tr(c.title), s.label, tr(s.label), c.words || ''].join(' ')) })))
    .filter((x) => words.every((w) => x.text.includes(w))).map(({ section, title }) => ({ section, title }));
}

/** Texte d'estimation d'espace pour un profil. */
export function sizeHint(mbPerMinute) {
  const perHour = (mbPerMinute * 60) / 1000;
  return `≈ ${mbPerMinute.toLocaleString(LOCALE)} Mo par minute de vidéo (${perHour.toLocaleString(LOCALE, { maximumFractionDigits: 1 })} Go par heure)`;
}

function pivotCard({ api, signal }) {
  const host = h('div', { class: 'settings-slot' }, h('section', { class: 'card' }, h('h2', {}, 'Format pivot'), loadingState()));
  api.pivotSettings(signal).then((data) => replace(host, pivotForm(api, data)))
    .catch((err) => { if (!signal.aborted) replace(host, h('section', { class: 'card' }, h('h2', {}, 'Format pivot'), errorState(err, { what: 'le format pivot' }))); });
  return host;
}

function pivotForm(api, data) {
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
  return form;
}

export async function render({ api, state, main, params, signal }) {
  const sections = visibleSections(!!state?.me?.is_admin);
  const built = {};
  const panel = h('div', { class: 'settings-panel' });
  const links = {};
  let current = null;
  const show = (id, { focus = null, push = true } = {}) => {
    const section = sections.find((s) => s.id === id) || sections[0];
    if (push && section.id !== current) history.pushState(null, '', buildHash('/admin/settings', { section: section.id }));
    current = section.id;
    Object.entries(links).forEach(([k, a]) => { if (k === current) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
    built[current] ||= section.cards.map((c) => ({ title: c.title, node: c.build({ api, signal }) }));
    replace(panel, h('p', { class: 'settings-intro' }, section.help), built[current].map((c) => c.node));
    const target = focus && built[current].find((c) => c.title === focus)?.node;
    if (target) {
      target.setAttribute('tabindex', '-1');
      target.scrollIntoView({ block: 'start' });
      target.focus({ preventScroll: true });
    }
  };
  const nav = (id, content, focus) => h('a', { href: buildHash('/admin/settings', { section: id }), onclick: (e) => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    show(id, { focus });
  } }, content);
  sections.forEach((s) => { links[s.id] = nav(s.id, [icon(s.icon), s.label]); });
  const menu = h('ul', { class: 'nav-list' }, sections.map((s) => h('li', {}, links[s.id])));
  const found = h('ul', { class: 'nav-list', hidden: true });
  const search = h('input', { type: 'search', id: 'settings-search', placeholder: 'Rechercher un réglage', 'aria-label': 'Rechercher un réglage', oninput: () => {
    const hits = findSettings(sections, search.value, t);
    const active = !!search.value.trim();
    menu.hidden = active;
    found.hidden = !active;
    replace(found, hits.length ? hits.map((x) => h('li', {}, nav(x.section, x.title, x.title))) : h('li', { class: 'muted', role: 'status' }, 'Aucun réglage trouvé.'));
  } });
  replace(main, pageHeader('Paramètres'), h('div', { class: 'settings-layout' },
    h('nav', { class: 'settings-nav', 'aria-label': 'Rubriques des paramètres' }, search, menu, found), panel));
  show(params?.section, { push: false });
  return undefined;
}
