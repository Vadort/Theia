// Premiere simulé : les seules fonctions de l'API UXP que le panneau appelle, sur un projet en mémoire. Un « média » est un fichier JSON
// {rate, duration, start, channels} suivi d'octets quelconques ; Premiere en lit la première ligne.
import fsp from 'node:fs/promises';

export const fs = {
  lstat: (p) => fsp.lstat(p), mkdir: (p, o) => fsp.mkdir(p, o), rename: (a, b) => fsp.rename(a, b), unlink: (p) => fsp.unlink(p),
  handles: new Map(),
  async open(p, flag) { const h = await fsp.open(p, flag); this.handles.set(h.fd, h); return h.fd; },
  async close(fd) { await this.handles.get(fd).close(); this.handles.delete(fd); },
  async write(fd, buffer, offset, length, position) { return this.handles.get(fd).write(new Uint8Array(buffer), offset, length, position); },
  async read(fd, buffer, offset, length, position) { return this.handles.get(fd).read(new Uint8Array(buffer), offset, length, position); },
};
const T = (s) => ({ seconds: s });
let ids = 0;

export function premiere({ probe, exportTo }) {
  const root = { folder: true, items: [], async getItems() { return this.items; } };
  async function media(path) {
    const info = await probe(path);
    const it = { id: `i${ids += 1}`, name: path.split('/').pop(), path, info, scaled: false, changes: [],
      getId: () => it.id, isSequence: async () => false, getMediaFilePath: async () => it.path, canChangeMediaPath: async () => true, isOffline: async () => false,
      getFootageInterpretation: async () => ({ getFrameRate: () => it.info.rate }),
      changeMediaFilePath: async (p, force) => {
        const next = await probe(p);
        if (!force && next.channels !== it.info.channels) return false;
        it.path = p; it.info = next; it.changes.push(p);
        return true;
      },
      createSetScaleToFrameSizeAction: () => () => { it.scaled = true; }, createSetInOutPointsAction: (a, b) => () => { it.points = [a.seconds, b.seconds]; } };
    return it;
  }
  // Un plan se lit dans la durée du média : un master plus court le raccourcit, un départ de timecode différent le décale.
  const plan = (item, start, a, b) => ({ getProjectItem: async () => item, getStartTime: async () => T(start), getInPoint: async () => T(a + (item.info?.start || 0)),
    getOutPoint: async () => T(Math.min(b, item.info?.duration ?? b) + (item.info?.start || 0)), getEndTime: async () => T(start + Math.min(b, item.info?.duration ?? b) - a) });
  const sequence = (name, video, audio = []) => {
    const seq = { guid: `s${ids += 1}`, name, getVideoTrackCount: async () => video.length, getAudioTrackCount: async () => audio.length,
      getVideoTrack: async (i) => ({ getTrackItems: async () => video[i] }), getAudioTrack: async (i) => ({ getTrackItems: async () => audio[i] }) };
    seq.item = { id: `i${ids += 1}`, name, getId() { return this.id; }, isSequence: async () => true, getSequence: async () => seq };
    return seq;
  };
  const project = { importFiles: async (paths) => { for (const p of paths) root.items.push(await media(p)); return true; }, getInsertionBin: async () => root, getRootItem: async () => root,
    lockedAccess: (f) => f(), executeTransaction: (f) => { f({ addAction: (a) => a() }); return true; } };
  const exports = [];
  const ppro = { Constants: { TrackItemType: { CLIP: 1 }, ExportType: { IMMEDIATELY: 'now' } }, TickTime: { createWithSeconds: T },
    ProjectItem: { cast: (x) => x }, FolderItem: { cast: (x) => (x.folder ? x : null) }, ClipProjectItem: { cast: (x) => (x.folder ? null : x) },
    EncoderManager: { getExportFileExtension: async (s, preset) => (preset ? '.mxf' : ''),
      getManager: () => ({ exportSequence: async (seq, type, file) => { exports.push({ seq, type, file }); await exportTo(seq, file); return true; } }) } };
  return { ppro, project, root, plan, sequence, exports };
}
