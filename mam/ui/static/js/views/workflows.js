// Workflows : automatismes construits en posant des briques sur un canevas et en les reliant (comme n8n ou
// Node-RED). Un déclencheur (média prêt dans un dossier, ou lancement manuel), puis des briques d'action reliées par
// des liens ; une brique peut avoir plusieurs suites (branches en parallèle). Les jobs (exécutions) se voient sur le
// canevas : nombre de jobs sur chaque brique (en attente, en action, en pause, en échec) et passages d'une brique à
// l'autre. Le catalogue des briques vient de l'API (GET /workflows/bricks) : une brique ajoutée côté serveur
// apparaît dans la palette sans autre changement.
import { choosingPriority, priorityControl, priorityLabel } from '../priority.js';
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, openDialog, pageHeader, replace,
  stateBox, statusBadge } from '../dom.js';
import { copyText, idWithCopy } from '../copy.js';
import { formatDate, formatElapsed, formatRelative, parseApiDate, progressLabel, shortDuration } from '../format.js';
import { paramChoices, paramVisible, setParam } from '../brick-params.js';
import { translate } from '../i18n.js';
import { logoUrl } from '../api.js';
import { mediaToken } from '../store.js';
import { icon } from '../icons.js';
import { canRunWorkflows, folderPath, hasCap } from '../perm.js';
import { startPolling } from '../polling.js';
import { openScriptEditor } from '../script-editor.js';
import { selection } from '../selection.js';
import { createCanvas, nodeOutputs } from '../workflow-canvas.js';
import { followProduced, ignoredWork } from '../workflow-source.js';

const REFRESH_MS = 2500;
const JOBS_KEY = 'theia.workflows.jobs';
const LAST_KEY = 'theia.workflows.last';     // dernier workflow affiché, repris à la prochaine ouverture de la page
const FOLD_KEY = 'theia.workflows.folded';   // panneaux repliés : « side », « inspector »
const LIVE_STATES = { ready: 'en attente', running: 'en action', on_hold: 'en pause', failed: 'en échec' };
const RUN_FILTERS = [['', 'Tous'], ['running', 'En cours'], ['failed', 'En échec'], ['succeeded', 'Réussis'], ['cancelled', 'Annulés']];
const STATE_HELP = [['waiting', 'En attente : le job attend son tour'], ['running', 'En action : la brique travaille'],
  ['on_hold', 'En pause : attente d’un délai ou d’un événement'], ['failed', 'En échec : relance possible'],
  ['cancelled', 'Abandonné : annulé ou arrêté par une autre branche']];

const ADVANCED = 'Avancé';

/** Groupes de la palette : une section par famille, puis les briques pointues de toutes les familles dans « Avancé ». */
export const brickGroups = (bricks, categories) => [...categories.map((cat) => [cat, bricks.filter((b) => b.category === cat && !b.advanced)]),
  [ADVANCED, bricks.filter((b) => b.advanced)]].filter(([, items]) => items.length);

/** Briques correspondant à la recherche : nom, catégorie ou description, sans casse ni accents, dans la langue affichée
 *  comme en français ; tous les mots doivent y être. */
export function filterBricks(bricks, query = '') {
  const norm = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
  const terms = norm(query).split(/\s+/).filter(Boolean);
  return bricks.filter((b) => {
    const text = [b.label, b.category, b.description, b.advanced ? ADVANCED : ''].map((s) => `${norm(s)} ${norm(translate(s || ''))}`).join(' ');
    return terms.every((w) => text.includes(w));
  });
}

/** Brique ajoutée par Entrée : celle dont le nom commence par la recherche, sinon la première trouvée. */
export function firstBrick(found, query) {
  const norm = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase().trim();
  const starts = (b) => [b.label, translate(b.label || '')].some((s) => norm(s).startsWith(norm(query)));
  return norm(query) ? found.find(starts) || found[0] || null : null;
}

const lastWorkflow = () => { try { return localStorage.getItem(LAST_KEY); } catch { return null; } };
const rememberWorkflow = (id) => { if (id) try { localStorage.setItem(LAST_KEY, id); } catch { /* stockage indisponible */ } };
/** Workflow affiché à l'ouverture : celui de l'adresse, sinon le dernier affiché, sinon le premier de la liste. */
export function openingWorkflow(workflows, wanted, last) {
  return [wanted, last].find((id) => id && workflows.some((w) => w.id === id)) || workflows[0]?.id || null;
}

/** Workflows dont le nom ou la description contient tous les mots cherchés. */
export function filterWorkflows(workflows, query = '') {
  const kept = new Set(filterBricks(workflows.map((w) => ({ label: w.name, description: w.description, id: w.id })), query).map((x) => x.id));
  return workflows.filter((w) => kept.has(w.id));
}

/** Liste où le workflow `id` est placé juste avant (ou après) `target`. */
export function moveWorkflow(list, id, target, after = false) {
  const moved = list.find((w) => w.id === id);
  if (!moved || id === target || !list.some((w) => w.id === target)) return list;
  const rest = list.filter((w) => w.id !== id);
  rest.splice(rest.findIndex((w) => w.id === target) + (after ? 1 : 0), 0, moved);
  return rest;
}

/** Résumé lisible des paramètres d'une brique (sur la brique du canevas). */
export function brickSummary(brick, params, { folderLabel = (id) => id, storages = [], fieldDefs = [], savedSearches = [], naming = [], depositStorages = [], logos = [], copyStorages = [], apiEndpoints = [], notifyChannels = [], watchStorages = [], workflows = [], deliveryTargets = [] } = {}) {
  if (!brick) return '';
  const p = params || {};
  const fieldLabel = (k) => fieldDefs.find((f) => f.key === k)?.label || k;
  const choice = (key, v) => (brick.params?.find((x) => x.key === key)?.choices || {})[v] || v || '';
  const condition = () => (p.field ? `${fieldLabel(p.field)} ${choice('condition', p.condition || 'not_empty')}${p.value ? ` « ${p.value} »` : ''}` : 'champ à choisir');
  const delay = () => (p.timeout_hours ? ` · ${p.timeout_hours} h max` : '');
  switch (brick.key) {
    case 'search.match': {
      const s = savedSearches.find((x) => x.id === p.saved_search_id);
      return s ? `« ${s.name} »${p.tag ? ` · mot-clé ${p.tag}` : ''}` : 'recherche à choisir';
    }
    case 'metadata.read': return condition();
    case 'var.set': return p.name ? `{var.${p.name}} = ${p.value || '(vide)'}` : 'nom à choisir';
    case 'tags.remove': return [p.tags, p.trigger_tags ? 'mots-clés anti-boucle' : '',
      p.uncheck_field ? `décoche ${fieldDefs.find((f) => f.key === p.uncheck_field)?.label || p.uncheck_field}` : ''].filter(Boolean).join(' + ') || 'mots-clés à choisir';
    case 'metadata.wait': return `${condition()}${delay()}`;
    case 'user.approve': return `${p.message || 'Valider ce média ?'}${delay()}`;
    case 'asset.rename': return naming.find((c) => c.id === p.convention)?.pattern || (p.convention ? p.convention : 'convention à choisir');
    case 'folder.move': return p.target_id ? `${p.source === 'fixed' && p.folder_id ? folderLabel(p.folder_id) : 'dossier du média'} → ${folderLabel(p.target_id)}` : 'destination à choisir';
    case 'asset.delete': return p.mode === 'media' ? 'asset et fichiers' : 'asset seulement';
    case 'derivatives.regenerate': return [['proxy', 'proxy'], ['waveform', 'forme d’onde'], ['thumbnail', 'vignette']]
      .filter(([k]) => p[k] ?? k === 'proxy').map(([, l]) => l).join(', ') || 'rien à relancer';
    case 'asset.ready': {
      if (!p.folder_id) return 'dossier à choisir';
      const kind = (brick.params.find((x) => x.key === 'media_kind')?.choices || {})[p.media_kind || 'any'];
      return `${folderLabel(p.folder_id)}${p.include_subfolders === false ? '' : ' et sous-dossiers'} · ${kind || 'Tous les médias'}`;
    }
    case 'schedule.interval': {
      const n = Number(p.every || 1);
      const unit = p.unit || 'hours';
      const every = unit === 'minutes' ? `Toutes les ${n} min` : unit === 'days' ? (n === 1 ? 'Chaque jour' : `Tous les ${n} jours`)
        : (n === 1 ? 'Toutes les heures' : `Toutes les ${n} h`);
      if ((p.target || 'none') !== 'folder') return `${every} · sans média`;
      return p.folder_id ? `${every} · médias de ${folderLabel(p.folder_id)}` : `${every} · dossier à choisir`;
    }
    case 'webhook.receive': return `appel externe${p.secret ? ' signé' : ''} · ${p.per_minute || 60}/min au plus`;
    case 'folder.watch': {
      const src = p.place === 'remote' ? deliveryTargets.find((x) => x.id === p.target_id)?.name : watchStorages.find((x) => x.id === p.storage_id)?.name;
      if (!src || !p.path) return p.place === 'remote' ? 'serveur et dossier à choisir' : 'stockage et dossier à choisir';
      const dest = (p.target || 'object') === 'storage'
        ? (copyStorages.find((x) => x.id === p.dest_storage_id)?.name || 'stockage à choisir') : (p.folder_id ? folderLabel(p.folder_id) : 'dossier à choisir');
      return `${src} › ${p.path}${p.include_subfolders === false ? '' : ' (et sous-dossiers)'}${p.sidecar && p.sidecar !== 'none' ? ' + XML/JSON' : ''} → ${dest}${p.source === 'delete' ? ' · original supprimé' : ''}`;
    }
    case 'asset.move': return p.folder_id ? `vers ${folderLabel(p.folder_id)}` : 'dossier à choisir';
    case 'metadata.set': {
      const label = (k) => fieldDefs.find((f) => f.key === k)?.label || k;
      return Object.keys(p.fields || {}).map(label).join(', ') || 'champs à choisir';
    }
    case 'send.to': {
      if (!p.storage_id) return 'destination à choisir';
      const name = storages.find((s) => s.id === p.storage_id)?.name || 'stockage de playout';
      return `${name}${p.storage_subdir ? ` / ${p.storage_subdir}` : ''}${p.overwrite ? ' (remplace)' : ''}${p.source === 'last' ? ' · dernier fichier produit' : ' · original'}${p.pad === false ? ' · sans PAD' : ' · PAD'}`;
    }
    case 'media.transcode': {
      if (p.profile && p.profile !== 'custom') return choice('profile', p.profile);
      const parts = [choice('container', p.container || 'mp4')];
      if (p.video_codec && p.video_codec !== 'none') parts.push(choice('video_codec', p.video_codec).split(' (')[0]);
      if (p.resolution && p.resolution !== 'keep') parts.push(choice('resolution', p.resolution).split(' (')[0]);
      if (p.loudness && p.loudness !== 'none') parts.push(choice('loudness', p.loudness).split(' (')[0]);
      return parts.join(' · ');
    }
    case 'media.qc': {
      const checks = [];
      if (p.video_codec && p.video_codec !== 'any') checks.push(choice('video_codec', p.video_codec));
      if (p.resolution && p.resolution !== 'any') checks.push(choice('resolution', p.resolution));
      if (p.loudness) checks.push(`R 128 ${p.loudness_target ?? -23} LUFS`);
      if (p.gamut) checks.push('R 103');
      if (p.max_black) checks.push('noirs');
      if (p.max_freeze) checks.push('figés');
      if (p.max_silence) checks.push('silences');
      return checks.join(', ') || 'structure et pistes';
    }
    case 'asset.create': case 'asset.copy': case 'asset.link': {
      const where = p.target === 'storage' ? `${p.storage_id ? (copyStorages.find((s) => s.id === p.storage_id)?.name || 'stockage') : 'stockage à choisir'}${p.subdir ? ` / ${p.subdir}` : ''}`
        : p.target === 'fixed' ? (p.folder_id ? folderLabel(p.folder_id) : 'dossier à choisir') : 'dossier du média';
      const src = brick.key === 'asset.create' ? `${choice('source', p.source || 'last')} → ` : '';
      return `${src}${where}${p.switch ? ' · continue dessus' : ''}`;
    }
    case 'media.deposit': {
      if (p.place === 'beside') return `${choice('source', p.source || 'last')} → à côté de l'original`;
      if (!p.storage_id) return 'stockage à choisir';
      const name = depositStorages.find((s) => s.id === p.storage_id)?.name || 'stockage';
      return `${choice('source', p.source || 'last')} → ${name}${p.subdir ? ` / ${p.subdir}` : ''}`;
    }
    case 'media.compare':
      return `${choice('compared', p.compared || 'last')} / ${choice('reference', p.reference || 'original')}`;
    case 'media.master': return choice('format', p.format || 'avci100');
    case 'media.assemble': return `${p.mode === 'edl' ? `EDL ${p.edl || 'du média'}` : p.assets || 'médias à choisir'} → ${choice('format', p.format || 'prores').split(' (')[0]}`;
    case 'metadata.write':
      return `${choice('format', p.format || 'xml')} → à côté de l'original`;
    case 'delivery.send': {
      if (!p.target_id) return 'destination à choisir';
      const t = deliveryTargets.find((x) => x.id === p.target_id);
      return `${choice('source', p.source || 'last')} → ${t ? t.name : p.target_id}${p.subdir ? ` / ${p.subdir}` : ''}`;
    }
    case 'tams.send':
    case 'tams.import': {
      if (!p.target_id) return 'serveur TAMS à choisir';
      const t = deliveryTargets.find((x) => x.id === p.target_id)?.name || p.target_id;
      return brick.key === 'tams.send' ? `${choice('source', p.source || 'original')} → ${t}` : `${t} → ${p.folder_id ? folderLabel(p.folder_id) : 'dossier à choisir'}`;
    }
    case 'asset.archive': {
      const sub = p.subdir ? ` / ${p.subdir}` : '';
      if ((p.mode || 'remote') === 'storage') return p.storage_id ? `vers ${depositStorages.find((x) => x.id === p.storage_id)?.name || 'stockage'}${sub}` : 'stockage à choisir';
      return p.target_id ? `vers ${deliveryTargets.find((x) => x.id === p.target_id)?.name || p.target_id}${sub} · original retiré de Theia` : 'destination à choisir';
    }
    case 'asset.restore_part': return p.start ? `${p.start} → ${p.end}` : 'extrait du subclip';
    case 'asset.restore': return p.keep_archive === false ? 'archive supprimée après le retour' : 'archive gardée';
    case 'media.audiomap': {
      const lines = String(p.layout || '').split('\n').map((x) => x.trim()).filter((x) => x && !x.startsWith('#'));
      return lines.length ? `pistes : ${lines.join(' · ')}${p.split ? ' (mono par canal)' : ''}${p.video === 'none' ? ' · son seul' : ''}` : 'pistes à définir';
    }
    case 'http.request': {
      if (!p.endpoint) return 'hôte à choisir';
      const e = apiEndpoints.find((x) => x.id === p.endpoint);
      return `${p.method || 'POST'} ${e ? e.name : p.endpoint}${p.path ? ` /${String(p.path).replace(/^\//, '')}` : ''}`;
    }
    case 'script.run': {
      const first = String(p.code || '').split('\n').find((l) => l.trim() && !l.trim().startsWith('#'));
      return `${first ? first.trim().slice(0, 60) : 'script'} · ${p.timeout || 60} s max`;
    }
    case 'media.analyze': return [choice('source', p.source || 'original'), p.loudness !== false ? 'sonie' : ''].filter(Boolean).join(' · ');
    case 'media.rewrap': return `→ ${choice('container', p.container || 'mov')}`;
    case 'media.timecode': return p.mode === 'shift' ? `décale de ${p.negative ? '−' : '+'}${p.shift || '00:00:00:00'}` : p.mode === 'set' || !p.mode ? `TC ${p.timecode || '10:00:00:00'}` : choice('mode', p.mode);
    case 'media.convert': return [p.fps && p.fps !== 'keep' ? `${choice('fps', p.fps)}` : '', p.color && p.color !== 'none' ? choice('color', p.color) : ''].filter(Boolean).join(' · ') || 'rien à convertir';
    case 'media.upscale': case 'media.downscale': return `${choice('size', p.size)} · ${choice('output', p.output)}`;
    case 'media.overlay': return [p.logo ? logos.find((x) => x.id === p.logo_id)?.name || 'logo' : '', p.text ? `« ${String(p.text).slice(0, 40)} »` : '', p.bitc ? 'BITC' : ''].filter(Boolean).join(' + ') || 'rien à incruster';
    case 'media.slate': return `${choice('mode', p.mode || 'alone')} · ${choice('size', p.size || '1080')}`;
    case 'media.detect': return [['max_black', 'noirs'], ['max_freeze', 'figés'], ['max_silence', 'silences']]
      .filter(([k]) => Number(p[k] ?? 2) > 0).map(([k, l]) => `${l} > ${p[k] ?? 2} s`).join(', ') || 'rien à détecter';
    case 'media.pse': return `${choice('sensitivity', p.sensitivity || '1')} · indicatif`;
    case 'media.transcribe': return `${choice('language', p.language || 'auto')} · ${choice('model', p.model || 'base')} · ${(p.format || 'srt').toUpperCase()}${p.field ? ` → ${fieldLabel(p.field)}` : ''}`;
    case 'var.regex': return p.name ? `${choice('mode', p.mode || 'extract')} → {var.${p.name}}` : 'variable à nommer';
    case 'notify.send': {
      const c = notifyChannels.find((x) => x.id === p.channel);
      return c ? `${c.name}${c.kind === 'smtp' && p.to ? ` → ${p.to}` : ''}` : 'canal à choisir';
    }
    case 'event.wait': {
      if (p.mode === 'webhook') return `appel externe${delay()}`;
      const s = watchStorages.find((x) => x.id === p.storage_id);
      return `${s ? s.name : 'stockage à choisir'}${p.path ? ` / ${p.path}` : ''}${delay()}`;
    }
    case 'flow.schedule': return `${p.start || '00:00'} → ${p.end || '24:00'} · ${choice('days', p.days || 'all')}${Number(p.per_hour) ? ` · ${p.per_hour}/h` : ''}`;
    case 'flow.call': case 'flow.foreach': {
      const w = workflows.find((x) => x.id === p.workflow_id);
      const what = w ? `« ${w.name} »` : 'workflow à choisir';
      if (brick.key === 'flow.call') return `${what}${p.wait === false ? ' · sans attendre' : ''}`;
      const src = p.source === 'list' ? 'liste' : p.source === 'folder' ? (p.folder_id ? folderLabel(p.folder_id) : 'dossier') : (savedSearches.find((x) => x.id === p.saved_search_id)?.name || 'recherche');
      return `${src} → ${what} · ${p.parallel || 2} à la fois`;
    }
    case 'wait': return p.seconds ? durationLabel(p.seconds) : '';
    case 'log': return p.message || '';
    case 'end': return (brick.params.find((x) => x.key === 'outcome')?.choices || {})[p.outcome || 'success'] || '';
    default: return '';
  }
}

export function durationLabel(seconds) {
  const s = Number(seconds) || 0;
  if (s % 3600 === 0 && s >= 3600) return `${s / 3600} h`;
  if (s % 60 === 0 && s >= 60) return `${s / 60} min`;
  return `${s} s`;
}

/** Erreurs 422 de l'API → { nodes: { index: { param: msg } }, general: [msg], name: msg }. */
export function errorsByPlace(detail) {
  const out = { nodes: {}, general: [], name: null };
  for (const d of Array.isArray(detail) ? detail : []) {
    const loc = (d.loc || []).slice(1);
    if (loc[0] === 'name') out.name = d.msg;
    else if (loc[0] === 'graph' && loc[1] === 'nodes' && Number.isInteger(loc[2])) {
      (out.nodes[loc[2]] ||= {})[loc[3] ?? 'brick'] = d.msg;
    } else if (loc[0] === 'graph' && loc[1] === 'edges') out.general.push(`Lien ${Number(loc[2]) + 1} : ${d.msg}`);
    else out.general.push(d.msg);
  }
  return out;
}

export const ROUTE_CONDITIONS = { equals: 'est égal à', not_equals: 'est différent de', contains: 'contient', not_empty: 'est renseigné',
  empty: 'est vide', gt: 'est supérieur à', gte: 'est supérieur ou égal à', lt: 'est inférieur à', lte: 'est inférieur ou égal à' };

/** Variables utilisables dans le graphe : sorties des briques nommées, briques « Variable », et {error.*}. */
export function graphVariables(graph, bricks) {
  const out = [];
  for (const n of graph.nodes) {
    if (n.brick === 'var.set' && n.params?.name) out.push({ name: `{var.${n.params.name}}`, label: 'brique Variable' });
    else if (n.alias) {
      const b = bricks[n.brick];
      const produced = b?.produces || [];
      out.push(...(produced.length ? produced.map((p) => ({ name: `{var.${n.alias}.${p.key}}`, label: `${b.label} : ${p.label}` }))
        : [{ name: `{var.${n.alias}.<clé>}`, label: `${b?.label || n.brick} : ses sorties` }]));
    }
  }
  return out;
}

/** Nom court libre pour une brique (variables) : « qc », « qc2 »… */
export function freeAlias(graph, base) {
  const stem = (base || 'brique').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9_]+/g, '_').replace(/^[^a-z]+|_+$/g, '').slice(0, 24) || 'brique';
  const taken = new Set(graph.nodes.map((n) => n.alias).filter(Boolean));
  if (!taken.has(stem)) return stem;
  for (let i = 2; ; i++) if (!taken.has(`${stem}${i}`)) return `${stem}${i}`;
}

/** Texte « où en est le job » d'une exécution. */
const WARN_EXITS = ['fail', 'failed', 'defects', 'check', 'rejected', 'timeout', 'mismatch', 'missing', 'nomatch', 'error', 'on_error'];

/** Sortie empruntée, à côté du statut, pour une brique qui en a plusieurs (API : `exit`) ; en orange si elle signale un problème. */
export function exitBadge(exit) {
  return exit ? h('span', { class: `badge ${WARN_EXITS.includes(exit.key) ? 'badge-warn' : 'badge-plain'} wf-exit`, title: 'Sortie empruntée' },
    h('span', { 'aria-hidden': 'true' }, '→ '), h('span', {}, exit.label)) : null;
}

/** Message d'une étape sans la sortie personnalisée que le moteur ajoute à la fin (« … → libellé ») : elle est déjà affichée. */
export const withoutExit = (message, exit) => (exit && message.endsWith(` → ${exit.label}`) ? message.slice(0, -(exit.label.length + 3)) : message);

/** Rapport du contrôle qualité : une ligne par contrôle (valeur mesurée, attendu). */
// --- Export / import JSON ----------------------------------------------------------------------------------------
export const WORKFLOW_FORMAT = 'theia-workflow';

/** Workflow → document JSON portable (briques, liens, positions, noms, sorties, nouvelles tentatives). Fonction pure (testée). */
export function workflowExport(wf, exportedAt = new Date().toISOString()) {
  const graph = structuredClone(wf.graph);
  // Webhook : ni clé de l'adresse ni secret de signature dans le fichier (une nouvelle adresse est créée à l'import).
  for (const n of graph.nodes || []) {
    if (n.brick === 'webhook.receive' && n.params) { delete n.params.key; delete n.params.secret; }
  }
  return { format: WORKFLOW_FORMAT, version: 1, exported_at: exportedAt, name: wf.name, description: wf.description || '', graph };
}

/** Texte importé → brouillon de workflow (désactivé, revalidé à l'enregistrement). Lève une Error lisible. Fonction pure (testée). */
export function parseWorkflowImport(text) {
  let doc;
  try { doc = JSON.parse(text); } catch { throw new Error('fichier illisible : JSON invalide'); }
  if (!doc || typeof doc !== 'object' || doc.format !== WORKFLOW_FORMAT) throw new Error('ce fichier n’est pas un workflow Theia exporté');
  if (doc.version !== 1) throw new Error(`version ${doc.version} non prise en charge`);
  const g = doc.graph;
  if (!g || !Array.isArray(g.nodes) || !Array.isArray(g.edges) || !g.nodes.length) throw new Error('graphe absent ou vide');
  if (g.nodes.some((n) => !n || typeof n.id !== 'string' || typeof n.brick !== 'string')) throw new Error('brique invalide dans le graphe');
  return { name: `${String(doc.name || 'Workflow importé').slice(0, 190)} (importé)`, description: String(doc.description || ''),
    enabled: false, graph: { nodes: g.nodes.map((n) => ({ x: 0, y: 0, params: {}, ...n })), edges: g.edges } };
}

/** Variables transmises (liste {name, value} ou texte) → « nom = valeur » par ligne. Fonction pure (testée). */
export function inputsText(value) {
  if (typeof value === 'string') return value;
  return (value || []).map((r) => `${r.name} = ${r.value}`).join('\n');
}

export function qcReport(report) {
  const value = (v) => (Array.isArray(v) ? v.map((seg) => (Array.isArray(seg) ? `${seg[0]}–${seg[1]} s` : seg)).join(', ') || 'aucun' : v ?? '—');
  return h('ul', { class: 'wf-qc' }, report.checks.map((c) => h('li', { class: c.ok ? 'wf-qc-ok' : 'wf-qc-fail' },
    h('span', { class: 'wf-qc-mark', 'aria-hidden': 'true' }, c.ok ? '✓' : '✗'), h('span', { class: 'visually-hidden' }, c.ok ? 'conforme : ' : 'non conforme : '),
    `${c.label} : ${value(c.value)}`, h('span', { class: 'muted' }, ` (attendu : ${c.expected})`))));
}

export { paramChoices, paramVisible, setParam };

export async function render({ api, state, params, main, signal }) {
  const manage = hasCap(state.me, 'workflows.manage');
  const canRun = canRunWorkflows(state.me);
  replace(main, pageHeader('Workflows'), loadingState());
  const approve = hasCap(state.me, 'workflows.approve');
  let catalog;
  let fieldDefs = [];
  let options = { storages: [], saved_searches: [], naming: [], deposit_storages: [], copy_storages: [], api_endpoints: [], notify_channels: [], watch_storages: [], workflows: [], delivery_targets: [], constants: [], is_admin: false };
  let workflows = [];
  try {
    [catalog, fieldDefs, options, workflows] = await Promise.all([
      api.workflowBricks(signal),
      api.metadataFields(signal).catch(() => []),
      manage ? api.workflowOptions(signal).catch(() => options) : Promise.resolve(options),
      api.workflows(signal),
    ]);
  } catch (err) {
    if (err.name === 'AbortError') return null;
    replace(main, pageHeader('Workflows'), errorState(err, { what: 'les workflows' }));
    return null;
  }
  // Couleur d'une brique : rang de sa section (.wf-tone-N), la même dans la palette et sur le canevas.
  for (const b of catalog.bricks) b.tone = `wf-tone-${Math.max(0, catalog.categories.indexOf(b.category))}`;
  const bricks = Object.fromEntries(catalog.bricks.map((b) => [b.key, b]));
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';
  const sortedFolders = () => [...state.folders].map((f) => ({ id: f.id, label: folderLabel(f.id) }))
    .sort((a, b) => a.label.localeCompare(b.label, 'fr'));
  const { storages } = options;
  const ctxSummary = { folderLabel, storages, fieldDefs, savedSearches: options.saved_searches, naming: options.naming, depositStorages: options.deposit_storages || [], copyStorages: options.copy_storages || [], apiEndpoints: options.api_endpoints || [],
    notifyChannels: options.notify_channels || [], logos: options.logos || [], watchStorages: options.watch_storages || [], workflows: options.workflows || [], deliveryTargets: options.delivery_targets || [] };
  const summary = (n) => brickSummary(bricks[n.brick], n.params, ctxSummary);

  let selectedId = openingWorkflow(workflows, params.id, lastWorkflow());
  let editing = null;                 // { wf (null : nouveau), draft: { name, description, enabled, graph } }
  let canvas = null;
  let selectedNode = null;
  let selectedMany = null;            // plusieurs briques choisies (Maj/Ctrl + clic, rectangle, Ctrl+A)
  let dirty = false;
  let runFilter = '';
  let openRun = null;
  let jobsShown = localStorage.getItem(JOBS_KEY) !== '0';
  let shownRunSteps = 'null';

  const msg = h('div', { 'aria-live': 'polite' });
  // Panneaux latéraux repliables (choix mémorisé) : replié, un panneau devient une bande étroite et le canevas
  // prend la place. Le contenu (redessiné souvent) vit dans `side` / `inspector`, le bouton reste en place.
  const side = h('div', { id: 'wf-side-body', class: 'wf-panel-body' });
  const inspector = h('div', { id: 'wf-inspector-body', class: 'wf-panel-body' });
  const stageBar = h('div', { class: 'wf-stage-bar' });
  const stageBody = h('div', { class: 'wf-stage-body' });
  let folded = (() => { try { return new Set(JSON.parse(localStorage.getItem(FOLD_KEY) || '[]')); } catch { return new Set(); } })();
  const foldButton = (key) => h('button', { type: 'button', class: 'btn btn-small btn-quiet wf-fold', 'aria-controls': `wf-${key}-body`,
    'data-fold': key, onclick: () => setFolded(key, !folded.has(key)) });
  const sideFold = foldButton('side');
  const inspectorFold = foldButton('inspector');
  const sidePanel = h('aside', { class: 'wf-side card', 'aria-label': 'Workflows et briques' }, sideFold, side);
  const inspectorPanel = h('aside', { class: 'wf-inspector card', 'aria-label': 'Détails de la brique' }, inspectorFold, inspector);
  let shell = null;
  function setFolded(key, on, save = true) {
    if (on) folded.add(key); else folded.delete(key);
    if (save) localStorage.setItem(FOLD_KEY, JSON.stringify([...folded]));
    const btn = key === 'side' ? sideFold : inspectorFold;
    const label = key === 'inspector' ? (on ? 'Déplier le panneau de détails' : 'Replier le panneau de détails')
      : editing ? (on ? 'Déplier les briques' : 'Replier les briques')
        : (on ? 'Déplier la liste des workflows' : 'Replier la liste des workflows');
    btn.setAttribute('aria-expanded', String(!on));
    btn.setAttribute('aria-label', label);
    btn.setAttribute('aria-keyshortcuts', key === 'side' ? 'E' : 'D');
    btn.title = `${translate(label)} (${key === 'side' ? 'E' : 'D'})`;
    replace(btn, icon('chevron', { cls: `wf-fold-icon wf-fold-${key}${on ? ' wf-folded' : ''}` }));
    (key === 'side' ? side : inspector).toggleAttribute('hidden', on);
    shell?.classList.toggle(`wf-${key}-folded`, on);
    if (save) requestAnimationFrame(() => canvas?.fit());
  }
  const runsHost = h('div');
  const approvalsHost = h('div');
  const current = () => workflows.find((w) => w.id === selectedId) || null;

  // --- Colonne de gauche : liste des workflows, ou palette de briques en modification ------------------------------
  let brickQuery = '';
  let workflowQuery = '';
  let dragged = null;
  const reorder = async (id, target, after) => {
    const next = moveWorkflow(workflows, id, target, after);
    if (next === workflows) return;
    const before = workflows;
    workflows = next;
    drawSide();
    document.getElementById(`wf-item-${id}`)?.focus();
    try {
      await api.orderWorkflows(next.map((w) => w.id));
      announce('Ordre des workflows enregistré.');
    } catch (err) {
      if (workflows === next) { workflows = before; if (!editing) drawSide(); }
      formMessage(msg, 'error', `Ordre non enregistré : ${err.message}`);
    }
  };
  const workflowItem = (w, shown) => {
    const li = h('li', {});
    const isAfter = (e) => { const box = li.getBoundingClientRect(); return e.clientY > box.top + box.height / 2; };
    const mark = (cls) => { li.classList.remove('wf-drop-before', 'wf-drop-after'); if (cls) li.classList.add(cls); };
    li.append(h('button', { type: 'button', id: `wf-item-${w.id}`, class: `wf-side-item${w.id === selectedId ? ' wf-current' : ''}`,
      'aria-current': w.id === selectedId ? 'true' : null, onclick: () => choose(w.id), draggable: manage ? 'true' : null, 'aria-keyshortcuts': manage ? 'Alt+ArrowUp Alt+ArrowDown' : null,
      ondragstart: (e) => { dragged = w.id; e.dataTransfer.setData('text/plain', w.name); e.dataTransfer.effectAllowed = 'move'; },
      ondragend: () => { dragged = null; },
      onkeydown: (e) => {
        if (!manage || !e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
        e.preventDefault();
        const near = shown[shown.findIndex((x) => x.id === w.id) + (e.key === 'ArrowDown' ? 1 : -1)];
        if (near) reorder(w.id, near.id, e.key === 'ArrowDown');
      } },
    h('span', { class: 'wf-side-name' }, w.name),
    h('span', { class: 'wf-side-meta' }, h('span', { class: `wf-dot ${w.enabled ? 'wf-on' : 'wf-off'}`, 'aria-hidden': 'true' }),
      w.enabled ? 'Actif' : 'Désactivé', w.active_jobs ? ` · ${w.active_jobs} job(s)` : '')));
    li.addEventListener('dragover', (e) => { if (dragged && dragged !== w.id) { e.preventDefault(); mark(isAfter(e) ? 'wf-drop-after' : 'wf-drop-before'); } });
    li.addEventListener('dragleave', () => mark(null));
    li.addEventListener('drop', (e) => { if (dragged) { e.preventDefault(); mark(null); const id = dragged; dragged = null; reorder(id, w.id, isAfter(e)); } });
    return li;
  };
  const openSections = new Set();        // palette : toutes les sections repliées au départ ; celles ouvertes le restent tant que la page est ouverte
  const drawSide = () => {
    setFolded('side', folded.has('side'), false);      // libellé du bouton : briques (modification) ou workflows
    if (editing) {
      const available = catalog.bricks.filter((b) => b.kind === 'action' && (b.key !== 'script.run' || options.is_admin));
      const list = h('div');
      const drawBricks = () => {
        const found = filterBricks(available, brickQuery);
        const groups = brickGroups(found, catalog.categories);
        replace(list, groups.length ? groups.map(([cat, items]) => h('details', { class: `wf-palette-group ${cat === ADVANCED ? '' : items[0].tone}`, open: Boolean(brickQuery) || openSections.has(cat),
          ontoggle: (e) => { if (!brickQuery) openSections[e.currentTarget.open ? 'add' : 'delete'](cat); } },
          h('summary', {}, h('span', { class: 'wf-palette-name' }, cat), h('span', { class: 'wf-palette-count' }, String(items.length))),
          items.map((b) => h('button', { type: 'button', class: `wf-palette-brick ${b.tone}`, draggable: 'true', title: b.description,
            ondragstart: (e) => { e.dataTransfer.setData('application/x-theia-brick', b.key); e.dataTransfer.effectAllowed = 'copy'; },
            onclick: () => { canvas.addNode(b.key); announce(`Brique « ${b.label} » ajoutée.`); } },
          h('span', { class: 'wf-node-icon', 'aria-hidden': 'true' }, icon(b.icon, { size: 16 })), b.label)))) : h('p', { class: 'muted' }, 'Aucune brique ne correspond.'));
        return found.length;
      };
      const search = h('input', { type: 'search', id: 'wf-brick-search', class: 'wf-brick-search', value: brickQuery, autocomplete: 'off',
        placeholder: 'Rechercher une brique…', 'aria-label': 'Rechercher une brique',
        onkeydown: (e) => {
          if (e.key !== 'Enter' || e.isComposing) return;
          e.preventDefault();
          const brick = firstBrick(brickGroups(filterBricks(available, brickQuery), catalog.categories).flatMap(([, items]) => items), brickQuery);
          if (brick) { canvas.addNode(brick.key); announce(`Brique « ${brick.label} » ajoutée.`); }
        },
        oninput: () => { brickQuery = search.value; announce(`${drawBricks()} brique(s) trouvée(s).`); } });
      drawBricks();
      replace(side, h('h2', { class: 'wf-side-title' }, 'Briques'), search,
        h('p', { class: 'help' }, 'Glissez une brique sur le canevas, ou cliquez pour l’ajouter après la brique choisie.'), list);
      return;
    }
    const title = h('h2', { class: 'wf-side-title' }, 'Workflows');
    if (!workflows.length) { replace(side, title, h('p', { class: 'muted' }, manage ? 'Aucun workflow : créez le premier.' : 'Aucun workflow configuré.')); return; }
    const list = h('div');
    const drawList = () => {
      const shown = filterWorkflows(workflows, workflowQuery);
      replace(list, shown.length ? h('ul', { class: 'wf-side-list' }, shown.map((w) => workflowItem(w, shown))) : h('p', { class: 'muted' }, 'Aucun workflow ne correspond.'));
      return shown.length;
    };
    const search = h('input', { type: 'search', id: 'wf-search', class: 'wf-brick-search', value: workflowQuery, autocomplete: 'off',
      placeholder: 'Rechercher…', 'aria-label': 'Rechercher un workflow',
      onkeydown: (e) => {                         // Entrée : ouvre le premier workflow trouvé
        if (e.key !== 'Enter' || e.isComposing) return;
        e.preventDefault();
        if (workflowQuery.trim()) list.querySelector('.wf-side-list button')?.click();
      },
      oninput: () => { workflowQuery = search.value; announce(`${drawList()} workflow(s) trouvé(s).`); } });
    drawList();
    replace(side, title, search, manage && workflows.length > 1 ? h('p', { class: 'help wf-side-hint' }, 'Glissez un workflow pour le déplacer (ou Alt + ↑ / ↓).') : null, list);
  };

  // --- Barre au-dessus du canevas --------------------------------------------------------------------------------
  const drawBar = () => {
    const wf = current();
    if (editing) {
      const d = editing.draft;
      const name = h('input', { type: 'text', id: 'wf-name', class: 'wf-name-input', maxlength: '200', value: d.name, placeholder: 'Nom du workflow',
        'aria-label': 'Nom du workflow', oninput: () => { d.name = name.value; dirty = true; } });
      replace(stageBar, name,
        h('label', { class: 'wf-toggle' }, h('input', { type: 'checkbox', checked: d.enabled, onchange: (e) => { d.enabled = e.target.checked; dirty = true; } }), ' Actif'),
        h('span', { class: 'spacer' }),
        h('button', { type: 'button', class: 'btn', onclick: () => stopEditing() }, 'Annuler'),
        h('button', { type: 'button', class: 'btn btn-primary', id: 'wf-save', onclick: save }, 'Enregistrer'));
      return;
    }
    if (!wf) { replace(stageBar); return; }
    replace(stageBar,
      h('h2', { class: 'wf-stage-title' }, wf.name),
      h('span', { class: `badge ${wf.enabled ? 'badge-ok' : 'badge-plain'}` }, wf.enabled ? 'Actif' : 'Désactivé'),
      h('span', { class: 'muted wf-stage-meta' }, `v${wf.version} · droits de ${wf.owner || 'compte supprimé'}`),
      h('span', { class: 'spacer' }),
      canRun && (wf.enabled || manage) ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => launch(wf) }, icon('play'), 'Lancer') : null,
      manage ? [
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => startEditing(wf) }, icon('edit'), 'Modifier'),
        h('button', { type: 'button', class: 'btn btn-small', title: 'Télécharger ce workflow en JSON (à importer ailleurs)',
          onclick: () => exportWorkflow(wf) }, icon('download'), 'Exporter'),
        h('button', { type: 'button', class: 'btn btn-small', onclick: (e) => toggle(wf, e.currentTarget) }, wf.enabled ? 'Désactiver' : 'Activer'),
        h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Supprimer ${wf.name}`, onclick: () => remove(wf) }, icon('trash'))] : null);
  };

  // --- Canevas ---------------------------------------------------------------------------------------------------
  const mountCanvas = () => {
    const wf = current();
    if (!editing && !wf) {
      replace(stageBody, stateBox({ kind: 'empty', title: 'Aucun workflow',
        message: manage ? 'Créez un workflow : posez un déclencheur, puis les briques à enchaîner, et reliez-les.' : 'Aucun automatisme n’est encore configuré.' }));
      canvas = null;
      return;
    }
    const graph = editing ? editing.draft.graph : structuredClone(wf.graph);
    shownRunSteps = 'null';
    canvas = createCanvas({ graph, bricks, editable: Boolean(editing), summary, note: (n) => (ignoredWork(graph, bricks, n) ? 'Repart de l’original' : null),
      onSelect: (sel) => { selectedNode = sel?.type === 'node' ? sel.id : null; selectedMany = sel?.type === 'nodes' ? sel.ids : null; drawInspector(); if (!editing) loadLive().catch(() => {}); },
      onChange: (what, id) => {
        dirty = true;
        if (id && (what === 'link' || what === 'add') && followProduced(canvas.graph, bricks, id)) announce('Fichier de la brique : le dernier produit par le workflow.');
        if (what === 'link' || what === 'add' || what === 'remove') canvas.redraw();
        if (selectedNode) drawInspector();
      } });
    replace(stageBody, canvas.el);
    requestAnimationFrame(() => canvas?.fit());
  };

  // --- Panneau de droite -----------------------------------------------------------------------------------------
  const paramControl = (param, value, id, onChange, allParams = {}) => {
    switch (param.type) {
      case 'folder': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) }, h('option', { value: '' }, '— Choisir un dossier —'),
          sortedFolders().map((f) => h('option', { value: f.id, selected: f.id === value }, f.label)));
        return sel;
      }
      case 'bool': {
        const box = h('input', { type: 'checkbox', id, checked: value ?? param.default ?? false, onchange: () => onChange(box.checked) });
        return box;
      }
      case 'choice': {
        const sel = h('select', { id, onchange: () => onChange(sel.value) },
          paramChoices(param, allParams).map(([k, label]) => h('option', { value: k, selected: k === (value ?? param.default) }, label)));
        return sel;
      }
      case 'storage': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, storages.length ? '— Choisir une destination —' : 'Aucun stockage de playout autorisé'),
          storages.map((s) => h('option', { value: s.id, selected: s.id === value }, s.name)));
        return sel;
      }
      case 'number': {
        const inp = h('input', { type: 'number', id, min: param.min, max: param.max, value: value ?? param.default ?? '',
          oninput: () => onChange(inp.value === '' ? null : Number(inp.value)) });
        return inp;
      }
      case 'template': {
        const area = h('textarea', { id, rows: '3', maxlength: '1000', oninput: () => onChange(area.value) }, value ?? '');
        return area;
      }
      case 'fields': return fieldsControl(value || {}, id, onChange);
      case 'inputs': {   // variables transmises à un sous-workflow : « nom = valeur » par ligne
        const area = h('textarea', { id, rows: '3', maxlength: '4000', class: 'mono', placeholder: 'client = {asset.fields.client}',
          oninput: () => onChange(area.value) }, inputsText(value));
        return area;
      }
      case 'field': {
        const usable = fieldDefs.filter((f) => f.active !== false && (!param.field_types || param.field_types.includes(f.type)));
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, param.field_types ? (usable.length ? '— Aucun —' : 'Aucun champ Oui / non (Paramètres)') : '— Choisir un champ —'),
          usable.map((f) => h('option', { value: f.key, selected: f.key === value }, f.label)));
        return sel;
      }
      case 'saved_search': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, options.saved_searches.length ? '— Choisir une recherche —' : 'Aucune recherche enregistrée (Médias → Enregistrer la recherche)'),
          options.saved_searches.map((x) => h('option', { value: x.id, selected: x.id === value }, `${x.name}${x.shared ? ' (partagée)' : ''}`)));
        return sel;
      }
      case 'deposit_storage': {
        const list = options.deposit_storages || [];
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un stockage —' : 'Aucun stockage en écriture autorisé'),
          list.map((s) => h('option', { value: s.id, selected: s.id === value }, `${s.name}${s.playout ? ' (playout)' : ''}`)));
        return sel;
      }
      case 'watch_storage': {
        const list = options.watch_storages || [];
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un stockage —' : 'Aucun stockage lisible'),
          list.map((s) => h('option', { value: s.id, selected: s.id === value }, s.name)));
        return sel;
      }
      case 'notify_channel': {
        const list = options.notify_channels || [];
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un canal —' : 'Aucun canal (Paramètres → Notifications)'),
          list.map((c) => h('option', { value: c.id, selected: c.id === value }, `${c.name} (${c.kind === 'smtp' ? 'courriel' : 'Matrix'})`)));
        return sel;
      }
      case 'workflow': {
        const list = (options.workflows || []).filter((w) => w.callable);
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un workflow —' : 'Aucun workflow « Appelé par un autre workflow »'),
          list.map((w) => h('option', { value: w.id, selected: w.id === value }, w.name)));
        return sel;
      }
      case 'copy_storage': {
        const list = options.copy_storages || [];
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un stockage —' : 'Aucun stockage en lecture et écriture autorisé'),
          list.map((s) => h('option', { value: s.id, selected: s.id === value }, s.name)));
        return sel;
      }
      case 'delivery_target': {
        const list = (options.delivery_targets || []).filter((t) => t.kind !== 'tams' && (t.kind !== 'aspera' || canvas.graph.nodes.find((n) => n.id === selectedNode)?.brick === 'delivery.send'));
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir une destination —' : 'Aucune destination (Paramètres → Destinations)'),
          list.map((t) => h('option', { value: t.id, selected: t.id === value }, `${t.name} — ${t.kind.toUpperCase()} ${t.where || ''}`)));
        return sel;
      }
      case 'tams_target': {
        const list = (options.delivery_targets || []).filter((t) => t.kind === 'tams');
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un serveur TAMS —' : 'Aucun serveur TAMS (Paramètres → Destinations)'),
          list.map((t) => h('option', { value: t.id, selected: t.id === value }, `${t.name} — ${t.where || ''}`)));
        return sel;
      }
      case 'api_endpoint': {
        const list = options.api_endpoints || [];
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, list.length ? '— Choisir un hôte —' : 'Aucun hôte autorisé (Paramètres → Hôtes d’API)'),
          list.map((e) => h('option', { value: e.id, selected: e.id === value }, `${e.name} — ${e.base_url}`)));
        return sel;
      }
      case 'code': {
        const area = h('textarea', { id, rows: '14', maxlength: '20000', spellcheck: 'false', class: 'wf-code',
          oninput: () => onChange(area.value) }, value ?? param.default ?? '');
        if (param.key !== 'code' || !options.is_admin) return area;
        const open = (focusTest) => openScriptEditor({ api, params: { ...allParams, code: area.value }, workflowId: editing?.wf?.id, focusTest,
          onCode: (code) => { area.value = code; onChange(code); } });
        return h('div', { class: 'wf-script-field' }, area, h('div', { class: 'actions' },
          h('button', { type: 'button', class: 'btn btn-small', onclick: () => open(false) }, icon('expand', { size: 14 }), 'Agrandir'),
          h('button', { type: 'button', class: 'btn btn-small', onclick: () => open(true) }, icon('play', { size: 14 }), 'Tester')));
      }
      case 'logo': {
        const list = options.logos || [];
        const view = h('span', { class: 'wf-logo', 'aria-hidden': 'true', hidden: true });
        const show = async (logoId) => {
          view.hidden = true;
          if (!list.some((x) => x.id === logoId)) return;
          try {
            const img = h('img', { src: logoUrl(logoId, await mediaToken(api), Date.now()), alt: '' });
            img.addEventListener('load', () => { if (sel.value === logoId) { replace(view, img); view.hidden = false; } });
          } catch { /* sans aperçu : le nom suffit */ }
        };
        const current = value || (allParams.logo_asset ? 'asset' : '');
        if (current !== (value || '')) queueMicrotask(() => onChange(current));     // brique d'avant « Logos » : ID du média seul
        const sel = h('select', { id, onchange: () => { show(sel.value); onChange(sel.value || null); } },
          h('option', { value: '' }, list.length ? '— Choisir un logo —' : 'Aucun logo (Paramètres → Logos)'),
          list.map((x) => h('option', { value: x.id, selected: x.id === current }, x.name)),
          h('option', { value: 'asset', selected: current === 'asset' }, 'Un média de Theia, par son ID'));
        show(current);
        return h('div', { class: 'wf-logo-field' }, sel, view);
      }
      case 'naming': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, options.naming.length ? '— Choisir une convention —' : 'Aucune convention (Paramètres → Conventions de nommage)'),
          options.naming.map((c) => h('option', { value: c.id, selected: c.id === value }, `${c.name} — ${c.pattern}`)));
        return sel;
      }
      default: {
        const inp = h('input', { type: 'text', id, value: value ?? '', maxlength: '255', oninput: () => onChange(inp.value) });
        return inp;
      }
    }
  };

  const fieldsControl = (values, id, onChange) => {
    const cur = { ...values };
    const set = (key, v) => {
      if (v === '' || v == null || (Array.isArray(v) && !v.length)) delete cur[key]; else cur[key] = v;
      onChange({ ...cur });
    };
    const rows = fieldDefs.filter((f) => f.active !== false).map((f) => {
      const fid = `${id}-${f.key}`;
      let control;
      if (f.type === 'choice') {
        control = h('select', { id: fid, onchange: () => set(f.key, control.value) }, h('option', { value: '' }, '— inchangé —'),
          (f.choices || []).map((c) => h('option', { value: c, selected: c === cur[f.key] }, c)));
      } else if (f.type === 'bool') {
        // Case à trois états : inchangé (indéterminée) → cochée (oui) → décochée (non) → inchangé.
        const state = h('span', { class: 'muted', 'aria-hidden': 'true' });
        control = h('input', { type: 'checkbox', id: fid });
        const show = () => {
          const v = cur[f.key];
          control.indeterminate = v === undefined;
          control.checked = v === true;
          state.textContent = v === undefined ? ' (inchangé)' : v ? ' (oui)' : ' (non)';
          control.setAttribute('aria-checked', v === undefined ? 'mixed' : String(v));
        };
        control.addEventListener('click', () => {
          const v = cur[f.key];
          set(f.key, v === undefined ? true : v === true ? false : '');
          show();
        });
        show();
        return h('div', { class: 'field field-check' }, h('label', { for: fid }, control, ` ${f.label}`, state));
      } else if (f.type === 'tags') {
        control = h('input', { type: 'text', id: fid, placeholder: 'mots-clés séparés par des virgules', value: (cur[f.key] || []).join(', '),
          oninput: () => set(f.key, control.value.split(',').map((t) => t.trim()).filter(Boolean)) });
      } else {
        control = h('input', { type: f.type === 'date' ? 'date' : f.type === 'number' ? 'number' : 'text', id: fid,
          placeholder: f.type === 'date' ? null : 'inchangé', value: cur[f.key] ?? '', oninput: () => set(f.key, control.value) });
      }
      return h('div', { class: 'field' }, h('label', { for: fid }, f.label), control);
    });
    return h('div', { id, class: 'wf-fields', tabindex: '-1' }, rows.length ? rows : h('p', { class: 'muted' }, 'Aucun champ de métadonnées actif.'));
  };

  const nodeErrors = (n) => editing?.errors?.[n.id] || {};

  // Réglages communs : nom (variables), sorties personnalisées, nouvelles tentatives.
  const flowPanel = (n, b, errs) => {
    const graph = canvas.graph;
    const changed = (redraw = true) => { dirty = true; canvas.redraw(); if (redraw) drawInspector(); };
    const err = (k) => (errs[k] ? h('p', { class: 'field-error' }, errs[k]) : null);
    const aliasId = `wf-alias-${n.id}`;
    const alias = h('input', { id: aliasId, value: n.alias || '', maxlength: '32', autocomplete: 'off', placeholder: 'ex. analyse',
      onchange: () => { const v = alias.value.trim(); if (v) n.alias = v; else delete n.alias; changed(); } });
    const produced = n.alias ? (b.produces || []) : [];
    const aliasBox = n.brick === 'var.set' ? null : h('div', { class: 'field' }, h('label', { for: aliasId }, 'Nom pour les variables'),
      h('div', { class: 'wf-inline' }, alias, n.alias ? null : h('button', { type: 'button', class: 'btn btn-small',
        onclick: () => { n.alias = freeAlias(graph, b.key.split('.').pop()); changed(); } }, 'Proposer')),
      h('p', { class: 'help' }, n.alias ? `Les sorties de cette brique deviennent {var.${n.alias}.<clé>} pour les briques suivantes.`
        : 'Facultatif : nommez la brique pour réutiliser ses résultats (nommage, textes, décisions).'),
      produced.length ? h('ul', { class: 'wf-vars' }, produced.map((p) => h('li', {}, h('code', {}, `{var.${n.alias}.${p.key}}`), ` ${p.label}`))) : null,
      err('alias'));
    const routes = n.routes || [];
    const removeRoute = (i) => {
      const key = routes[i].key;
      routes.splice(i, 1);
      if (!routes.length) delete n.routes;
      graph.edges = graph.edges.filter((e) => !(e.from === n.id && e.port === key));
      changed();
    };
    const nextKey = () => { for (let i = 1; ; i++) if (!routes.some((r) => r.key === `r${i}`)) return `r${i}`; };
    const routeRow = (r, i) => {
      const id = `wf-route-${n.id}-${i}`;
      const label = h('input', { id: `${id}-label`, value: r.label || '', maxlength: '40', placeholder: 'ex. trop fort', 'aria-label': `Nom de la sortie ${i + 1}`,
        onchange: () => { r.label = label.value.trim(); changed(false); } });
      const subject = h('input', { id: `${id}-subject`, value: r.subject || '', placeholder: '{var.analyse.loudness}', 'aria-label': `Valeur testée, sortie ${i + 1}`,
        onchange: () => { r.subject = subject.value; dirty = true; } });
      const cond = h('select', { 'aria-label': `Condition, sortie ${i + 1}`, onchange: () => { r.condition = cond.value; changed(); } },
        Object.entries(ROUTE_CONDITIONS).map(([k, l]) => h('option', { value: k, selected: k === (r.condition || 'equals') }, l)));
      const value = ['empty', 'not_empty'].includes(r.condition) ? null : h('input', { value: r.value || '', 'aria-label': `Valeur attendue, sortie ${i + 1}`,
        placeholder: 'ex. -23', onchange: (e) => { r.value = e.target.value; dirty = true; } });
      return h('li', { class: 'wf-route' },
        h('div', { class: 'wf-inline' }, label, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer la sortie ${r.label || i + 1}`,
          onclick: () => removeRoute(i) }, icon('close'))),
        h('div', { class: 'wf-inline' }, h('span', { class: 'muted' }, 'si'), subject), h('div', { class: 'wf-inline' }, cond, value));
    };
    const routesBox = h('div', { class: 'field' }, h('p', { class: 'wf-links-title' }, 'Sorties personnalisées'),
      h('p', { class: 'help' }, 'Essayées dans l’ordre après la brique : la première condition vraie choisit la sortie ; sinon, la sortie prévue par la brique.'),
      routes.length ? h('ol', { class: 'wf-routes' }, routes.map(routeRow)) : null,
      routes.length < 8 ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => {
        n.routes = [...routes, { key: nextKey(), label: '', subject: n.alias ? `{var.${n.alias}.${(b.produces || [])[0]?.key || 'status'}}` : '', condition: 'equals', value: '' }];
        changed();
      } }, icon('plus'), 'Ajouter une sortie') : null, err('routes'));
    const retry = n.retry;
    const num = (key, label, min, max, step = 1) => {
      const id = `wf-retry-${n.id}-${key}`;
      const input = h('input', { id, type: 'number', min: String(min), max: String(max), step: String(step), value: String(retry[key]),
        onchange: () => { retry[key] = Number(input.value); dirty = true; } });
      return h('div', { class: 'field' }, h('label', { for: id }, label), input);
    };
    const retryToggle = h('input', { type: 'checkbox', id: `wf-retry-${n.id}`, checked: Boolean(retry),
      onchange: (e) => { if (e.target.checked) n.retry = { attempts: 3, delay: 60, factor: 2 }; else delete n.retry; changed(); } });
    const retryBox = h('div', { class: 'field' },
      h('div', { class: 'field field-check' }, h('label', { for: retryToggle.id }, retryToggle, ' Nouvelles tentatives personnalisées')),
      retry ? h('div', { class: 'wf-retry' }, num('attempts', 'Essais au total', 1, 10), num('delay', 'Premier délai (s)', 5, 86400),
        num('factor', 'Multiplicateur', 1, 4, 0.5)) : null,
      h('p', { class: 'help' }, retry ? `Erreur passagère (stockage non monté, réseau, service indisponible) : nouvel essai après ${retry.delay} s, puis le délai est multiplié par ${retry.factor}. Une erreur définitive ne se retente pas.`
        : 'Par défaut : 3 essais espacés pour une erreur passagère.'), err('retry'));
    const vars = graphVariables(graph, bricks).filter((v) => !v.name.startsWith(`{var.${n.alias}.`) || !n.alias);
    return h('details', { class: 'wf-flow', open: Boolean(n.alias || n.routes || n.retry || errs.alias || errs.routes || errs.retry) },
      h('summary', {}, 'Sorties, variables et nouvelles tentatives'), aliasBox, routesBox, retryBox,
      vars.length ? h('div', { class: 'field' }, h('p', { class: 'wf-links-title' }, 'Variables du workflow'),
        h('ul', { class: 'wf-vars' }, vars.map((v) => h('li', {}, h('code', {}, v.name), ` ${v.label}`)))) : null);
  };

  const editNodePanel = (n) => {
    const b = bricks[n.brick];
    const errs = nodeErrors(n);
    const graph = canvas.graph;
    for (const p of b?.params || []) if (n.params[p.key] === undefined && p.default !== undefined) n.params[p.key] = p.default;
    if (String(n.params.profile || '').startsWith('u_')) {       // profil personnel : réglages actuels (il a pu changer depuis)
      Object.assign(n.params, b?.params.find((p) => p.key === 'profile')?.presets?.[n.params.profile]?.values);
    }
    const controllers = new Set((b?.params || []).flatMap((p) => [p.when?.[0], p.choices_when?.[0], p.presets ? p.key : null]).filter(Boolean));
    const fieldsFor = (b?.params || []).filter((p) => !(n.brick === 'folder.move' && p.key === 'folder_id' && n.params.source !== 'fixed'))
      .filter((p) => paramVisible(p, n.params)).map((p) => {
      const id = `wf-p-${n.id}-${p.key}`;
      const control = paramControl(p, n.params[p.key], id, (v) => {
        const before = n.params.profile;
        Object.assign(n.params, setParam(b, n.params, p.key, v)); dirty = true; canvas.redraw();
        if (n.params.profile !== before && p.key !== 'profile') drawInspector();   // repassé en « Personnalisé »
        // « dossier choisi », options d'un codec… : champs affichés selon ce choix
        if ((n.brick === 'folder.move' && p.key === 'source') || controllers.has(p.key)) drawInspector();
      }, n.params);
      const err = errs[p.key] ? h('p', { class: 'field-error' }, errs[p.key]) : null;
      if (err) control.setAttribute('aria-invalid', 'true');
      if (p.type === 'bool') return h('div', { class: 'field field-check' }, h('label', { for: id }, control, ` ${p.label}`), err);
      return h('div', { class: 'field' }, h('label', { for: id }, p.label, p.required ? h('span', { class: 'req', 'aria-hidden': 'true' }, ' *') : null),
        control, p.help ? h('p', { class: 'help' }, p.help) : null, err);
    });
    const others = graph.nodes.filter((x) => x.id !== n.id && bricks[x.brick]?.kind !== 'trigger');
    const outs = nodeOutputs(b, n);
    const linksBox = outs.map((o) => {
      const targets = graph.edges.map((e, i) => ({ e, i })).filter(({ e }) => e.from === n.id && e.port === o.key);
      const pick = h('select', { 'aria-label': `Relier la sortie${o.label ? ` « ${o.label} »` : ''} à une brique` },
        h('option', { value: '' }, '+ Relier à…'),
        others.filter((x) => canvas.canLink(n.id, o.key, x.id)).map((x) => h('option', { value: x.id }, `${bricks[x.brick]?.label} — ${summary(x) || x.id}`)));
      pick.addEventListener('change', () => { if (pick.value) { canvas.link(n.id, o.key, pick.value); drawInspector(); } });
      return h('div', { class: `wf-links-box${o.error ? ' wf-links-error' : ''}` },
        h('p', { class: 'wf-links-title' }, o.error ? 'Sortie « échec » (facultative)' : o.label ? `Sortie « ${o.label} »` : 'Suite'),
        o.error ? h('p', { class: 'help' }, 'Reliée : un échec définitif continue le job par ici au lieu d’arrêter l’exécution ; {error.message} et {error.brick} y sont disponibles.') : null,
        targets.length ? h('ul', { class: 'wf-links-list' }, targets.map(({ e, i }) => {
          const t = graph.nodes.find((x) => x.id === e.to);
          return h('li', {}, '→ ', bricks[t?.brick]?.label || e.to, ' ',
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer le lien vers ${bricks[t?.brick]?.label || e.to}`,
              onclick: () => { canvas.removeEdge(i); drawInspector(); } }, icon('close')));
        })) : h('p', { class: 'muted' }, b.kind === 'trigger' ? 'Reliez le déclencheur à une brique.' : 'Aucune suite : le job s’arrête ici.'),
        pick);
    });
    const triggerSwitch = b?.kind === 'trigger' ? h('div', { class: 'field' }, h('label', { for: 'wf-trigger-kind' }, 'Déclencheur'),
      h('select', { id: 'wf-trigger-kind', onchange: (e) => { n.brick = e.target.value; n.params = {}; dirty = true; canvas.redraw(); drawInspector(); } },
        catalog.bricks.filter((x) => x.kind === 'trigger').map((x) => h('option', { value: x.key, selected: x.key === n.brick }, x.label)))) : null;
    return [h('h2', {}, icon(b?.icon || 'info'), ' ', b?.label || n.brick), h('p', { class: 'help' }, b?.description || ''),
      errs.brick ? h('p', { class: 'form-msg form-msg-error' }, errs.brick) : null,
      triggerSwitch,
      ((work) => (work ? h('div', { class: 'form-msg form-msg-info' }, h('p', {}, `Cette brique repart de l’original : le résultat de « ${bricks[work.brick]?.label || work.brick} » n’est pas utilisé.`),
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => { n.params.source = 'last'; dirty = true; canvas.redraw(); drawInspector(); } }, 'Prendre le dernier fichier produit')) : null))(ignoredWork(graph, bricks, n)),
      fieldsFor,
      n.brick === 'webhook.receive' ? (editing.wf?.webhook_url && editing.wf.trigger?.brick === 'webhook.receive' ? webhookBox(editing.wf)
        : h('p', { class: 'help wf-webhook' }, icon('link'), ' L’adresse à appeler apparaît ici dès que le workflow est enregistré.')) : null,
      b?.kind === 'action' ? flowPanel(n, b, errs) : null, outs.length ? h('h3', {}, 'Liens') : null, linksBox,
      b?.kind !== 'trigger' ? h('button', { type: 'button', class: 'btn btn-danger btn-small wf-remove', onclick: () => { canvas.removeNode(n.id); announce('Brique retirée.'); } },
        icon('trash'), 'Retirer la brique') : null];
  };

  const drawInspector = () => {
    if (!canvas) { replace(inspector); return; }
    const n = selectedNode && canvas.graph.nodes.find((x) => x.id === selectedNode);
    if (editing && n) { replace(inspector, editNodePanel(n)); return; }
    if (selectedMany?.length > 1) {
      const names = selectedMany.map((id) => canvas.graph.nodes.find((x) => x.id === id)).filter(Boolean)
        .map((x) => bricks[x.brick]?.label || x.brick);
      const status = h('p', { class: 'help', role: 'status' });
      replace(inspector, h('h2', {}, `${names.length} briques sélectionnées`),
        h('ul', { class: 'wf-multi' }, names.map((name) => h('li', {}, name))),
        h('div', { class: 'wf-multi-actions' },
          h('button', { type: 'button', class: 'btn btn-small', onclick: () => { const c = canvas.copy(); status.textContent = c ? `${c} brique(s) copiée(s).` : 'Le déclencheur ne se copie pas.'; } }, icon('copy'), 'Copier'),
          editing ? h('button', { type: 'button', class: 'btn btn-small btn-danger', onclick: () => canvas.removeSelected() }, icon('trash'), 'Supprimer') : null),
        h('p', { class: 'help' }, editing
          ? 'Ctrl+C copier, Ctrl+X couper, Ctrl+V coller (sous la souris), Suppr supprimer, flèches pour déplacer, Échap pour désélectionner. Le déclencheur n’est ni copié ni supprimé.'
          : 'Ctrl+C copie ces briques : collez-les (Ctrl+V) dans un workflow en modification.'),
        status);
      return;
    }
    if (editing) {
      const d = editing.draft;
      const desc = h('textarea', { id: 'wf-desc', rows: '3', maxlength: '2000', oninput: () => { d.description = desc.value; dirty = true; } }, d.description || '');
      replace(inspector, h('h2', {}, 'Workflow'),
        h('div', { class: 'field' }, h('label', { for: 'wf-desc' }, 'Description'), desc),
        h('p', { class: 'help' }, 'Choisissez une brique sur le canevas pour la régler. Tirez la pastille de droite d’une brique vers une autre pour les relier ; un lien se retire en le choisissant puis Suppr.'),
        h('p', { class: 'help' }, 'Plusieurs briques : Maj ou Ctrl + clic, ou Maj + glisser sur le fond ; Ctrl+A toutes. Ctrl+C / Ctrl+X / Ctrl+V pour copier, couper et coller (aussi d’un workflow à l’autre), Suppr pour supprimer.'),
        canvas.canPaste() ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => canvas.paste() }, icon('copy'), 'Coller les briques copiées') : null,
        h('p', { class: 'help' }, 'Les briques s’exécutent avec vos droits, revérifiés à chaque exécution. Une étape en échec n’a aucun effet ; elle peut être relancée.'),
        editing.general?.length ? h('div', { class: 'form-msg form-msg-error', role: 'alert' }, editing.general.map((m) => h('p', {}, m))) : null);
      return;
    }
    const wf = current();
    if (n) {
      const b = bricks[n.brick];
      replace(inspector, h('h2', {}, icon(b?.icon || 'info'), ' ', b?.label || n.brick), h('p', { class: 'help' }, b?.description || ''),
        summary(n) ? h('p', {}, summary(n)) : null,
        n.brick === 'webhook.receive' && wf?.webhook_url ? webhookBox(wf) : null,
        h('div', { class: 'wf-node-live wf-inspector-live', id: 'wf-inspector-live' }),
        h('div', { class: 'wf-inspector-history', id: 'wf-inspector-history' }));
      return;
    }
    replace(inspector, h('h2', {}, 'À propos'),
      wf?.webhook_url ? webhookBox(wf) : null,
      wf?.description ? h('p', {}, wf.description) : h('p', { class: 'muted' }, 'Pas de description.'),
      wf ? h('p', { class: 'muted' }, `${wf.runs.succeeded || 0} réussi(s), ${wf.runs.failed || 0} en échec`,
        wf.last_run_at ? ` · dernier ${formatRelative(wf.last_run_at)}` : '') : null,
      h('h3', {}, 'États des jobs'),
      h('ul', { class: 'wf-legend' }, STATE_HELP.map(([k, label]) => h('li', {}, statusBadge(k), ' ', label.split(' : ')[1]))));
  };

  // Adresse du déclencheur Webhook : secrète (gestionnaires des workflows seulement), copiable, avec un exemple d'appel.
  const webhookBox = (wf) => {
    const url = wf.webhook_url;
    const status = h('span', { class: 'help', role: 'status' });
    const input = h('input', { type: 'text', readonly: true, value: url, class: 'mono', id: 'wf-webhook-url', 'aria-label': `Adresse du webhook du workflow ${wf.name}` });
    return h('div', { class: 'field wf-webhook' },
      h('h3', {}, icon('link'), ' Webhook : ', h('strong', {}, wf.name)),
      !wf.enabled ? h('p', { class: 'form-msg form-msg-error' }, 'Workflow désactivé : les appels sont refusés (409) tant qu’il n’est pas activé.') : null,
      h('label', { for: 'wf-webhook-url' }, `Adresse à appeler depuis l’extérieur (POST) — propre à « ${wf.name} », secrète`), input,
      h('div', {}, h('button', { type: 'button', class: 'btn btn-small', onclick: async () => {
        try { await copyText(url); status.textContent = 'Adresse copiée.'; } catch { input.select(); status.textContent = 'Copiez l’adresse sélectionnée (Ctrl+C).'; }
      } }, icon('copy'), 'Copier'), ' ', status),
      h('p', { class: 'help' }, 'Exemple : ', h('code', {}, `curl -X POST -H 'Content-Type: application/json' -d '{"asset_code": "…"}' '${url}'`)),
      h('p', { class: 'help' }, 'Pour changer d’adresse : Modifier, cochez « Nouvelle adresse à l’enregistrement », puis Enregistrer.'));
  };

  // --- Actions sur un workflow -----------------------------------------------------------------------------------
  const choose = (id) => {
    if (editing) return;
    selectedId = id;
    selectedNode = null;
    openRun = null;
    history.replaceState(null, '', `#/workflows?id=${encodeURIComponent(id)}`);   // adresse partageable, sans recharger la vue
    drawAll();
    loadLive();
    loadRuns();
  };
  const startEditing = (wf = null, imported = null) => {
    const trigger = { id: 't', brick: 'asset.ready', params: {}, x: 40, y: 120 };
    editing = { wf, draft: wf ? { name: wf.name, description: wf.description, enabled: wf.enabled, graph: structuredClone(wf.graph) }
      : imported || { name: '', description: '', enabled: true, graph: { nodes: [trigger], edges: [] } }, errors: {}, general: [] };
    selectedNode = wf || imported ? null : 't';
    dirty = Boolean(imported);
    drawAll();
    if (selectedNode) canvas.select(selectedNode);
    document.getElementById('wf-name')?.focus();
  };
  // Export : fichier JSON téléchargé ; import : brouillon ouvert dans l'éditeur, désactivé, validé à l'enregistrement
  // (dossiers, stockages, champs… de cette installation et droits du compte vérifiés comme pour un nouveau workflow).
  const exportWorkflow = (wf) => {
    const blob = new Blob([JSON.stringify(workflowExport(wf), null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const name = `${wf.name.replace(/[^\w .()-]+/g, '_').slice(0, 80)}.theia-workflow.json`;
    const a = h('a', { href: url, download: name, hidden: true });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    announce(`Workflow exporté : ${name}.`);
  };
  const importInput = h('input', { type: 'file', accept: '.json,application/json', hidden: true, onchange: async () => {
    const file = importInput.files?.[0];
    importInput.value = '';
    if (!file) return;
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error('fichier trop gros (2 Mo au plus)');
      const draft = parseWorkflowImport(await file.text());
      startEditing(null, draft);
      formMessage(msg, 'ok', `« ${draft.name} » importé : vérifiez les briques (dossiers, stockages, champs de cette installation), puis enregistrez. Il est désactivé.`);
    } catch (err) { formMessage(msg, 'error', `Import impossible : ${err.message}`); }
  } });
  const stopEditing = async (force = false) => {
    if (!force && dirty && !(await confirmDialog({ title: 'Abandonner les modifications ?', confirmLabel: 'Abandonner',
      consequences: ['Les briques et liens modifiés depuis le dernier enregistrement sont perdus.'] }))) return;
    editing = null;
    selectedNode = null;
    dirty = false;
    drawAll();
    loadLive();
  };
  const save = async (e) => {
    const button = e.currentTarget;
    const d = editing.draft;
    if (!d.name.trim()) { markInvalid(document.getElementById('wf-name'), 'Donnez un nom au workflow.'); document.getElementById('wf-name').focus(); return; }
    busy(button, true, 'Enregistrement…');
    const body = { name: d.name, description: d.description || null, enabled: d.enabled, graph: canvas.graph };
    try {
      const saved = editing.wf ? await api.updateWorkflow(editing.wf.id, body) : await api.createWorkflow(body);
      workflows = await api.workflows(signal);
      selectedId = saved.id;
      workflowQuery = '';
      formMessage(msg, 'ok', `Workflow « ${saved.name} » enregistré.`);
      await stopEditing(true);
      loadRuns();
    } catch (err) {
      busy(button, false);
      if (err.status === 422 && Array.isArray(err.detail)) {
        const places = errorsByPlace(err.detail);
        const nodes = canvas.graph.nodes;
        editing.errors = Object.fromEntries(Object.entries(places.nodes).map(([i, m]) => [nodes[i]?.id, m]));
        editing.general = places.general;
        canvas.setErrors(Object.fromEntries(Object.entries(editing.errors).map(([id, m]) => [id, Object.values(m)[0]])));
        const first = Object.keys(editing.errors)[0];
        if (places.name) markInvalid(document.getElementById('wf-name'), places.name);
        formMessage(msg, 'error', `Workflow refusé : ${[...Object.values(editing.errors).flatMap((m) => Object.values(m)), ...places.general, places.name].filter(Boolean).length} point(s) à corriger.`);
        if (first) { selectedNode = first; canvas.select(first); }
        drawInspector();
      } else formMessage(msg, 'error', err.message);
    }
  };
  const toggle = async (wf, button) => {
    busy(button, true);
    try {
      await api.updateWorkflow(wf.id, { enabled: !wf.enabled });
      announce(wf.enabled ? `${wf.name} désactivé.` : `${wf.name} activé.`);
      workflows = await api.workflows(signal);
      drawSide();
      drawBar();
    } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };
  const remove = async (wf) => {
    const ok = await confirmDialog({ title: `Supprimer « ${wf.name} » ?`, confirmLabel: 'Supprimer',
      consequences: ['Le workflow et l’historique de ses exécutions sont supprimés.', 'Les médias ne sont pas touchés.'] });
    if (!ok) return;
    try {
      await api.deleteWorkflow(wf.id);
      formMessage(msg, 'ok', `Workflow « ${wf.name} » supprimé.`);
      workflows = await api.workflows(signal);
      selectedId = workflows[0]?.id || null;
      drawAll();
      loadRuns();
    } catch (err) { formMessage(msg, 'error', err.message); }
  };
  const launch = (wf) => {
    const input = h('input', { type: 'text', id: 'wf-run-code', maxlength: '6', autocomplete: 'off', spellcheck: 'false',
      class: 'mono', placeholder: 'K5L5WP', 'aria-describedby': 'wf-run-code-help' });
    const out = h('div', { 'aria-live': 'polite' });
    let dialog;
    const go = async (e) => {
      const button = e?.currentTarget;
      const code = input.value.trim();
      busy(button, true);
      try {
        const run = await api.startWorkflow(wf.id, code ? { asset_code: code } : {});
        dialog.close();
        formMessage(msg, 'ok', `Workflow « ${wf.name} » lancé${run.asset_title ? ` sur « ${run.asset_title} »` : ''}.`);
        openRun = run.id;
        loadRuns();
        loadLive();
      } catch (err) {
        if (err.status === 422) markInvalid(input, err.message); else formMessage(out, 'error', err.message);
        busy(button, false);
      }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
    dialog = openDialog({ title: `Lancer « ${wf.name} »`,
      body: h('div', {}, h('div', { class: 'field' }, h('label', { for: input.id }, 'ID du média'), input,
        h('p', { class: 'help', id: 'wf-run-code-help' }, 'L’ID court affiché sur la fiche du média. Les briques s’exécutent avec les droits du propriétaire du workflow.')), out),
      actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'),
        h('button', { type: 'button', class: 'btn btn-primary', onclick: go }, icon('play'), 'Lancer')] });
    input.focus();
  };

  // --- Jobs (exécutions) -----------------------------------------------------------------------------------------
  // Rapport d'une étape de contrôle : téléchargé avec la session (droits revérifiés par l'API), comme Send to.
  const downloadStepReport = async (run, s, trigger) => {
    busy(trigger, true, 'Téléchargement…');
    try {
      const res = await api.workflowStepReport(run.id, s.id);
      const blob = await res.blob();
      const match = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get('Content-Disposition') || '');
      const name = match ? decodeURIComponent(match[1]) : 'rapport.txt';
      const url = URL.createObjectURL(blob);
      const a = h('a', { href: url, download: name, hidden: true });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      announce(`Rapport téléchargé : ${name}.`);
    } catch (err) {
      formMessage(msg, 'error', `Rapport indisponible : ${err.message}`);
    }
    busy(trigger, false);
  };

  /** Temps passé par le job dans une brique, attente comprise ; brique en cours : « depuis ». */
  const stepTime = (s) => {
    if (s.finished_at && s.started_at) {
      return h('span', { class: 'wf-step-time', title: `Arrivée ${formatDate(s.created_at)}, sortie ${formatDate(s.finished_at)}` },
        ` · ${shortDuration(Math.max(0, (parseApiDate(s.finished_at) - parseApiDate(s.created_at)) / 1000))}`);
    }
    return s.finished_at || !s.created_at ? null : h('span', { class: 'wf-step-time' }, ` · depuis ${formatElapsed(s.created_at)}`);
  };
  const stepRows = (run) => h('ol', { class: 'steps wf-run-steps' }, (run.steps || []).map((s) => h('li', {},
    statusBadge(s.status === 'ready' || (s.status === 'running' && s.output?.waiting) ? 'waiting' : s.status), ' ', h('strong', {}, s.label), s.exit ? [' ', exitBadge(s.exit)] : null, stepTime(s),
    ((text) => (text ? h('span', { class: 'muted' }, ' · ', text) : null))(brickSummary(bricks[s.brick], s.params, ctxSummary)),
    s.output?.decision ? h('span', {}, ` · ${s.output.decision === 'approved' ? 'validé' : 'refusé'} par ${s.output.decided_by}`,
      s.output.comment ? ` : « ${s.output.comment} »` : '') : null,
    s.worker ? h('span', { class: 'muted' }, ' · worker ', h('span', { class: 'mono' }, s.worker)) : null,
    s.attempts > 1 ? h('span', { class: 'muted' }, ` · ${s.attempts} essais`) : null,
    s.next_attempt_at && ['ready', 'on_hold'].includes(s.status) ? h('span', { class: 'muted' }, ` · reprise ${formatRelative(s.next_attempt_at)}`) : null,
    s.status === 'running' && s.output?.media_job ? h('span', { class: 'muted' },
      ` · ${s.output.detail || 'en cours'}${s.output.progress != null ? ` (${s.output.progress} %)` : ''}`) : null,
    s.output?.message ? h('span', { class: 'muted' }, ` · « ${withoutExit(s.output.message, s.exit)} »`) : null,
    s.output?.report?.checks ? qcReport(s.output.report) : null,
    s.output?.report?.kind === 'pse' ? h('p', { class: 'help' }, s.output.report.disclaimer) : null,
    s.output?.report ? h('button', { type: 'button', class: 'btn btn-small', onclick: (e) => downloadStepReport(run, s, e.currentTarget) },
      icon('download'), 'Rapport (.txt)') : null,
    s.output?.calls?.length ? h('details', { class: 'wf-calls' }, h('summary', {}, `${s.output.calls.length} connexion(s) réseau du script`),
      h('ul', {}, s.output.calls.map((c) => h('li', { class: c.allowed ? null : 'wf-qc-fail' },
        `${c.method} ${c.host}:${c.port} — ${c.allowed ? `${c.sent} o envoyés, ${c.received} o reçus` : `refusée : ${c.reason}`}`)))) : null,
    s.error ? h('p', { class: s.status === 'cancelled' ? 'muted' : 'form-msg form-msg-error' }, s.error) : null)));

  const runAction = async (fn, run, button, done) => {
    busy(button, true);
    try { await fn(run.id); announce(done); await Promise.all([loadRuns(), loadLive()]); } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };

  const savePriority = async (run, value) => {
    try { await api.setWorkflowRunPriority(run.id, value); announce(`Priorité : ${priorityLabel(value)}`); } catch (err) {
      formMessage(msg, 'error', `Priorité non modifiée : ${err.message}`);
    }
    await loadRuns().catch(() => {});
  };

  // Jobs en échec ou annulés : suppression (un seul, ou tous ceux du workflow affiché) après confirmation ; les fichiers de
  // travail des briques partent au prochain nettoyage.
  const deleteRun = async (run, button) => {
    const ok = await confirmDialog({ title: run.status === 'cancelled' ? 'Supprimer ce job annulé ?' : 'Supprimer ce job en échec ?',
      message: run.asset_title ? `Le job sur « ${run.asset_title} » et ses étapes seront supprimés ; il ne pourra plus être relancé. Le média n’est pas touché.`
        : 'Le job et ses étapes seront supprimés ; il ne pourra plus être relancé.',
      confirmLabel: 'Supprimer', danger: true });
    if (!ok) return;
    if (openRun === run.id) openRun = null;
    await runAction(api.deleteWorkflowRun, run, button, 'Job supprimé.');
  };
  const deleteAll = async (status, count, button) => {
    const wf = current();
    const cancelled = status === 'cancelled';
    const ok = await confirmDialog({ title: cancelled ? `Supprimer ${count} job(s) annulé(s) ?` : `Supprimer ${count} job(s) en échec ?`,
      message: cancelled
        ? (wf ? `Tous les jobs annulés de « ${wf.name} » et leurs étapes seront supprimés. Les médias ne sont pas touchés.`
          : 'Tous les jobs annulés et leurs étapes seront supprimés. Les médias ne sont pas touchés.')
        : wf ? `Tous les jobs en échec de « ${wf.name} » et leurs étapes seront supprimés ; ils ne pourront plus être relancés. Les médias ne sont pas touchés.`
          : 'Tous les jobs en échec et leurs étapes seront supprimés ; ils ne pourront plus être relancés. Les médias ne sont pas touchés.',
      confirmLabel: 'Supprimer', danger: true });
    if (!ok) return;
    busy(button, true);
    try {
      const res = await api.deleteWorkflowRuns(selectedId, status);
      openRun = null;
      announce(cancelled ? `${res.deleted} job(s) annulé(s) supprimé(s).` : `${res.deleted} job(s) en échec supprimé(s).`);
      await Promise.all([loadRuns(), loadLive()]);
    } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };

  const runSelection = selection({ remove: (id) => api.deleteWorkflowRun(id),
    message: 'Les jobs choisis et leurs étapes seront supprimés ; ils ne pourront plus être relancés. Les médias ne sont pas touchés.',
    after: async ({ errors, text }) => {
      formMessage(msg, errors.length ? 'error' : 'ok', text);
      openRun = null;
      await Promise.all([loadRuns(), loadLive()]);
    } });

  const drawRuns = (data, details) => {
    const removable = manage && ['failed', 'cancelled'].includes(runFilter);      // jamais de suppression dans « Tous »
    runSelection.start(removable ? data.items.filter((r) => r.status === runFilter).map((r) => r.id) : []);
    const filters = h('div', { class: 'segmented', role: 'group', 'aria-label': 'Filtrer les jobs' },
      RUN_FILTERS.map(([key, label]) => h('button', { type: 'button', class: 'btn btn-small',
        'aria-pressed': String(runFilter === key), onclick: () => { runFilter = key; loadRuns(); } },
      label, key ? ` (${key === 'running' ? (data.counts.running || 0) + (data.counts.pending || 0) : data.counts[key] || 0})` : '')));
    const rows = data.items.map((r) => {
      const isOpen = openRun === r.id;
      return [h('tr', { class: isOpen ? 'wf-run-open' : null },
        removable ? runSelection.cell(r.id, `job du ${formatDate(r.created_at)}`) : null,
        h('td', {}, h('div', { class: 'wf-run-date' }, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-expanded': String(isOpen),
          'aria-label': `Étapes du job du ${formatDate(r.created_at)}`, onclick: () => { openRun = isOpen ? null : r.id; loadRuns(); } }, icon('chevron')),
        formatDate(r.created_at))),
        selectedId ? null : h('td', {}, r.workflow_name),
        h('td', {}, r.asset_id ? h('a', { href: `#/assets/${r.asset_id}` }, r.asset_title || r.asset_code) : h('span', { class: 'muted' }, 'sans média'),
          r.asset_code ? h('div', { class: 'muted mono' }, idWithCopy(r.asset_code)) : null,
          r.clip_in != null ? h('div', { class: 'run-clip' }, h('span', { class: 'badge badge-clip' }, 'Subclip'), ' ', h('strong', {}, r.subclip_title || '—'), h('span', { class: 'muted' }, ` ${Number(r.clip_in).toFixed(1).replace('.', ',')} → ${Number(r.clip_out).toFixed(1).replace('.', ',')} s`)) : null),
        h('td', {}, statusBadge(r.state), r.triggered_by === 'manual' ? h('div', { class: 'muted' }, 'lancement manuel') : r.triggered_by === 'schedule.interval' ? h('div', { class: 'muted' }, 'planifié') : r.triggered_by === 'webhook.receive' ? h('div', { class: 'muted' }, 'webhook') : r.triggered_by === 'folder.watch' ? h('div', { class: 'muted' }, 'watch folder') : null),
        h('td', {}, priorityControl({ value: r.priority, editable: manage && ['pending', 'running', 'failed'].includes(r.status),
          what: `job du ${formatDate(r.created_at)}`, save: (v) => savePriority(r, v) })),
        h('td', {}, h('strong', {}, progressLabel(r)), r.current.length ? h('div', { class: 'muted' }, `sur : ${r.current.join(', ')}`) : null),
        h('td', { class: 'wf-run-error' }, r.error || ''),
        h('td', {}, manage && r.status === 'failed' ? h('button', { type: 'button', class: 'btn btn-small',
          onclick: (e) => runAction(api.retryWorkflowRun, r, e.currentTarget, 'Job relancé.') }, icon('retry'), 'Relancer') : null,
        removable && r.status === runFilter ? h('button', { type: 'button', class: 'btn btn-small btn-danger',
          'aria-label': r.status === 'cancelled' ? `Supprimer le job annulé du ${formatDate(r.created_at)}` : `Supprimer le job en échec du ${formatDate(r.created_at)}`,
          onclick: (e) => deleteRun(r, e.currentTarget) }, icon('trash'), 'Supprimer') : null,
        manage && (r.status === 'running' || r.status === 'pending') ? h('button', { type: 'button', class: 'btn btn-small',
          onclick: (e) => runAction(api.cancelWorkflowRun, r, e.currentTarget, 'Job annulé.') }, 'Annuler') : null)),
      isOpen ? h('tr', { class: 'wf-run-detail' }, h('td', { colspan: String((selectedId ? 7 : 8) + (removable ? 1 : 0)) }, details ? stepRows(details) : loadingState())) : null];
    });
    const heads = ['Date', selectedId ? null : 'Workflow', 'Média', 'État', 'Priorité', 'Avancement', 'Erreur', ''].filter((x) => x !== null);
    const failed = data.counts.failed || 0;
    const cancelled = data.counts.cancelled || 0;
    replace(runsHost, h('div', { class: 'filters' }, filters,
      removable && runFilter === 'failed' && failed ? h('button', { type: 'button', class: 'btn btn-small btn-danger', id: 'wf-delete-failed',
        onclick: (e) => deleteAll('failed', failed, e.currentTarget) }, icon('trash'), `Supprimer les jobs en échec (${failed})`) : null,
      removable && runFilter === 'cancelled' && cancelled ? h('button', { type: 'button', class: 'btn btn-small btn-danger', id: 'wf-delete-cancelled',
        onclick: (e) => deleteAll('cancelled', cancelled, e.currentTarget) }, icon('trash'), `Supprimer les jobs annulés (${cancelled})`) : null, removable ? runSelection.button : null),
      data.items.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', { class: 'visually-hidden' }, 'Jobs du moteur de workflows, les plus récents d’abord'),
        h('thead', {}, h('tr', {}, removable ? runSelection.head() : null, heads.map((t) => h('th', { scope: 'col' }, t)))),
        h('tbody', {}, rows))) : stateBox({ kind: 'empty', title: 'Aucun job', message: runFilter ? 'Aucun job dans cet état.' : 'Les jobs apparaîtront ici dès qu’un workflow se déclenche.' }),
      data.total > data.items.length ? h('p', { class: 'muted' }, `${data.items.length} affichés sur ${data.total}.`) : null);
    runSelection.sync();
  };

  const loadRuns = async () => {
    if (!jobsShown) return;                          // tableau masqué : rien à rafraîchir
    const data = await api.workflowRuns({ status: runFilter || undefined, workflow_id: selectedId || undefined, limit: 50 }, signal);
    const details = openRun && data.items.some((r) => r.id === openRun) ? await api.workflowRun(openRun, signal).catch(() => null) : null;
    drawRuns(data, details);
    if (canvas && !editing) {
      const steps = details && details.workflow_id === selectedId ? Object.fromEntries(details.steps.map((s) => [s.node_id, s.status === 'running' && s.output?.waiting ? 'ready' : s.status])) : null;
      const key = JSON.stringify(steps);
      if (key !== shownRunSteps) { shownRunSteps = key; canvas.setRunSteps(steps); }   // redessin seulement si ça change
    }
  };
  const drawApprovals = (list) => {
    if (!list.length) { replace(approvalsHost); return; }
    replace(approvalsHost, h('section', { class: 'card wf-approvals', 'aria-labelledby': 'h-approvals' },
      h('h2', { id: 'h-approvals' }, icon('check'), ` À valider (${list.length})`),
      h('ul', { class: 'wf-approval-list' }, list.map((a) => {
        const comment = h('input', { type: 'text', maxlength: '500', placeholder: 'Commentaire (facultatif)',
          'aria-label': `Commentaire pour ${a.asset_title || a.workflow_name}` });
        const decide = async (decision, button) => {
          busy(button, true);
          try {
            await api.decideWorkflowStep(a.run_id, a.step_id, { decision, comment: comment.value.trim() || null });
            announce(decision === 'approved' ? 'Validé.' : 'Refusé.');
            await Promise.all([loadApprovals(), loadRuns(), loadLive()]);
          } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
        };
        return h('li', { class: 'wf-approval' },
          h('div', {}, h('strong', {}, a.message || 'Valider ce média ?'),
            h('div', { class: 'muted' }, a.workflow_name, ' · ', a.asset_id ? h('a', { href: `#/assets/${a.asset_id}` }, a.asset_title || a.asset_code) : 'sans média',
              a.since ? ` · depuis ${formatElapsed(a.since)}` : '', a.timeout_at ? ` · expire ${formatRelative(a.timeout_at)}` : '')),
          approve ? h('div', { class: 'wf-approval-actions' }, comment,
            h('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: (e) => decide('approved', e.currentTarget) }, icon('check'), 'Valider'),
            h('button', { type: 'button', class: 'btn btn-small btn-danger', onclick: (e) => decide('rejected', e.currentTarget) }, icon('close'), 'Refuser'))
            : h('p', { class: 'muted' }, 'Droit « Workflows : valider » requis pour décider.'));
      }))));
  };
  const loadApprovals = async () => drawApprovals(await api.workflowApprovals(signal).catch(() => []));
  const loadLive = async () => {
    if (!selectedId || editing || !canvas) return;
    const live = await api.workflowLive(selectedId, signal);
    canvas.setLive(live);
    const box = document.getElementById('wf-inspector-live');
    const c = selectedNode && live.nodes[selectedNode];
    if (box) {
      const jobs = (selectedNode && live.jobs?.[selectedNode]) || [];
      replace(box, ...(c ? Object.entries(LIVE_STATES)
        .filter(([k]) => c[k]).map(([k, label]) => h('span', { class: `wf-chip wf-chip-${k}` }, `${c[k]} ${label}`)) : [h('span', { class: 'muted' }, 'Aucun job sur cette brique.')]),
      jobs.length ? h('ul', { class: 'wf-live-jobs', 'aria-label': 'Médias sur cette brique' }, jobs.map((j) => h('li', {},
        h('span', { class: `wf-chip wf-chip-${j.status}` }, LIVE_STATES[j.status] || j.status), ' ',
        j.asset_id ? h('a', { href: `#/assets/${j.asset_id}` }, j.asset_title || j.asset_code) : h('span', { class: 'muted' }, 'sans média'),
        j.asset_code ? h('span', { class: 'muted mono' }, ' ', idWithCopy(j.asset_code)) : null,
        h('div', { class: 'muted' }, j.detail ? `${j.detail}${j.progress != null ? ` (${j.progress} %)` : ''} · ` : '', `depuis ${formatElapsed(j.since)} · `,
          h('button', { type: 'button', class: 'btn-link', onclick: () => showRun(j.run_id) }, 'voir le job')),
        previousLine(j.previous)))) : null);
      await loadHistory(JSON.stringify([c, jobs.map((j) => j.run_id)]));
    }
  };
  /** « Avant : Transcoder (1 min 29 s) » : temps passé par le média dans la brique précédente. */
  const previousLine = (p) => (p ? h('div', { class: 'muted' }, 'Avant : ', p.label, p.seconds != null ? ` (${shortDuration(p.seconds)})` : '') : null);

  // Historique de la brique choisie : relu quand les jobs présents changent, sinon toutes les 15 s.
  let lastPast = { key: null, at: 0 };         // (pas « history » : nom de l'objet du navigateur)
  const loadHistory = async (jobsKey) => {
    const node = selectedNode;
    const box = document.getElementById('wf-inspector-history');
    if (!box || !node) return;
    const key = `${selectedId}/${node}/${jobsKey}`;
    if (box.childElementCount && lastPast.key === key && Date.now() - lastPast.at < 15000) return;
    lastPast = { key, at: Date.now() };
    const data = await api.workflowNodeHistory(selectedId, node, signal).catch(() => null);
    if (!data || node !== selectedNode || !box.isConnected) return;
    const top = box.querySelector('ul')?.scrollTop || 0;
    replace(box, h('h3', {}, `Historique (${data.total})`),
      data.items.length ? h('ul', { class: 'wf-live-jobs', 'aria-label': 'Médias passés dans cette brique' }, data.items.map((p) => h('li', {},
        statusBadge(p.status), ' ', exitBadge(p.exit), p.exit ? ' ' : null,
        p.asset_id ? h('a', { href: `#/assets/${p.asset_id}` }, p.asset_title || p.asset_code) : h('span', { class: 'muted' }, 'sans média'),
        p.asset_code ? h('span', { class: 'muted mono' }, ' ', idWithCopy(p.asset_code)) : null,
        h('div', { class: 'muted' }, p.seconds != null ? [h('strong', {}, shortDuration(p.seconds)), ' dans la brique · '] : null, `${formatDate(p.finished_at)} · `,
          h('button', { type: 'button', class: 'btn-link', onclick: () => showRun(p.run_id) }, 'voir le job')),
        previousLine(p.previous)))) : h('p', { class: 'muted' }, 'Aucun média n’est encore passé dans cette brique.'),
      data.total > data.items.length ? h('p', { class: 'muted' }, `${data.items.length} affichés sur ${data.total}.`) : null);
    const list = box.querySelector('ul');
    if (list) list.scrollTop = top;
  };

  /** Ouvre le détail d'un job dans le tableau Jobs (affiché s'il était masqué). */
  const showRun = async (runId) => {
    openRun = runId;
    runFilter = '';
    setJobsShown(true);
    await loadRuns();
    document.getElementById('wf-jobs')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  const refresh = () => Promise.all([choosingPriority() ? null : loadRuns(), loadLive(), loadApprovals()]);
  /** Workflow affiché supprimé ailleurs (autre onglet, autre utilisateur, API) : liste relue, un autre est affiché. */
  const workflowGone = async () => {
    const list = await api.workflows(signal);
    if (editing) return;                             // modification commencée entre-temps : le brouillon reste
    workflows = list;
    if (current()) return;                           // un autre workflow a été choisi entre-temps
    selectedId = workflows[0]?.id || null;
    selectedNode = null;
    openRun = null;
    history.replaceState(null, '', selectedId ? `#/workflows?id=${encodeURIComponent(selectedId)}` : '#/workflows');
    drawAll();
    formMessage(msg, 'error', 'Le workflow affiché n’existe plus : il a été supprimé.');
    await loadRuns();
  };

  const drawAll = () => { rememberWorkflow(selectedId); drawSide(); drawBar(); mountCanvas(); drawInspector(); };

  // Tableau des jobs repliable (choix mémorisé) : masqué, le canevas prend toute la hauteur disponible.
  const jobsToggle = h('button', { type: 'button', class: 'btn btn-small', id: 'wf-jobs-toggle', 'aria-controls': 'wf-jobs-body' });
  const jobsSection = h('section', { id: 'wf-jobs', class: 'wf-jobs', 'aria-labelledby': 'wf-jobs-title' },
    h('div', { class: 'wf-jobs-head' }, h('h2', { id: 'wf-jobs-title' }, 'Jobs'), jobsToggle), h('div', { id: 'wf-jobs-body' }, runsHost));
  function setJobsShown(on) {
    jobsShown = on;
    localStorage.setItem(JOBS_KEY, on ? '1' : '0');
    jobsToggle.setAttribute('aria-expanded', String(on));
    replace(jobsToggle, icon('chevron'), on ? 'Masquer les jobs' : 'Afficher les jobs');
    document.getElementById('wf-jobs-body')?.toggleAttribute('hidden', !on);
    main.classList.toggle('wf-jobs-hidden', !on);
    if (on) loadRuns().catch(() => {});
    requestAnimationFrame(() => canvas?.fit());
  }
  jobsToggle.addEventListener('click', () => setJobsShown(!jobsShown));
  signal.addEventListener('abort', () => main.classList.remove('wf-jobs-hidden'));
  // Raccourcis (sauf pendant une saisie ou une fenêtre ouverte) : E replie / déplie le panneau de gauche (workflows,
  // briques en modification), D celui de droite (À propos, détails de la brique).
  document.addEventListener('keydown', (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
    const key = e.key.toLowerCase() === 'e' ? 'side' : e.key.toLowerCase() === 'd' ? 'inspector' : null;
    if (!key || document.querySelector('dialog[open]')) return;
    const el = document.activeElement;
    if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
    e.preventDefault();
    setFolded(key, !folded.has(key));
    announce(document.getElementById(key === 'side' ? 'wf-side-body' : 'wf-inspector-body')?.hidden
      ? (key === 'side' ? 'Panneau de gauche replié.' : 'Panneau de détails replié.')
      : (key === 'side' ? 'Panneau de gauche déplié.' : 'Panneau de détails déplié.'));
  }, { signal });   // autres pages : hauteur normale

  replace(main,
    pageHeader('Workflows', manage ? h('div', { class: 'actions' }, importInput,
      h('button', { type: 'button', class: 'btn', id: 'wf-import', title: 'Ouvrir un workflow exporté en JSON',
        onclick: () => { if (!editing) importInput.click(); } }, icon('upload'), 'Importer'),
      h('button', { type: 'button', class: 'btn btn-primary', id: 'wf-new', onclick: () => { if (!editing) startEditing(); } },
        icon('flow'), 'Nouveau workflow')) : null),
    msg, approvalsHost,
    shell = h('div', { class: 'wf-shell' }, sidePanel, h('section', { class: 'wf-stage card', 'aria-label': 'Canevas' }, stageBar, stageBody), inspectorPanel),
    jobsSection);
  setJobsShown(jobsShown);
  ['side', 'inspector'].forEach((k) => setFolded(k, folded.has(k), false));
  drawAll();
  // Longue liste : le workflow repris est visible d'emblée (seule la liste défile, pas la page).
  const shownItem = document.getElementById(`wf-item-${selectedId}`), sideBox = shownItem?.closest('.wf-side');
  if (sideBox) {
    const item = shownItem.getBoundingClientRect(), box = sideBox.getBoundingClientRect();
    if (item.bottom > box.bottom) sideBox.scrollTop += item.top - box.top - (box.height - item.height) / 2;
  }
  try {
    await Promise.all([loadRuns(), loadLive(), loadApprovals()]);
  } catch (err) {
    if (err.name === 'AbortError') return null;
    formMessage(msg, 'error', err.message);
  }
  return startPolling(refresh, { every: REFRESH_MS, signal, onGone: workflowGone });
}
