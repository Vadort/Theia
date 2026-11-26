// Thème d'affichage : « sombre » (défaut, adapté à la régie et au travail sur l'image), « clair » ou
// « auto » (préférence du système). Choix mémorisé dans le navigateur (préférence personnelle, sans enjeu).
const KEY = 'mam.theme';
export const THEMES = [['dark', 'Sombre'], ['light', 'Clair'], ['auto', 'Auto']];

/** Thème effectif : dark | light. Fonction pure (testée). */
export function resolveTheme(pref, prefersLight = false) {
  if (pref === 'light' || pref === 'dark') return pref;
  if (pref === 'auto') return prefersLight ? 'light' : 'dark';
  return 'dark';
}

export function storedTheme() {
  try { return localStorage.getItem(KEY) || 'dark'; } catch { return 'dark'; }
}

export function applyTheme(pref = storedTheme()) {
  const light = typeof matchMedia === 'function' && matchMedia('(prefers-color-scheme: light)').matches;
  document.documentElement.dataset.theme = resolveTheme(pref, light);
  document.documentElement.dataset.themePref = pref;
}

export function setTheme(pref) {
  try { localStorage.setItem(KEY, pref); } catch { /* stockage indisponible : thème pour cette page seulement */ }
  applyTheme(pref);
}
