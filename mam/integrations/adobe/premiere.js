/* Premiere Pro : import, remplacement des proxys par les masters, export. `ppro` est reçu en paramètre (testé avec un Premiere simulé). */
const { Stop, audioWarning, fetchMasters, join, mkdirs, safeName, samePath, settled, sourceOf, upload } = require('./core.js');

async function clipOf(ppro, item) { try { return ppro.ClipProjectItem.cast(item); } catch { return null; } }

/** Tous les plans de la séquence, séquences imbriquées comprises. */
async function timeline(ppro, sequence, seen = new Set()) {
  const id = String(sequence.guid);
  if (seen.has(id)) return [];
  seen.add(id);
  const out = [];
  for (const kind of ['Video', 'Audio']) {
    const count = await sequence[`get${kind}TrackCount`]();
    for (let t = 0; t < count; t += 1) {
      const track = await sequence[`get${kind}Track`](t);
      for (const plan of await track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false)) {
        const item = await plan.getProjectItem();
        const clip = item && await clipOf(ppro, item);
        if (!clip) continue;
        if (await clip.isSequence()) {
          const nested = await clip.getSequence();
          if (nested) out.push(...await timeline(ppro, nested, seen));
          continue;
        }
        out.push({ plan, clip, itemId: ppro.ProjectItem.cast(clip).getId(), name: clip.name, sequence: id, where: `${kind}${t}` });
      }
    }
  }
  return out;
}

const seconds = async (promise) => (await promise).seconds;
async function position({ plan }) {
  return { start: await seconds(plan.getStartTime()), end: await seconds(plan.getEndTime()), in: await seconds(plan.getInPoint()), out: await seconds(plan.getOutPoint()) };
}
async function frameRate(clip) { try { return (await clip.getFootageInterpretation()).getFrameRate(); } catch { return 0; } }

/** Remplace dans le projet les proxys de la séquence par leurs masters. Tout est vérifié plan par plan ; au premier écart, les proxys sont
    remis partout et l'opération s'arrête avec la raison. Rend les médias remplacés. */
async function useMasters({ ppro, theia, fs, root, sequence, say = () => {} }) {
  const plans = await timeline(ppro, sequence);
  const items = new Map();
  for (const p of plans) {
    if (items.has(p.itemId)) continue;
    const path = await p.clip.getMediaFilePath();
    const source = sourceOf(path);
    if (source) items.set(p.itemId, { clip: p.clip, name: p.name, path, ...source });
  }
  if (!items.size) return [];

  // 1. Tout vérifier et tout télécharger avant de toucher au projet.
  const assets = await fetchMasters({ theia, fs, root, items: [...items.values()], say });

  // 2. Remplacer, puis comparer chaque plan à ce qu'il était.
  say('Remplacement des proxys', null);
  const before = [];
  for (const p of plans) before.push(await position(p));
  for (const it of items.values()) it.rate = await frameRate(it.clip);
  const swapped = [];
  try {
    for (const it of items.values()) {
      const asset = assets.get(it.id);
      if (!await it.clip.canChangeMediaPath()) throw new Stop(`Premiere ne permet pas de changer le fichier de « ${it.name} ».`);
      swapped.push(it);
      if (!await it.clip.changeMediaFilePath(asset.local, false)) throw new Stop(`Premiere refuse le master de « ${it.name} » : pistes son ou format différents du proxy.`);
      if (await it.clip.isOffline() || !samePath(await it.clip.getMediaFilePath(), asset.local)) throw new Stop(`Le master de « ${it.name} » n’a pas été relié.`);
      const rate = await frameRate(it.clip);
      if (it.rate && Math.abs(rate - it.rate) > 0.01) throw new Stop(`La cadence de « ${it.name} » diffère : proxy ${it.rate} i/s, master ${rate} i/s.`);
    }
    const after = await timeline(ppro, sequence);
    if (after.length !== plans.length) throw new Stop('Le nombre de plans a changé après le remplacement.');
    for (let i = 0; i < after.length; i += 1) {
      const now = await position(after[i]);
      const tolerance = 0.5 / ((items.get(plans[i].itemId) || {}).rate || 25);
      const moved = Object.keys(now).find((k) => Math.abs(now[k] - before[i][k]) > tolerance);
      if (moved) throw new Stop(`« ${plans[i].name} » s’est décalé après le remplacement (timecode ou durée différents).`);
    }
  } catch (err) {
    const stuck = [];
    for (const it of swapped.reverse()) { try { if (!await it.clip.changeMediaFilePath(it.path, true)) stuck.push(it.name); } catch { stuck.push(it.name); } }
    if (stuck.length) err.message += ` Proxy à relier à la main : ${stuck.join(', ')}.`;
    throw err;
  }
  return [...assets.values()];
}

/** Éléments du projet qui lisent ce fichier, dans tous les chutiers. */
async function itemsOf(ppro, folder, path) {
  const out = [];
  for (const item of await folder.getItems()) {
    let sub = null;
    try { sub = ppro.FolderItem.cast(item); } catch { /* pas un chutier */ }
    if (sub && sub.getItems) { out.push(...await itemsOf(ppro, sub, path)); continue; }
    const clip = await clipOf(ppro, item);
    if (clip && !await clip.isSequence() && samePath(await clip.getMediaFilePath(), path)) out.push(clip);
  }
  return out;
}

/** Importe un fichier et règle l'élément : à la taille de la séquence (le proxy est plus petit que le master), points du subclip. */
async function importFile(ppro, project, path, clip) {
  if (!await project.importFiles([path], true, await project.getInsertionBin(), false)) throw new Error('Premiere n’a pas importé le fichier.');
  const items = await itemsOf(ppro, await project.getRootItem(), path);
  if (!items.length) throw new Error('Premiere n’a pas importé le fichier.');
  const at = (s) => ppro.TickTime.createWithSeconds(s);
  project.lockedAccess(() => project.executeTransaction((t) => {
    for (const it of items) {
      t.addAction(it.createSetScaleToFrameSizeAction());
      if (clip) t.addAction(it.createSetInOutPointsAction(at(clip.tc_in), at(clip.tc_out)));
    }
  }, 'Theia'));
}

/** « Renvoyer » : masters à la place des proxys, export avec le préréglage choisi, envoi du montage dans Theia. */
async function sendBack({ ppro, theia, fs, root, sequence, preset, title, folder, stamp, say = () => {}, timing }) {
  const masters = await useMasters({ ppro, theia, fs, root, sequence, say });
  say('Export par Premiere', null);
  const ext = String(await ppro.EncoderManager.getExportFileExtension(sequence, preset) || '').replace(/^\./, '');
  if (!ext) throw new Stop('Préréglage d’export illisible : choisissez-en un autre.');
  const dir = join(root, 'exports');
  await mkdirs(fs, dir);
  const file = join(dir, `${safeName(title)}_${stamp}.${ext}`);
  const ok = await ppro.EncoderManager.getManager().exportSequence(sequence, ppro.Constants.ExportType.IMMEDIATELY, file, preset, true);
  if (!ok) throw new Error('Premiere n’a pas exporté la séquence');
  await settled(fs, file, timing);
  const asset = await upload(theia, fs, file, { title, folder, filename: `${safeName(title)}.${ext}` }, (p) => say('Envoi dans Theia', p));
  return { asset, masters: masters.length, file };
}

async function project(ppro) {
  const p = await ppro.Project.getActiveProject();
  if (!p) throw new Stop('Ouvrez d’abord un projet.');
  return p;
}

/** Ce que l'écran (main.js) attend d'un logiciel. */
const host = {
  app: 'Premiere', module: 'premierepro', preset: 'file',
  async work(ppro) {
    const s = await (await project(ppro)).getActiveSequence();
    if (!s) throw new Stop('Ouvrez d’abord une séquence.');
    return s;
  },
  async bring(ppro, { path, clip, asset, kind }) {
    await importFile(ppro, await project(ppro), path, clip);
    return kind === 'proxy' && audioWarning(asset)
      ? 'Le proxy n’a que la première piste son, en stéréo, et ce master en a davantage : Premiere refusera sans doute le remplacement. Importez plutôt le master.' : null;
  },
  useMasters: ({ native, work, ...rest }) => useMasters({ ppro: native, sequence: work, ...rest }),
  sendBack: ({ native, work, ...rest }) => sendBack({ ppro: native, sequence: work, ...rest }),
};

module.exports = { host, importFile, sendBack, timeline, useMasters };
