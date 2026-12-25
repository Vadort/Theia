// Compteurs des jobs (pastille de navigation) : à part de la page Jobs, qui n'est chargée qu'à son ouverture.
/** Compteurs des jobs et des envois « Send to » réunis (pastille de navigation) ; fonction pure, testée. */
export function mergeCounts(jobs = {}, sends = {}) {
  return { failed: (jobs.failed || 0) + (sends.failed || 0), processing: (jobs.processing || 0) + (sends.processing || 0),
    pending: (jobs.pending || 0) + (sends.pending || 0), ready: (jobs.ready || 0) + (sends.done || 0) };
}

/** Pastille du lien « Jobs » : échecs (prioritaires) sinon jobs en cours. Fonction pure (testée). */
export function jobsBadge(counts) {
  if (!counts) return null;
  if (counts.failed) return { text: String(counts.failed), kind: 'failed', label: `${counts.failed} job${counts.failed > 1 ? 's' : ''} en échec` };
  const busy = (counts.processing || 0) + (counts.pending || 0);
  if (busy) return { text: String(busy), kind: 'busy', label: `${busy} job${busy > 1 ? 's' : ''} en cours ou en attente` };
  return null;
}

/** Pastille du lien « Workflows » : jobs en cours ou en attente (bleu) ; sans aucun, échecs restants (rouge). */
export function workflowsBadge(counts) {
  if (!counts) return null;
  return jobsBadge({ ...counts, failed: 0 }) || jobsBadge(counts);
}
