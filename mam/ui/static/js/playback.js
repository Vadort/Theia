// Position de lecture d'un média : reprise là où la personne s'était arrêtée, puis enregistrée pendant la lecture.
export const SAVE_EVERY_MS = 20000;

/**
 * Suit le lecteur de la fiche (`getVideo` : il peut être recréé). `startAt` : instant demandé par l'accueil, appliqué une
 * seule fois. `save(position)` : toutes les 20 s de lecture, à la pause et en quittant, si la position a changé.
 */
export function followPlayback({ getVideo, startAt = 0, save, every = 1000, now = Date.now,
  repeat = setInterval, cancel = clearInterval }) {
  let start = startAt;
  let saved = null;            // dernière position enregistrée (secondes entières)
  let last = null;             // dernière position vue, gardée si le lecteur disparaît
  let savedAt = now();
  let played = false;
  const flush = () => {
    if (!played || last === null || last === saved) return;
    saved = last;
    savedAt = now();
    save(last);
  };
  const tick = () => {
    const video = getVideo();
    if (!video || !(video.readyState >= 1)) return;
    if (start > 0) { video.currentTime = start; start = 0; }
    if (!video.paused) played = true;
    if (!played) return;
    last = Math.floor(video.currentTime);
    if (video.paused || now() - savedAt >= SAVE_EVERY_MS) flush();
  };
  const timer = repeat(tick, every);
  return { tick, stop: () => { cancel(timer); flush(); } };
}
