// Actualisation automatique d'une vue. Deux règles, pour qu'un onglet oublié ne sollicite pas le serveur pour rien :
// un élément disparu (404, 410) n'est plus redemandé ; après une erreur, les essais s'espacent jusqu'à 30 s.
export const MAX_DELAY_MS = 30000;

/** L'élément suivi n'existe plus (ou n'est plus accessible) : le redemander ne sert à rien. */
export const isGone = (err) => err?.status === 404 || err?.status === 410;

/** Délai avant le prochain essai : normal après une réussite, doublé à chaque erreur de suite. */
export const retryDelay = (every, failures, max = MAX_DELAY_MS) => Math.max(every, Math.min(every * 2 ** Math.min(failures, 16), max));

/**
 * Appelle `run` tous les `every` ms (jamais deux appels en même temps ; rien quand l'onglet est masqué).
 * `onGone` : appelé quand l'élément suivi a disparu ; il choisit autre chose à suivre, ou renvoie `false` pour arrêter.
 * Sans `onGone`, le suivi s'arrête. Renvoie la fonction d'arrêt.
 */
export function startPolling(run, { every, signal, onGone = () => false, hidden = () => document.hidden,
  later = setTimeout, cancel = clearTimeout }) {
  let timer = null;
  let failures = 0;
  let stopped = false;
  const stop = () => { stopped = true; cancel(timer); };
  const plan = () => { if (!stopped && !signal?.aborted) timer = later(tick, retryDelay(every, failures)); };
  async function tick() {
    if (stopped || signal?.aborted) return;
    if (!hidden()) {
      try {
        await run();
        failures = 0;
      } catch (err) {
        if (stopped || signal?.aborted) return;
        failures += 1;
        if (isGone(err)) {
          try { if (await onGone(err) === false) { stop(); return; } failures = 0; } catch { /* nouvel essai, plus tard */ }
        }
      }
    }
    plan();
  }
  signal?.addEventListener('abort', stop, { once: true });
  plan();
  return stop;
}
