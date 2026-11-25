// État partagé de la session (utilisateur, dossiers visibles). Évite les rechargements redondants.
export const state = { me: null, folders: null, search: null };

export async function loadSession(api) {
  const [me, folders] = await Promise.all([api.me(), api.folders()]);
  state.me = me;
  state.folders = folders;
  return state;
}

export async function refreshFolders(api) {
  state.folders = await api.folders();
  return state.folders;
}

export function resetState() { state.me = null; state.folders = null; state.search = null; }

export const folderById = (id) => (state.folders || []).find((f) => f.id === id) || null;
