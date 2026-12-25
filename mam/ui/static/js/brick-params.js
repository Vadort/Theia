// Réglages d'une brique : affichage conditionnel, choix permis, profils. Fonctions pures (testées), communes à l'éditeur de
// workflow et à Paramètres → Profils d'encodage.

/** Paramètre affiché seulement si un autre a l'une des valeurs prévues (`when` : [clé, [valeurs]]). */
export function paramVisible(param, params) {
  const holds = (rule) => !rule || rule[1].map(String).includes(String(params?.[rule[0]]));
  return holds(param.when) && holds(param.when_also);
}

/** Choix proposés selon un autre paramètre (`choices_when` : [clé, {valeur: [choix]}]) ; tous si non prévu. */
export function paramChoices(param, params) {
  const all = Object.entries(param.choices || {});
  if (!param.choices_when) return all;
  const [key, map] = param.choices_when;
  const allowed = map[String(params?.[key] ?? '')];
  if (!allowed) return all;
  const labels = Object.fromEntries(all);
  return allowed.filter((k) => k in labels).map((k) => [k, labels[k]]);          // ordre prévu (PCM 24 bits d'abord…)
}

/**
 * Change un paramètre et garde l'ensemble cohérent : un profil applique ses valeurs (les autres reprennent leur valeur
 * par défaut), modifier un autre réglage repasse le profil en « Personnalisé », et un choix devenu impossible
 * (codec absent du conteneur…) prend le premier choix permis. Renvoie les paramètres modifiés.
 */
export function setParam(brick, params, key, value) {
  const defs = brick?.params || [];
  const next = { ...params, [key]: value };
  const profile = defs.find((p) => p.presets);
  if (profile && key === profile.key) {
    const preset = profile.presets[value];
    if (preset && value !== 'custom') {
      for (const p of defs) if (p.key !== profile.key && p.key !== 'source' && p.default !== undefined && p.type !== 'deposit_storage') next[p.key] = p.default;
      Object.assign(next, preset.values);
    }
  } else if (profile && defs.some((p) => p.key === key && p.key !== 'source') && next[profile.key] !== 'custom') {
    const preset = profile.presets[next[profile.key]];
    if (!preset || preset.values[key] !== value) next[profile.key] = 'custom';
  }
  for (let pass = 0; pass < 3; pass += 1) {                 // conteneur → codec → canaux… : dépendances en chaîne
    for (const p of defs) {
      if (!p.choices_when) continue;
      const allowed = paramChoices(p, next).map(([k]) => k);
      if (allowed.length && !allowed.includes(String(next[p.key] ?? p.default))) next[p.key] = allowed[0];
    }
  }
  return next;
}
