// Relance de la création du proxy ou de la vignette d'un asset, depuis le menu contextuel (clic droit,
// touche Menu ou Maj+F10) des listes de médias. Les règles sont revérifiées par l'API
// (POST /assets/{id}/derivatives/{kind}/regenerate) : droit « Modification », anti-doublon, confirmation
// de remplacement ; la limite de 12 transcodages simultanés est appliquée par les workers (file d'attente).
import { confirmDialog, h, menuAnchor, openContextMenu, replace } from './dom.js';
import { statusLabel } from './format.js';
import { can, hasCap } from './perm.js';
import { workflowMenuItem } from './workflow-send.js';

export const REGEN = {
  proxy: { label: 'Relancer la création du proxy', name: 'proxy vidéo', the: 'le proxy vidéo', The: 'Le proxy vidéo',
    ready: 'prêt', existing: 'un proxy vidéo prêt', replaced: 'remplacé', accepts: ['video'], none: 'Pas de proxy pour ce type de média (vidéos uniquement).' },
  thumbnail: { label: 'Relancer la création de la vignette', name: 'vignette', the: 'la vignette', The: 'La vignette',
    ready: 'prête', existing: 'une vignette prête', replaced: 'remplacée', accepts: ['video', 'image'], none: 'Pas de vignette pour ce type de média.' },
};

const FOLLOW_MS = 2000;
const FOLLOW_MAX = 30 * 60 * 1000;

/** Famille du média d'après son type MIME (MXF : conteneur vidéo au type application/mxf). */
export const mediaKind = (mime) => (mime === 'application/mxf' ? 'video' : (mime || '').split('/')[0]);

/** État de l'action dans le menu, d'après la ligne de résultat et les droits du dossier (sans requête). */
export function regenAvailability(asset, folder, kind, me = null) {
  if (!can(folder && folder.rights, 'edit')) return { disabled: true, hint: 'Droit « Modification » requis sur le dossier.' };
  if (me && !hasCap(me, 'jobs.retry')) return { disabled: true, hint: 'Droit « Relancer les traitements » requis.' };
  if (!REGEN[kind].accepts.includes(mediaKind(asset.mime_type))) return { disabled: true, hint: REGEN[kind].none };
  if (asset.status !== 'indexed') return { disabled: true, hint: 'L’indexation du média doit d’abord réussir.' };
  return { disabled: false, hint: null };
}

/** Étape suivante d'après le dérivé actuel : lancer, confirmer un remplacement, ou rien (déjà en cours). */
export function regenPlan(deriv) {
  if (deriv && (deriv.status === 'pending' || deriv.status === 'processing')) return 'busy';
  if (deriv && deriv.status === 'ready') return 'confirm';
  return 'launch';
}

/** Texte d'état d'un job suivi après son lancement. */
export function jobStatusText(job, title) {
  const r = REGEN[job.kind];
  const head = `${r.The} de « ${title} »`;
  if (job.status === 'ready') return `${head} est ${r.ready}.`;
  if (job.status === 'failed') return `${head} : échec${job.error ? ` — ${job.error}` : ''}.`;
  if (job.status === 'processing') return `${head} : en cours${job.progress != null ? ` (${job.progress} %)` : ''}…`;
  return `${head} : en attente d’un emplacement de transcodage (tous les emplacements sont occupés)…`;
}

function message(host, kind, text, asset) {
  const p = h('p', { class: `form-msg form-msg-${kind === 'info' ? 'ok' : kind}`, role: kind === 'error' ? 'alert' : 'status' }, text,
    asset ? [' ', h('a', { href: `#/jobs?asset=${asset.id}` }, 'Voir dans Jobs'), ' · ', h('a', { href: `#/assets/${asset.id}` }, 'Ouvrir la fiche')] : null);
  replace(host, p);
  return p;
}

/** Suit le job (statut, avancement, erreur) tant que le message reste affiché. */
async function follow(api, host, asset, job) {
  const started = Date.now();
  let last = job;
  let shown = message(host, 'ok', jobStatusText(job, asset.title), asset);
  while (Date.now() - started < FOLLOW_MAX && host.contains(shown) && shown.isConnected) {
    await new Promise((resolve) => { setTimeout(resolve, FOLLOW_MS); });
    if (!shown.isConnected) return last;
    try {
      const data = await api.jobs({ asset_id: asset.id, kind: job.kind, limit: 1 });
      if (data.items[0]) last = data.items[0];
    } catch { continue; }  // réseau momentané : on réessaie au prochain tour
    shown = message(host, last.status === 'failed' ? 'error' : 'ok', jobStatusText(last, asset.title), asset);
    if (last.status === 'ready' || last.status === 'failed') return last;
  }
  return last;
}

/**
 * Parcours complet : lecture de l'état actuel, refus si un job équivalent est en cours, confirmation si le
 * dérivé existe déjà, lancement, puis suivi du statut dans `host`. Renvoie le job final (ou null).
 */
export async function regenerate({ api, asset, kind, host }) {
  const r = REGEN[kind];
  let detail;
  try { detail = await api.asset(asset.id); } catch (err) {
    message(host, 'error', `Impossible de vérifier l’état de « ${asset.title} » : ${err.message}`);
    return null;
  }
  const deriv = (detail.derivatives || []).find((d) => d.kind === kind);
  const plan = regenPlan(deriv);
  if (plan === 'busy') {
    message(host, 'info', `${r.The} de « ${asset.title} » est déjà ${statusLabel(deriv.status).toLowerCase()} : aucun nouveau job lancé.`, asset);
    return null;
  }
  if (plan === 'confirm') {
    const ok = await confirmDialog({
      title: `Remplacer ${r.the} ?`,
      message: `« ${asset.title} » a déjà ${r.existing}.`,
      consequences: [`Le fichier actuel sera ${r.replaced} par une nouvelle version.`,
        `${r.The} restera indisponible jusqu’à la fin du nouveau job.`,
        'Le job attend son tour si tous les emplacements de transcodage sont occupés.'],
      confirmLabel: 'Remplacer', danger: true });
    if (!ok) { message(host, 'info', 'Relance annulée : rien n’a été modifié.'); return null; }
  }
  let job;
  try { job = await api.regenerateDerivative(asset.id, kind, plan === 'confirm'); } catch (err) {
    message(host, 'error', `${r.label} impossible : ${err.message}`, asset);
    return null;
  }
  return follow(api, host, asset, job);
}

/** Entrées du menu contextuel d'un asset. */
export function assetMenuItems({ api, asset, folder, host, navigate, me = null }) {
  const item = (kind) => {
    const a = regenAvailability(asset, folder, kind, me);
    return { label: REGEN[kind].label, disabled: a.disabled, hint: a.hint, action: () => regenerate({ api, asset, kind, host }) };
  };
  return [
    { label: 'Ouvrir la fiche', action: () => navigate(`/assets/${asset.id}`) },
    item('proxy'),
    item('thumbnail'),
    workflowMenuItem({ api, asset, host, me }),
    { label: 'Voir les jobs de ce média', action: () => navigate('/jobs', { asset: asset.id }) },
  ].filter(Boolean);
}

/** Branche le menu sur un élément d'asset : clic droit, touche Menu ou Maj+F10. */
export function attachAssetMenu(el, getItems, asset) {
  const open = (x, y) => openContextMenu({ x, y, returnFocus: el, label: `Actions pour « ${asset.title} »`, items: getItems() });
  el.addEventListener('contextmenu', (e) => { e.preventDefault(); open(e.clientX, e.clientY); });
  el.addEventListener('keydown', (e) => {
    if (e.target !== el) return;
    if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) {
      e.preventDefault();
      const { x, y } = menuAnchor(el);
      open(x, y);
    }
  });
}
