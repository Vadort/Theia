// État partagé de la session (utilisateur, dossiers visibles). Évite les rechargements redondants.
export const state = { me: null, folders: null, search: null, media: null };

export async function loadSession(api) {
  const me = await api.me();
  // Mot de passe à changer ou double authentification à activer : l'API refuse tout le reste (403), inutile de charger les dossiers.
  const folders = me.must_change_password || me.two_factor_required ? [] : await api.folders();
  state.me = me;
  state.folders = folders;
  return state;
}

export async function refreshFolders(api) {
  state.folders = await api.folders();
  return state.folders;
}

export function resetState() { state.me = null; state.folders = null; state.search = null; state.media = null; }

/** Jeton média en cache, renouvelé deux minutes avant son expiration. */
export async function mediaToken(api, now = Date.now()) {
  if (state.media && Date.parse(state.media.expires_at) - now > 120000) return state.media.token;
  state.media = await api.mediaToken();
  return state.media.token;
}

export const folderById = (id) => (state.folders || []).find((f) => f.id === id) || null;
