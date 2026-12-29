// Paramètres → « Contrôle PAD (Send to) » : moteur de l'analyse EBU R 103 (automatique : GPU OpenCL si réellement
// utilisable, sinon CPU ; ou CPU imposé), images analysées, et état des accélérations publié par le transcoder
// (GPU OpenCL, NVENC des proxys, CPU par conteneur FFmpeg).
// L'API refait tous les contrôles ; rien n'est simulé : un état jamais vérifié est signalé comme tel.
import { announce, busy, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { formatDate } from './format.js';
import { LOCALE } from './i18n.js';
import { icon } from './icons.js';

const num = (n) => Number(n).toLocaleString(LOCALE, { maximumFractionDigits: 2 });
const when = (t) => (t ? ` (vérifié le ${formatDate(new Date(t * 1000).toISOString())})` : '');

/** Une accélération vérifiée par un essai réel : {tone: ok|warn|muted, text}. Fonction pure (testée). */
export function accelStatus(entry, { enabled = true, offText = 'désactivée à l’installation' } = {}) {
  if (!enabled) return { tone: 'muted', text: `Non utilisée : ${offText}.` };
  if (!entry) return { tone: 'muted', text: 'Pas encore vérifiée (le service de transcodage la vérifie à son démarrage).' };
  return entry.available
    ? { tone: 'ok', text: `Disponible : ${entry.reason}${when(entry.checked_at)}.` }
    : { tone: 'warn', text: `Non disponible, CPU utilisé : ${entry.reason}${when(entry.checked_at)}.` };
}

/** Ressources FFmpeg lisibles. Fonction pure (testée). */
export function resourcesText(res) {
  if (!res) return 'Inconnues : le service de transcodage n’a pas encore démarré.';
  const parts = [];
  if (res.container_cpus) parts.push(`${num(res.container_cpus)} CPU par conteneur FFmpeg`);
  else if (res.runner === 'local') parts.push('FFmpeg exécuté dans le service de transcodage (sans conteneur dédié)');
  if (res.qc_threads) parts.push(`contrôle PAD sur ${res.qc_threads} fil${res.qc_threads > 1 ? 's' : ''}`);
  if (res.effective_limit) parts.push(`${res.effective_limit} conteneur${res.effective_limit > 1 ? 's' : ''} simultané${res.effective_limit > 1 ? 's' : ''} au plus`);
  if (res.host_cpus) parts.push(`${res.host_cpus} CPU sur le serveur`);
  return `${parts.join(' · ')}.`;
}

/** Un worker en ligne au moins peut-il analyser sur GPU ? (un seul serveur : son dernier essai). Fonction pure (testée). */
export const openclUsable = (state) => ((state?.nodes?.length || 0) > 1
  ? state.nodes.some((n) => n.online && n.opencl?.available) : Boolean(state?.opencl?.available));

/** Moteur que prendront les prochains envois. Fonction pure (testée). */
export function nextEngineText(engine, state) {
  if (engine === 'cpu') return 'Prochains envois : analyse sur CPU (imposé).';
  if (!state?.opencl_enabled) return 'Prochains envois : analyse sur CPU (GPU désactivé à l’installation).';
  if (openclUsable(state)) return 'Prochains envois : analyse sur GPU OpenCL (NVIDIA), avec retour automatique au CPU en cas d’échec.';
  return 'Prochains envois : analyse sur CPU (aucun GPU OpenCL utilisable à la dernière vérification ; revérifié automatiquement).';
}

/** Carte graphique du serveur de transcodage : modèle et pilote, carte qui ne répond plus, ou aucune. Fonction pure (testée). */
export function gpuStatus(gpu) {
  if (!gpu) return { tone: 'muted', text: 'Inconnu : le service de transcodage n’a pas encore démarré.' };
  if (!gpu.models?.length) return { tone: 'warn', text: 'Aucune carte NVIDIA détectée : tout est traité sur le processeur.' };
  const card = `${gpu.models.join(', ')}${gpu.driver ? ` · pilote ${gpu.driver}` : ''}`;
  if (gpu.responding === false) return { tone: 'warn', text: `${card}. Carte installée, mais elle ne répond plus : éteignez complètement ce serveur, puis rallumez-le. Si cela se répète, vérifiez la carte et l’alimentation.` };
  return { tone: 'ok', text: card };
}

/** Échantillonnage lisible. Fonction pure (testée). */
export function samplingText(fps, shortAll) {
  const base = Number(fps) === 0 ? 'toutes les images' : `images clés, ${num(fps)} par seconde au plus`;
  return shortAll && Number(fps) !== 0 ? `${base} (toutes les images pour les programmes de 2 min ou moins)` : base;
}

const CHECK_MS = 1500;
const CHECK_TRIES = 50;                   // un peu plus que le délai du transcoder (60 s)

/** Nouvel essai du GPU : demande, puis attend le résultat. Renvoie l'état à jour, ou null si l'essai n'a pas abouti. */
export async function checkGpu(api, { signal, wait = (ms) => new Promise((r) => { setTimeout(r, ms); }) } = {}) {
  const { id } = await api.checkGpu();
  for (let i = 0; i < CHECK_TRIES && !signal?.aborted; i += 1) {
    await wait(CHECK_MS);
    const { state } = await api.padQcSettings(signal);
    if (state.refresh?.id === id) return state.refresh.done ? state : null;
  }
  return null;
}

/** Liste « accélérations et ressources » (Paramètres et Activité). `api` : bouton « Revérifier » (droit settings.manage). */
export function accelList(state, { api = null, signal } = {}) {
  const host = h('div', { class: 'accel-box' });
  const msg = h('p', { class: 'help', 'aria-live': 'polite' });
  let checking = false;
  let shown = null;
  const draw = (current) => {
    shown = JSON.stringify(current);
    const button = api ? h('button', { type: 'button', class: 'btn btn-small requires-online' }, icon('retry', { size: 15 }), 'Revérifier') : null;
    button?.addEventListener('click', async () => {
      checking = true;
      busy(button, true, 'Essai du GPU…');
      msg.textContent = '';
      let fresh = null;
      try {
        fresh = await checkGpu(api, { signal });
        msg.textContent = fresh ? 'GPU revérifié.' : 'Essai impossible pour l’instant : le service redémarre ou tous les conteneurs FFmpeg sont occupés. Réessayez dans un instant.';
      } catch (err) { msg.textContent = `Essai non lancé : ${err.message}`; }
      checking = false;
      draw(fresh || current);
      host.querySelector('button')?.focus();
    });
    replace(host, accelRows(current, button), msg);
  };
  draw(state);
  // Actualisation de la page : rien n'est redessiné pendant un essai, ni sans changement.
  host.update = (next) => { if (!checking && JSON.stringify(next) !== shown) draw(next); };
  return host;
}

function accelRows(state, button) {
  const row = (label, s, extra = null) => [h('dt', {}, label), h('dd', {}, h('span', { class: `badge badge-${s.tone === 'ok' ? 'ok' : s.tone === 'warn' ? 'warn' : 'plain'}` },
    s.tone === 'ok' ? 'Oui' : s.tone === 'warn' ? 'Non' : '—'), ' ', s.text, extra ? [' ', extra] : null)];
  const rows = (s, extra = null) => h('dl', { class: 'meta accel-list' },
    row('GPU pour l’analyse EBU R 103 (OpenCL)', accelStatus(s?.opencl, { enabled: state?.opencl_enabled !== false, offText: 'désactivée à l’installation (FFMPEG_OPENCL=off)' })),
    row('GPU pour les proxys (NVENC)', accelStatus(s?.nvenc)),
    h('dt', {}, 'CPU'), h('dd', {}, resourcesText(s?.resources)),
    row('GPU détecté', gpuStatus(s?.gpu), extra));
  // Plusieurs workers : chacun ses cartes et ses essais ; « Revérifier » les interroge tous.
  if ((state?.nodes?.length || 0) < 2) return rows(state, button);
  return h('div', {}, button ? h('div', { class: 'actions' }, button) : null, state.nodes.map((n) => h('section', { class: 'accel-node', 'data-node': n.node },
    h('h3', {}, 'Worker ', h('span', { class: 'mono' }, n.node), n.online ? null : [' ', h('span', { class: 'badge badge-warn' }, 'Hors ligne')]), rows(n))));
}

export function padQcCard({ api, signal }) {
  const host = h('section', { class: 'card', 'aria-labelledby': 'h-padqc' }, h('h2', { id: 'h-padqc' }, 'Contrôle PAD (Send to)'), loadingState('Chargement…'));
  const load = async () => {
    let data;
    try { data = await api.padQcSettings(signal); } catch (err) {
      if (signal.aborted) return;
      replace(host, h('h2', { id: 'h-padqc' }, 'Contrôle PAD (Send to)'), errorState(err, { onRetry: load, what: 'le réglage du contrôle PAD' }));
      return;
    }
    draw(data);
  };
  const draw = (data) => {
    const msg = h('div', { 'aria-live': 'polite' });
    const next = h('p', { class: 'help', id: 'pq-next' });
    const radio = (id, label, help) => {
      const input = h('input', { type: 'radio', name: 'pq-engine', id: `pq-${id}`, value: id, checked: data.engine === id, 'aria-describedby': `pq-${id}-help` });
      input.addEventListener('change', () => { next.textContent = nextEngineText(id, data.state); });
      return h('div', { class: 'radio-card' }, input, h('label', { for: input.id }, h('strong', {}, label)),
        h('p', { class: 'help', id: `pq-${id}-help` }, help));
    };
    next.textContent = nextEngineText(data.engine, data.state);
    const fps = h('input', { type: 'number', id: 'pq-fps', min: '0', max: '25', step: '0.5', value: String(data.fps), required: true, 'aria-describedby': 'pq-fps-help' });
    const shortAll = h('input', { type: 'checkbox', id: 'pq-short', checked: data.short_all, 'aria-describedby': 'pq-short-help' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
    const form = h('form', {},
      h('fieldset', {}, h('legend', {}, 'Analyse EBU R 103 (niveaux vidéo)'),
        radio('auto', 'Automatique : GPU si disponible, sinon CPU',
          'Un GPU NVIDIA n’est utilisé que si une analyse d’essai réelle réussit (même résultat que le CPU, au pixel près). '
          + 'En cas d’échec en cours d’envoi, l’analyse est refaite sur CPU et le rapport le signale.'),
        radio('cpu', 'CPU uniquement', 'L’analyse n’utilise jamais le GPU.')),
      next,
      h('div', { class: 'field' }, h('label', { for: fps.id }, 'Images analysées par seconde'), fps,
        h('p', { class: 'help', id: 'pq-fps-help' }, `0 : toutes les images (le plus sûr, le plus long). Sinon, seules les images clés sont décodées, `
          + `${num(data.default_fps)} par seconde au plus par défaut. La sonie (EBU R 128) est toujours mesurée sur tout le programme.`)),
      h('div', { class: 'field field-check' }, shortAll, h('label', { for: shortAll.id }, 'Analyser toutes les images des programmes de 2 min ou moins')),
      h('p', { class: 'help', id: 'pq-short-help' }, 'Recommandé pour les messages courts (publicités, bandes-annonces) : une image hors tolérance isolée y pèse plus.'),
      msg, h('div', { class: 'actions' }, submit));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const value = Number(fps.value);
      if (!Number.isFinite(value) || value < 0 || value > 25) { formMessage(msg, 'error', 'Images par seconde : un nombre entre 0 et 25.'); fps.focus(); return; }
      const engine = form.querySelector('input[name=pq-engine]:checked')?.value || 'auto';
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = await api.savePadQcSettings({ engine, fps: value, short_all: shortAll.checked });
        const text = `Contrôle PAD enregistré : analyse ${saved.engine === 'cpu' ? 'sur CPU' : 'automatique (GPU si disponible)'}, ${samplingText(saved.fps, saved.short_all)}.`;
        draw(saved);
        const m = host.querySelector('[aria-live]');
        formMessage(m, 'ok', text);
        announce(text);
        return;
      } catch (err) { formMessage(msg, 'error', `Réglage non enregistré : ${err.message}`); }
      busy(submit, false);
    });
    replace(host, h('h2', { id: 'h-padqc' }, 'Contrôle PAD (Send to)'),
      h('p', { class: 'help' }, 'Contrôle de conformité de chaque envoi vers un stockage de playout : niveaux vidéo (EBU R 103), '
        + 'sonie (EBU R 128), structure MXF AS-10. Les réglages s’appliquent aux envois suivants.'),
      form,
      h('h3', {}, 'Accélérations et ressources'),
      accelList(data.state, { api, signal }),
      h('p', { class: 'help' }, 'Le nombre de CPU par conteneur FFmpeg et la détection du GPU se règlent à l’installation '
        + '(scripts/install.sh --ffmpeg-cpus, --with-gpu ou --no-gpu).'));
  };
  load();
  return host;
}
