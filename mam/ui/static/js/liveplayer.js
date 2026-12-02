// Lecteur du proxy en cours de création (HLS à segments fMP4 H.264/AAC servi par l'API).
// Sans dépendance : Media Source Extensions (ManagedMediaSource sur Safari iOS ≥ 17.1), segments
// chargés avec le jeton média. Pendant la réception, la lecture démarre près du direct (retard de
// quelques secondes) ; la liste est relue toutes les 2 s. Mémoire bornée : au plus ~30 s chargées en
// avance, ce qui est loin derrière la position de lecture est retiré.
// Les fonctions pures (parsePlaylist, segmentAt, startIndex) sont testées sous Node.

export const LIVE_TYPE = 'video/mp4; codecs="avc1.640028,mp4a.40.2"';
const AHEAD_SECONDS = 30;
const KEEP_BEHIND_SECONDS = 60;
const POLL_MS = 2000;
export const FIRST_WAIT_MS = 60000;   // attente maximale des premiers segments

/** Liste HLS → { init, segments: [{ uri, duration, start }], ended, total }. URI résolues par l'appelant. */
export function parsePlaylist(text) {
  const out = { init: null, segments: [], ended: false, total: 0 };
  let duration = null;
  for (const raw of String(text).split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith('#EXT-X-MAP:')) {
      const m = /URI="([^"]+)"/.exec(line);
      if (m) out.init = m[1];
    } else if (line.startsWith('#EXTINF:')) {
      duration = parseFloat(line.slice(8));
    } else if (line === '#EXT-X-ENDLIST') {
      out.ended = true;
    } else if (!line.startsWith('#') && Number.isFinite(duration) && duration > 0) {
      out.segments.push({ uri: line, duration, start: out.total });
      out.total += duration;
      duration = null;
    }
  }
  return out;
}

/** Index du segment contenant l'instant `t` (secondes depuis le début de la liste). */
export function segmentAt(segments, t) {
  if (!segments.length) return 0;
  for (let i = segments.length - 1; i >= 0; i -= 1) if (t >= segments[i].start) return i;
  return 0;
}

/** Premier segment chargé : près du direct pendant la réception (≈ 3 segments de retard), sinon le début. */
export function startIndex(playlist, { atLiveEdge = true } = {}) {
  if (!atLiveEdge || playlist.ended) return 0;
  return Math.max(0, playlist.segments.length - 3);
}

/** API Media Source disponible dans ce navigateur pour ce format, ou null (lecture impossible). */
export function mediaSourceFor(win = globalThis, type = LIVE_TYPE) {
  const MS = win.ManagedMediaSource || win.MediaSource;
  if (!MS || typeof MS.isTypeSupported !== 'function' || !MS.isTypeSupported(type)) return null;
  return { MS, managed: Boolean(win.ManagedMediaSource && MS === win.ManagedMediaSource) };
}

/**
 * Lit le proxy en direct dans `video`. `playlistUrl` : URL de la liste (avec le jeton média).
 * `onStatus({ state, latency, segments, message })` : state = loading | live | ended | replaced | waiting | error | unsupported.
 * Renvoie { destroy(), goLive() }.
 */
export function createLivePlayer({ video, playlistUrl, onStatus = () => {}, atLiveEdge = true, fetchImpl = globalThis.fetch.bind(globalThis),
  type = LIVE_TYPE, pollMs = POLL_MS, firstWaitMs = FIRST_WAIT_MS }) {
  const support = mediaSourceFor(globalThis, type);         // type : vidéo + audio (proxy en direct) ou vidéo seule (MXL)
  const abort = new AbortController();
  let stopped = false;
  let timer = null;
  if (!support) {
    onStatus({ state: 'unsupported', message: 'Ce navigateur ne sait pas lire le proxy en direct (Media Source Extensions H.264 absentes).' });
    return { destroy() {}, goLive() {} };
  }
  const ms = new support.MS();
  if (support.managed) video.disableRemotePlayback = true;   // exigé par ManagedMediaSource (Safari)
  const objectUrl = URL.createObjectURL(ms);
  video.src = objectUrl;

  let sb = null;
  let playlist = { init: null, segments: [], ended: false, total: 0 };
  let next = 0;              // prochain segment à charger
  let base = null;           // décalage entre temps de la liste et temps du média (horodatage du flux)
  let ops = Promise.resolve();
  const resolve = (uri) => new URL(uri, new URL(playlistUrl, location.href)).href;
  const run = (fn) => { ops = ops.then(fn, fn); return ops; };
  const waitUpdate = () => new Promise((ok, ko) => {
    if (!sb.updating) { ok(); return; }
    const done = () => { sb.removeEventListener('updateend', done); sb.removeEventListener('error', fail); ok(); };
    const fail = () => { sb.removeEventListener('updateend', done); sb.removeEventListener('error', fail); ko(new Error('segment refusé par le lecteur')); };
    sb.addEventListener('updateend', done);
    sb.addEventListener('error', fail);
  });
  const fetchOk = async (url, kind) => {
    const r = await fetchImpl(url, { signal: abort.signal, cache: 'no-store' });
    if (!r.ok) throw Object.assign(new Error(r.status === 404 ? 'proxy en direct non disponible' : `erreur ${r.status}`), { status: r.status });
    return kind === 'text' ? r.text() : r.arrayBuffer();
  };
  const append = async (data) => { await waitUpdate(); sb.appendBuffer(data); await waitUpdate(); };
  const bufferedEnd = () => (video.buffered.length ? video.buffered.end(video.buffered.length - 1) : 0);
  const latency = () => (base === null ? null : Math.max(0, base + playlist.total - video.currentTime));
  const report = () => {
    if (stopped) return;
    const state = playlist.ended ? 'ended' : 'live';
    onStatus({ state, latency: playlist.ended ? null : latency(), segments: playlist.segments.length });
  };

  async function evict() {
    const keepFrom = video.currentTime - KEEP_BEHIND_SECONDS;
    if (video.buffered.length && video.buffered.start(0) < keepFrom - 5) {
      await waitUpdate();
      sb.remove(0, keepFrom);
      await waitUpdate();
    }
  }

  async function pump() {
    while (!stopped && next < playlist.segments.length && bufferedEnd() - video.currentTime < AHEAD_SECONDS) {
      const seg = playlist.segments[next];
      const data = await fetchOk(resolve(seg.uri), 'bytes');
      try {
        await append(data);
      } catch (err) {
        if (err.name !== 'QuotaExceededError') throw err;
        await evict();
        await append(data);
      }
      if (base === null && video.buffered.length) {
        base = video.buffered.start(0) - seg.start;
        if (video.currentTime < video.buffered.start(0)) video.currentTime = video.buffered.start(0);
      }
      next += 1;
      await evict();
    }
    if (playlist.ended && next >= playlist.segments.length && ms.readyState === 'open') {
      await waitUpdate();
      if (base !== null) ms.duration = base + playlist.total;
      ms.endOfStream();
    }
  }

  async function refresh(first = false) {
    const text = await fetchOk(playlistUrl, 'text');
    const fresh = parsePlaylist(text);
    if (first) {
      if (!fresh.init || !fresh.segments.length) throw new Error('aucun segment publié pour l’instant');
      await append(await fetchOk(resolve(fresh.init), 'bytes'));
      next = startIndex(fresh, { atLiveEdge });
    }
    playlist = fresh;
    await pump();
    report();
  }

  let replaced = false;
  function loop() {
    if (stopped) return;
    run(() => refresh()).catch((err) => {
      if (stopped || err.name === 'AbortError') return;
      if (err.status === 404 && base !== null) {   // segments retirés : le proxy définitif a pris le relais
        replaced = true;
        onStatus({ state: 'replaced' });
        return;
      }
      onStatus({ state: 'waiting', message: err.message });
    }).finally(() => {
      if (stopped || replaced) return;
      if (!playlist.ended) timer = setTimeout(loop, pollMs); else watchEnded();
    });
  }
  // Après la fin de la liste : seuls les segments autour de la position de lecture sont chargés.
  function watchEnded() {
    if (stopped || ms.readyState !== 'open') return;
    run(() => pump()).finally(() => { if (!stopped) timer = setTimeout(watchEnded, pollMs); });
  }

  video.addEventListener('seeking', () => {
    if (stopped || base === null) return;
    const t = video.currentTime;
    for (let i = 0; i < video.buffered.length; i += 1) if (t >= video.buffered.start(i) && t <= video.buffered.end(i)) return;
    run(async () => {                // position hors de ce qui est chargé : on recharge à partir de là
      if (ms.readyState !== 'open') return;
      await waitUpdate();
      sb.abort();
      if (video.buffered.length) { sb.remove(0, Infinity); await waitUpdate(); }
      next = segmentAt(playlist.segments, t - base);
      await pump();
    }).catch(() => {});
  });
  video.addEventListener('timeupdate', () => { if (!stopped) { report(); run(() => pump()).catch(() => {}); } });

  ms.addEventListener('sourceopen', () => {
    if (stopped || sb) return;
    try {
      sb = ms.addSourceBuffer(type);
      sb.mode = 'segments';
    } catch (err) {
      onStatus({ state: 'unsupported', message: `Lecture impossible dans ce navigateur : ${err.message}` });
      return;
    }
    onStatus({ state: 'loading' });
    // Premiers segments : relus toutes les 2 s jusqu'à leur arrivée (une lecture à la demande met quelques secondes
    // à les produire) ; abandon seulement après FIRST_WAIT_MS. Auparavant, deux essais seulement : le lecteur
    // restait « en attente » pour toujours quand les segments arrivaient après 2 s.
    const since = Date.now();
    const first = () => run(() => refresh(true)).then(() => {
      video.play?.().catch(() => {});            // lecture automatique refusée : l'utilisateur lance la lecture
      loop();
    }, (err) => {
      if (stopped || err.name === 'AbortError') return;
      if (Date.now() - since >= firstWaitMs) {
        onStatus({ state: 'error', message: `aucune image reçue après ${Math.round(firstWaitMs / 1000)} s (${err.message})` });
        return;
      }
      onStatus({ state: err.status && err.status !== 404 ? 'error' : 'waiting', message: err.message });
      timer = setTimeout(() => { if (!stopped) first(); }, pollMs);
    });
    first();
  }, { once: true });

  return {
    goLive() {
      if (base === null || playlist.ended) return;
      video.currentTime = Math.max(base, base + playlist.total - 4);
    },
    destroy() {
      stopped = true;
      clearTimeout(timer);
      abort.abort();
      try { video.removeAttribute('src'); video.load(); } catch { /* lecteur déjà détaché */ }
      URL.revokeObjectURL(objectUrl);
    },
  };
}
