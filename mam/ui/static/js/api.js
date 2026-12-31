// Accès à l'API de Theia. Aucune dépendance au DOM : testable sous Node.
// Le jeton de session est conservé dans le stockage fourni (sessionStorage dans le navigateur :
// effacé à la fermeture de l'onglet). Il n'est jamais journalisé ni affiché.

const TOKEN_KEY = 'mam.session';

export class ApiError extends Error {
  constructor(kind, status, message, retryAfter = null, fields = null, info = null) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;            // unauthorized | forbidden | not_found | conflict | validation |
    this.status = status;        // too_large | rate_limited | unavailable | network | server
    this.retryAfter = retryAfter;
    this.fields = fields;        // erreurs de validation par champ : { nom_du_champ: message } (ou null)
    this.info = info;            // détail structuré de l'API ({ code, message, suggestion… }) ou null
  }
}

const DEFAULT_MESSAGES = {
  unauthorized: 'Votre session a expiré ou n’est plus valide. Reconnectez-vous.',
  forbidden: 'Accès refusé : vos droits ne permettent pas cette action.',
  not_found: 'Élément introuvable, ou vous n’y avez pas accès.',
  conflict: 'L’action est impossible dans l’état actuel.',
  validation: 'Certaines valeurs sont invalides.',
  too_large: 'Le fichier dépasse la taille maximale autorisée par le serveur.',
  storage_full: 'L’espace des médias est plein : supprimez des médias ou demandez à un administrateur d’augmenter la limite.',
  rate_limited: 'Trop de tentatives. Réessayez plus tard.',
  unavailable: 'Le service est temporairement indisponible. Réessayez dans quelques instants.',
  network: 'Connexion au serveur impossible. Vérifiez votre réseau puis réessayez.',
  server: 'Erreur inattendue du serveur. Réessayez ; si le problème persiste, contactez un administrateur.',
};

export function kindForStatus(status) {
  if (status === 401) return 'unauthorized';
  if (status === 403) return 'forbidden';
  if (status === 404) return 'not_found';
  if (status === 409) return 'conflict';
  if (status === 413) return 'too_large';
  if (status === 507) return 'storage_full';               // MINIO_MAX_SIZE atteint : message du serveur affiché
  if (status === 422 || status === 400) return 'validation';
  if (status === 429) return 'rate_limited';
  if (status === 502 || status === 503 || status === 504) return 'unavailable';
  return 'server';
}

/** Message d'une erreur de validation pydantic, sans le préfixe technique (« Value error, nom invalide »). */
export const validationMsg = (msg) => String(msg ?? '').replace(/^(Value error|Assertion failed), /, '');

/** Message lisible depuis le corps d'erreur FastAPI (`detail` texte ou liste de validation). */
export function messageFromBody(kind, body) {
  const detail = body && body.detail;
  if (typeof detail === 'string' && detail && kind !== 'server') {
    return detail.charAt(0).toUpperCase() + detail.slice(1) + (detail.endsWith('.') ? '' : '.');
  }
  if (detail && typeof detail === 'object' && !Array.isArray(detail) && typeof detail.message === 'string') {
    return messageFromBody(kind, { detail: detail.message });
  }
  if (Array.isArray(detail) && detail.length) {
    const parts = detail.map((d) => {
      const field = Array.isArray(d.loc) ? d.loc.filter((x) => x !== 'body' && x !== 'query').join('.') : '';
      return field ? `${field} : ${validationMsg(d.msg)}` : validationMsg(d.msg);
    });
    return `Valeurs invalides — ${parts.join(' ; ')}.`;
  }
  return DEFAULT_MESSAGES[kind];
}

/** Erreurs FastAPI (detail = [{loc, msg}]) rangées par champ : dernier élément de `loc`. */
export function fieldErrors(body) {
  const detail = body && body.detail;
  if (!Array.isArray(detail)) return null;
  const out = {};
  for (const d of detail) {
    const name = Array.isArray(d.loc) ? d.loc[d.loc.length - 1] : null;
    if (typeof name === 'string' && !(name in out)) out[name] = validationMsg(d.msg);
  }
  return Object.keys(out).length ? out : null;
}

/** URL de téléchargement d'une pièce jointe (rapport…) avec le jeton média. */
export function attachmentUrl(id, token, base = '') {
  return `${base}/attachments/${encodeURIComponent(id)}/download?access=${encodeURIComponent(token)}`;
}

/** URL d'un fichier média (thumbnail | proxy | original) avec le jeton média, pour <img>, <video> et les liens. */
export function mediaUrl(assetId, kind, token, base = '') {
  return `${base}/assets/${encodeURIComponent(assetId)}/${kind}?access=${encodeURIComponent(token)}`;
}

/** Image d'un logo (Paramètres → Logos) ; `version` change quand elle est remplacée. */
export function logoUrl(id, token, version = '') {
  return `/settings/logos/${encodeURIComponent(id)}/image?access=${encodeURIComponent(token)}&v=${encodeURIComponent(version)}`;
}

export function createApi({ base = '', storage = null, fetchImpl = globalThis.fetch.bind(globalThis),
                            onUnauthorized = () => {} } = {}) {
  let memoryToken = null;
  const getToken = () => (storage ? storage.getItem(TOKEN_KEY) : memoryToken);
  const setToken = (t) => { if (storage) storage.setItem(TOKEN_KEY, t); else memoryToken = t; };
  const clearToken = () => { if (storage) storage.removeItem(TOKEN_KEY); else memoryToken = null; };

  function url(path, query) {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(query || {})) {
      if (Array.isArray(v)) v.filter((x) => x !== undefined && x !== null && x !== '').forEach((x) => params.append(k, String(x)));
      else if (v !== undefined && v !== null && v !== '') params.set(k, String(v));
    }
    const qs = params.toString();
    return `${base}${path}${qs ? `?${qs}` : ''}`;
  }

  async function toError(res, path, usedToken) {
    let body = null;
    try { body = await res.json(); } catch { /* corps non JSON */ }
    const kind = kindForStatus(res.status);
    const retryAfter = Number(res.headers.get('Retry-After')) || null;
    if (kind === 'unauthorized' && !['/auth/login', '/auth/oidc/session'].includes(path)) {
      // Une réponse tardive portant un ancien jeton ne doit pas effacer la session ouverte depuis.
      if (usedToken && usedToken === getToken()) { clearToken(); onUnauthorized(); }
      return new ApiError(kind, res.status, DEFAULT_MESSAGES.unauthorized);
    }
    let message = messageFromBody(kind, body);
    if (kind === 'rate_limited' && retryAfter) {
      message = `Trop de tentatives. Réessayez dans ${Math.ceil(retryAfter / 60)} min.`;
    }
    const info = body && body.detail && typeof body.detail === 'object' && !Array.isArray(body.detail) ? body.detail : null;
    const err = new ApiError(kind, res.status, message, retryAfter, fieldErrors(body), info);
    if (body && Array.isArray(body.detail)) err.detail = body.detail;   // emplacements complets (ex. briques d'un workflow)
    return err;
  }

  async function request(method, path, { query, json, form, signal, raw = false } = {}) {
    const headers = { Accept: 'application/json' };
    const token = getToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    let body;
    if (json !== undefined) { headers['Content-Type'] = 'application/json'; body = JSON.stringify(json); }
    if (form !== undefined) body = form;
    let res;
    try {
      res = await fetchImpl(url(path, query), { method, headers, body, signal, credentials: 'same-origin' });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      throw new ApiError('network', 0, DEFAULT_MESSAGES.network);
    }
    if (!res.ok) throw await toError(res, path, token);
    if (raw) return res;
    if (res.status === 204) return null;
    return res.json();
  }

  /** Envoi de fichier avec progression (XMLHttpRequest : seule API navigateur qui la fournit). */
  function upload(form, { onProgress = () => {}, XHR = globalThis.XMLHttpRequest, path = '/assets', method = 'POST' } = {}) {
    const xhr = new XHR();
    const token = getToken();
    const promise = new Promise((resolve, reject) => {
      xhr.open(method, `${base}${path}`);
      if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
      xhr.setRequestHeader('Accept', 'application/json');
      xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
      xhr.onerror = () => reject(new ApiError('network', 0, DEFAULT_MESSAGES.network));
      xhr.onabort = () => reject(new ApiError('aborted', 0, 'Envoi annulé.'));
      xhr.onload = async () => {
        const res = {
          ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status,
          headers: { get: (h) => xhr.getResponseHeader(h) },
          json: async () => JSON.parse(xhr.responseText),
        };
        if (res.ok) resolve(await res.json()); else reject(await toError(res, path, token));
      };
      xhr.send(form);
    });
    return { promise, abort: () => xhr.abort() };
  }

  return {
    hasSession: () => Boolean(getToken()),
    clearSession: clearToken,
    /** `code` : double authentification, demandée par une erreur 401 dont info.code vaut totp_required ou totp_invalid. */
    async login(username, password, code = null) {
      const data = await request('POST', '/auth/login', { json: { username, password, ...(code ? { code } : {}) } });
      setToken(data.access_token);
      return data;
    },
    /** Retour d'une connexion d'entreprise : ticket à usage unique contre une session. */
    async loginTicket(ticket) {
      const data = await request('POST', '/auth/oidc/session', { json: { ticket } });
      setToken(data.access_token);
      return data;
    },
    loginMethods: () => request('GET', '/auth/methods'),
    totp: () => request('GET', '/auth/totp'),
    startTotp: (password) => request('POST', '/auth/totp/setup', { json: { password } }),
    confirmTotp: (code) => request('POST', '/auth/totp/confirm', { json: { code } }),
    renewRecoveryCodes: (code) => request('POST', '/auth/totp/recovery-codes', { json: { code } }),
    disableTotp: (password, code) => request('POST', '/auth/totp/disable', { json: { password, code } }),
    resetTotp: (id) => request('POST', `/users/${id}/totp/reset`),
    async logout() {
      try { await request('POST', '/auth/logout'); } finally { clearToken(); }
    },
    me: () => request('GET', '/auth/me'),
    /** Jeton court lié à la session, pour afficher les médias (balises qui ne peuvent pas envoyer d'en-tête). */
    mediaToken: () => request('POST', '/auth/media-token'),
    /** Configuration initiale : publique, utilisable seulement tant qu'aucun administrateur n'existe. */
    setupStatus: () => request('GET', '/setup/status'),
    setup: (username, password, email = null, setupCode = '') => request('POST', '/setup', { json: { username, password, email: email || null, setup_code: setupCode } }),
    sessions: () => request('GET', '/auth/sessions'),
    revokeSession: (id) => request('DELETE', `/auth/sessions/${id}`),
    changePassword: (current_password, new_password) =>
      request('POST', '/auth/password', { json: { current_password, new_password } }),
    users: () => request('GET', '/users'),
    userAccess: (id) => request('GET', `/users/${id}/access`),
    capabilities: () => request('GET', '/capabilities'),
    userCapabilities: (id) => request('GET', `/users/${id}/capabilities`),
    sendStorages: () => request('GET', '/capabilities/send-storages'),
    setUserCapabilities: (id, capabilities, send_storages) => request('PUT', `/users/${id}/capabilities`, { json: { capabilities, send_storages } }),
    setGroupCapabilities: (id, capabilities, send_storages) => request('PUT', `/groups/${id}/capabilities`, { json: { capabilities, send_storages } }),
    myAccess: (signal) => request('GET', '/auth/me/access', { signal }),
    groups: () => request('GET', '/groups'),
    group: (id) => request('GET', `/groups/${id}`),
    createGroup: (body) => request('POST', '/groups', { json: body }),
    updateGroup: (id, body) => request('PATCH', `/groups/${id}`, { json: body }),
    deleteGroup: (id) => request('DELETE', `/groups/${id}`),
    addGroupMember: (id, userId) => request('PUT', `/groups/${id}/members/${userId}`),
    removeGroupMember: (id, userId) => request('DELETE', `/groups/${id}/members/${userId}`),
    groupGrants: (folderId) => request('GET', `/folders/${folderId}/group-grants`),
    setGroupGrant: (folderId, groupId, role) => request('PUT', `/folders/${folderId}/group-grants/${groupId}`, { json: { role } }),
    removeGroupGrant: (folderId, groupId) => request('DELETE', `/folders/${folderId}/group-grants/${groupId}`),
    createUser: (body) => request('POST', '/users', { json: body }),
    updateUser: (id, body) => request('PATCH', `/users/${id}`, { json: body }),
    unlockUser: (id) => request('POST', `/users/${id}/unlock`),
    deleteUser: (id) => request('DELETE', `/users/${id}`),
    deleteUsers: (ids) => request('POST', '/users/delete', { json: { ids } }),
    tokens: () => request('GET', '/tokens'),
    tokenPolicy: () => request('GET', '/tokens/policy'),
    createToken: (body) => request('POST', '/tokens', { json: body }),
    revokeToken: (id) => request('DELETE', `/tokens/${id}`),
    folders: () => request('GET', '/folders'),
    createFolder: (name, parent_id) => request('POST', '/folders', { json: { name, parent_id } }),
    renameFolder: (id, name) => request('PATCH', `/folders/${id}`, { json: { name } }),
    deleteFolder: (id) => request('DELETE', `/folders/${id}`),
    grants: (id) => request('GET', `/folders/${id}/grants`),
    setGrant: (folderId, userId, role) => request('PUT', `/folders/${folderId}/grants/${userId}`, { json: { role } }),
    removeGrant: (folderId, userId) => request('DELETE', `/folders/${folderId}/grants/${userId}`),
    audit: (query) => request('GET', '/audit', { query }),
    auditRetention: () => request('GET', '/audit/retention'),
    searchAssets: (query, signal) => request('GET', '/assets', { query, signal }),
    asset: (id, signal) => request('GET', `/assets/${id}`, { signal }),
    retryAsset: (id) => request('POST', `/assets/${id}/retry`),
    moveAsset: (id, folder_id) => request('POST', `/assets/${id}/move`, { json: { folder_id } }),
    moveImpact: (targetId, sourceId) => request('GET', `/folders/${targetId}/move-impact`, { query: { source_id: sourceId } }),
    renameAsset: (id, title) => request('PATCH', `/assets/${id}`, { json: { title } }),
    assetVersions: (id, signal) => request('GET', `/assets/${id}/versions`, { signal }),
    /** Historique des actions sur un média (le plus récent d'abord) ; `before` : page suivante (next_before). */
    assetHistory: (id, before = null, signal) => request('GET', `/assets/${encodeURIComponent(id)}/history${before ? `?before=${encodeURIComponent(before)}` : ''}`, { signal }),
    /** Nouvelle version du fichier (multipart : file, comment) avec progression ; renvoie { promise, abort }. */
    addVersion: (id, form, opts = {}) => upload(form, { ...opts, path: `/assets/${encodeURIComponent(id)}/versions` }),
    setAssetMetadata: (id, items) => request('PUT', `/assets/${id}/metadata`, { json: { items } }),
    setAssetFields: (id, fields) => request('PUT', `/assets/${id}/fields`, { json: { fields } }),
    metadataFields: (signal, includeArchived = false) => request('GET', '/metadata-fields', { query: { include_archived: includeArchived || undefined }, signal }),
    createMetadataField: (body) => request('POST', '/metadata-fields', { json: body }),
    updateMetadataField: (id, body) => request('PATCH', `/metadata-fields/${id}`, { json: body }),
    deleteMetadataField: (id) => request('DELETE', `/metadata-fields/${id}`),
    /** Accueil : médias à reprendre, traitements en cours, dépôts de la semaine (journées de la personne). */
    home: (signal) => request('GET', '/home', { query: { tz: new Date().getTimezoneOffset() }, signal }),
    /** Média ouvert, et position de lecture s'il est lu (« Reprendre » de l'accueil). */
    recordView: (id, position = null) => request('PUT', `/assets/${id}/view`, { json: { position_seconds: position } }),
    failures: (since, signal) => request('GET', '/jobs/failures', { query: since ? { since } : {}, signal }),
    activeJobs: () => request('GET', '/jobs/active'),
    jobs: (query, signal) => request('GET', '/jobs', { query, signal }),
    systemWorkers: (signal) => request('GET', '/system/workers', { signal }),
    ingestProtocols: (signal) => request('GET', '/ingest/protocols', { signal }),
    workflowBricks: (signal) => request('GET', '/workflows/bricks', { signal }),
    workflowOptions: (signal) => request('GET', '/workflows/options', { signal }),
    workflows: (signal) => request('GET', '/workflows', { signal }),
    createWorkflow: (body) => request('POST', '/workflows', { json: body }),
    orderWorkflows: (ids) => request('PUT', '/workflows/order', { json: { ids } }),
    updateWorkflow: (id, body) => request('PATCH', `/workflows/${id}`, { json: body }),
    deleteWorkflow: (id) => request('DELETE', `/workflows/${id}`),
    startWorkflow: (id, body) => request('POST', `/workflows/${id}/runs`, { json: body }),
    startScriptTest: (body) => request('POST', '/workflows/script-tests', { json: body }),
    scriptTest: (id) => request('GET', `/workflows/script-tests/${id}`),
    cancelScriptTest: (id) => request('DELETE', `/workflows/script-tests/${id}`),
    workflowLive: (id, signal) => request('GET', `/workflows/${id}/live`, { signal }),
    workflowNodeHistory: (id, node, signal) => request('GET', `/workflows/${id}/nodes/${encodeURIComponent(node)}/history`, { signal }),
    workflowRuns: (query, signal) => request('GET', '/workflow-runs', { query, signal }),
    workflowRun: (id, signal) => request('GET', `/workflow-runs/${id}`, { signal }),
    workflowApprovals: (signal) => request('GET', '/workflow-approvals', { signal }),
    workflowStats: (signal) => request('GET', '/workflows/stats', { signal }),
    decideWorkflowStep: (runId, stepId, body) => request('POST', `/workflow-runs/${runId}/steps/${stepId}/decision`, { json: body }),
    savedSearches: (signal) => request('GET', '/saved-searches', { signal }),
    createSavedSearch: (body) => request('POST', '/saved-searches', { json: body }),
    updateSavedSearch: (id, body) => request('PATCH', `/saved-searches/${id}`, { json: body }),
    deleteSavedSearch: (id) => request('DELETE', `/saved-searches/${id}`),
    namingConventions: (signal) => request('GET', '/settings/naming', { signal }),
    saveNamingConventions: (items) => request('PUT', '/settings/naming', { json: { items } }),
    encodeProfiles: (signal) => request('GET', '/settings/encode-profiles', { signal }),
    saveEncodeProfile: (id, body) => request(id ? 'PUT' : 'POST', `/settings/encode-profiles${id ? `/${encodeURIComponent(id)}` : ''}`, { json: body }),
    deleteEncodeProfile: (id) => request('DELETE', `/settings/encode-profiles/${encodeURIComponent(id)}`),
    logos: (signal) => request('GET', '/settings/logos', { signal }),
    addLogo: (form, opts = {}) => upload(form, { ...opts, path: '/settings/logos' }),
    replaceLogo: (id, form, opts = {}) => upload(form, { ...opts, method: 'PUT', path: `/settings/logos/${encodeURIComponent(id)}/image` }),
    renameLogo: (id, name) => request('PATCH', `/settings/logos/${encodeURIComponent(id)}`, { json: { name } }),
    deleteLogo: (id) => request('DELETE', `/settings/logos/${encodeURIComponent(id)}`),
    apiEndpoints: (signal) => request('GET', '/settings/api-endpoints', { signal }),
    notifyChannels: (signal) => request('GET', '/settings/notify-channels', { signal }),
    workflowLoops: (signal) => request('GET', '/settings/workflow-loops', { signal }),
    saveWorkflowLoops: (body) => request('PUT', '/settings/workflow-loops', { json: body }),
    agentInstallers: (signal) => request('GET', '/integrations/ingest-agent', { signal }),
    ingestAgents: (signal) => request('GET', '/ingest/agents', { signal }),
    killIngestAgent: (id) => request('POST', `/ingest/agents/${id}/kill`),
    forgetIngestAgent: (id) => request('DELETE', `/ingest/agents/${id}`),
    sessionsSetting: (signal) => request('GET', '/settings/sessions', { signal }),
    saveSessionsSetting: (body) => request('PUT', '/settings/sessions', { json: body }),
    twoFactorSetting: (signal) => request('GET', '/settings/two-factor', { signal }),
    httpsSetting: (signal) => request('GET', '/settings/https', { signal }),
    saveHttpsSetting: (body) => request('PUT', '/settings/https', { json: body }),
    saveTwoFactorSetting: (body) => request('PUT', '/settings/two-factor', { json: body }),
    oidcSettings: (signal) => request('GET', '/settings/oidc', { signal }),
    saveOidcSettings: (body) => request('PUT', '/settings/oidc', { json: body }),
    retention: (signal) => request('GET', '/settings/retention', { signal }),
    previewRetention: (query) => request('GET', '/settings/retention/preview', { query }),
    saveRetention: (body) => request('PUT', '/settings/retention', { json: body }),
    tamsSettings: (signal) => request('GET', '/settings/tams', { signal }),
    saveTamsSettings: (body) => request('PUT', '/settings/tams', { json: body }),
    activityStats: (months, signal) => request('GET', '/stats/activity', { query: { months }, signal }),
    airReport: (start, end, signal) => request('GET', '/air-events/report', { query: { start, end }, signal }),
    airReportCsv: (start, end) => request('GET', '/air-events/report.csv', { query: { start, end }, raw: true }),
    assetAirEvents: (id, signal) => request('GET', `/assets/${encodeURIComponent(id)}/air-events`, { signal }),
    importAirlog: (form) => request('POST', '/air-events/import', { form }),
    assetArchive: (id, signal) => request('GET', `/assets/${encodeURIComponent(id)}/archive`, { signal }),
    startArchive: (id, body) => request('POST', `/assets/${encodeURIComponent(id)}/archive`, { json: body }),
    rundowns: (signal) => request('GET', '/rundowns', { signal }),
    rundown: (id, signal) => request('GET', `/rundowns/${encodeURIComponent(id)}`, { signal }),
    rundownMedia: (q, signal) => request('GET', '/rundowns/media', { query: { q }, signal }),
    linkWanted: (id, assetId) => request('PUT', `/rundowns/wanted/${encodeURIComponent(id)}`, { json: { asset_id: assetId } }),
    dropWanted: (id) => request('DELETE', `/rundowns/wanted/${encodeURIComponent(id)}`),
    mosSettings: (signal) => request('GET', '/settings/mos', { signal }),
    saveMosSettings: (body) => request('PUT', '/settings/mos', { json: body }),
    airlog: (signal) => request('GET', '/settings/airlog', { signal }),
    saveAirlog: (body) => request('PUT', '/settings/airlog', { json: body }),
    fixity: (signal) => request('GET', '/settings/fixity', { signal }),
    saveFixity: (body) => request('PUT', '/settings/fixity', { json: body }),
    fixityFile: (key, action) => request('POST', '/settings/fixity/files', { json: { key, action } }),
    alerts: (signal) => request('GET', '/settings/alerts', { signal }),
    saveAlerts: (body) => request('PUT', '/settings/alerts', { json: body }),
    testAlerts: (body) => request('POST', '/settings/alerts/test', { json: body }),
    saveNotifyChannels: (items) => request('PUT', '/settings/notify-channels', { json: { items } }),
    saveApiEndpoints: (items) => request('PUT', '/settings/api-endpoints', { json: { items } }),
    workflowConstants: (signal) => request('GET', '/settings/workflow-constants', { signal }),
    deliveryTargets: (signal) => request('GET', '/settings/delivery-targets', { signal }),
    saveDeliveryTargets: (items) => request('PUT', '/settings/delivery-targets', { json: { items } }),
    dbBackup: (signal) => request('GET', '/settings/db-backup', { signal }),
    saveDbBackup: (config) => request('PUT', '/settings/db-backup', { json: config }),
    runDbBackup: () => request('POST', '/settings/db-backup/run'),
    dbRestore: (signal) => request('GET', '/settings/db-backup/restore', { signal }),
    prepareDbRestore: (id) => request('POST', '/settings/db-backup/restore', { json: { backup_id: id } }),
    uploadDbRestore: (form, opts = {}) => upload(form, { ...opts, path: '/settings/db-backup/restore/upload' }),
    applyDbRestore: (body) => request('POST', '/settings/db-backup/restore/apply', { json: body }),
    cancelDbRestore: () => request('POST', '/settings/db-backup/restore/cancel'),
    revertDbRestore: (body) => request('POST', '/settings/db-backup/restore/revert', { json: body }),
    deletePreviousDb: (name) => request('DELETE', `/settings/db-backup/restore/previous/${encodeURIComponent(name)}`),
    deleteDbBackup: (id) => request('DELETE', `/settings/db-backup/backups/${encodeURIComponent(id)}`),
    testDeliveryTarget: (id) => request('POST', `/settings/delivery-targets/${encodeURIComponent(id)}/test`),
    saveWorkflowConstants: (items) => request('PUT', '/settings/workflow-constants', { json: { items } }),
    setWorkflowRunPriority: (id, priority) => request('PATCH', `/workflow-runs/${id}`, { json: { priority } }),
    retryWorkflowRun: (id) => request('POST', `/workflow-runs/${id}/retry`),
    cancelWorkflowRun: (id) => request('POST', `/workflow-runs/${id}/cancel`),
    deleteWorkflowRun: (id) => request('DELETE', `/workflow-runs/${id}`),
    deleteWorkflowRuns: (workflowId, status) => request('POST', '/workflow-runs/delete-failed', { json: { workflow_id: workflowId || null, status } }),
    ingestSources: (signal, protocol) => request('GET', '/ingest/sources', { query: { protocol }, signal }),
    createIngestSource: (body) => request('POST', '/ingest/sources', { json: body }),
    updateIngestSource: (id, body) => request('PATCH', `/ingest/sources/${id}`, { json: body }),
    deleteIngestSource: (id) => request('DELETE', `/ingest/sources/${id}`),
    ingestRecordings: (query, signal) => request('GET', '/ingest/recordings', { query, signal }),
    retryIngestRecording: (id) => request('POST', `/ingest/recordings/${id}/retry`),
    recIngestSource: (id) => request('POST', `/ingest/sources/${id}/rec`),
    ingestSchedules: (query, signal) => request('GET', '/ingest/schedules', { query, signal }),
    createIngestSchedule: (body) => request('POST', '/ingest/schedules', { json: body }),
    updateIngestSchedule: (id, body) => request('PUT', `/ingest/schedules/${id}`, { json: body }),
    deleteIngestSchedule: (id) => request('DELETE', `/ingest/schedules/${id}`),
    skipIngestOccurrence: (id, occurrenceStart) => request('POST', `/ingest/schedules/${id}/skip`, { json: { occurrence_start: occurrenceStart } }),
    stopIngestSource: (id) => request('POST', `/ingest/sources/${id}/stop`),
    testIngestSource: (body) => request('POST', '/ingest/sources/test', { json: body }),
    restartIngestSource: (id) => request('POST', `/ingest/sources/${id}/restart`),
    storages: (signal) => request('GET', '/storages', { signal }),
    pivotSettings: (signal) => request('GET', '/settings/pivot', { signal }),
    savePivotSettings: (profile, auto) => request('PUT', '/settings/pivot', { json: { profile, auto } }),
    padQcSettings: (signal) => request('GET', '/settings/pad-qc', { signal }),
    checkGpu: () => request('POST', '/settings/pad-qc/gpu-check'),
    savePadQcSettings: (body) => request('PUT', '/settings/pad-qc', { json: body }),
    tools: (signal) => request('GET', '/settings/tools', { signal }),
    ldapStatus: (signal) => request('GET', '/admin/ldap', { signal }),
    mxlStatus: (signal) => request('GET', '/mxl', { signal }),
    // Racine : « / » (une valeur vide n'est pas transmise et désignerait le domaine demandé).
    mxlDomainFlows: (domain, signal) => request('GET', '/mxl/flows', { query: { domain: domain === '' ? '/' : domain }, signal }),
    mxlSetDomain: (domain) => request('PUT', '/mxl/domain', { json: { domain } }),
    mxlRevertDomain: () => request('POST', '/mxl/domain/revert'),
    mxlRecordings: (signal) => request('GET', '/mxl/recordings', { signal }),
    mxlStartRecording: (body) => request('POST', '/mxl/recordings', { json: body }),
    mxlStopRecording: (sourceId) => request('POST', `/mxl/recordings/${encodeURIComponent(sourceId)}/stop`),
    mxlStartLive: (flowId, domain) => request('POST', `/mxl/flows/${encodeURIComponent(flowId)}/live`, { query: { domain: domain === '' ? '/' : domain } }),
    mxlLiveStatus: (sessionId, signal) => request('GET', `/mxl/live/${encodeURIComponent(sessionId)}`, { signal }),
    mxlStopLive: (sessionId) => request('DELETE', `/mxl/live/${encodeURIComponent(sessionId)}`),
    saveLdap: (body) => request('PUT', '/admin/ldap', { json: body }),
    ldapTest: (body) => request('POST', '/admin/ldap/test', { json: body }),
    ldapSyncNow: () => request('POST', '/admin/ldap/sync'),
    ldapRuns: (signal) => request('GET', '/admin/ldap/runs', { query: { limit: 10 }, signal }),
    ldapMissing: (signal) => request('GET', '/admin/ldap/missing', { signal }),
    forgetLdapSecret: () => request('DELETE', '/admin/ldap/secret'),
    requestPivot: (id) => request('POST', `/assets/${id}/pivot`),
    createStorage: (body) => request('POST', '/storages', { json: body }),
    updateStorage: (id, body) => request('PATCH', `/storages/${id}`, { json: body }),
    deleteStorage: (id, confirm) => request('DELETE', `/storages/${id}`, { query: { confirm } }),
    scanStorage: (id) => request('POST', `/storages/${id}/scan`),
    testStorage: (body) => request('POST', '/storages/test', { json: body }),
    storageScans: (id, signal) => request('GET', `/storages/${id}/scans`, { query: { limit: 5 }, signal }),
    browseStorage: (id, path, signal) => request('GET', `/storages/${id}/browse`, { query: { path }, signal }),
    sendOptions: (assetId, signal, subclipId = null) => request('GET', `/assets/${assetId}/send-options`,
      { query: subclipId ? { subclip_id: subclipId } : undefined, signal }),
    subclips: (assetId, signal) => request('GET', `/assets/${assetId}/subclips`, { signal }),
    createSubclip: (assetId, body) => request('POST', `/assets/${assetId}/subclips`, { json: body }),
    updateSubclip: (id, body) => request('PATCH', `/subclips/${id}`, { json: body }),
    deleteSubclip: (id) => request('DELETE', `/subclips/${id}`),
    transcript: (assetId, signal) => request('GET', `/assets/${assetId}/transcript`, { signal }),
    links: (assetId, signal) => request('GET', `/assets/${assetId}/links`, { signal }),
    linkAsset: (assetId, otherId, path = null) => request('POST', `/assets/${assetId}/links`, { json: { asset_id: otherId, path } }),
    addLut: (assetId, form, opts = {}) => upload(form, { ...opts, path: `/assets/${encodeURIComponent(assetId)}/luts` }),
    unlinkAsset: (assetId, otherId) => request('DELETE', `/assets/${assetId}/links/${otherId}`),
    markers: (assetId, signal) => request('GET', `/assets/${assetId}/markers`, { signal }),
    clearMarkers: (assetId) => request('DELETE', `/assets/${assetId}/markers`),
    /** Tous les fichiers du média : original, puis ce que Theia en a tiré ({id, parent, path…}). */
    assetFiles: (id, signal) => request('GET', `/assets/${encodeURIComponent(id)}/files`, { signal }),
    attachments: (assetId, signal) => request('GET', `/assets/${assetId}/attachments`, { signal }),
    deleteAttachment: (id) => request('DELETE', `/attachments/${id}`),
    sendAsset: (assetId, body) => request('POST', `/assets/${assetId}/sends`, { json: body }),
    assetSends: (assetId, signal) => request('GET', `/assets/${assetId}/sends`, { signal }),
    sends: (query, signal) => request('GET', '/sends', { query, signal }),
    retrySend: (sendId, body = {}) => request('POST', `/sends/${sendId}/retry`, { json: body }),
    forcePivot: (sendId, body = {}) => request('POST', `/sends/${sendId}/force-pivot`, { json: body }),
    sendReport: (sendId, format = 'txt') => request('GET', `/sends/${sendId}/report`, { query: { format }, raw: true }),
    workflowStepReport: (runId, stepId, format = 'txt') => request('GET', `/workflow-runs/${runId}/steps/${stepId}/report`, { query: { format }, raw: true }),
    setJobPriority: (id, priority) => request('PATCH', `/jobs/${id}`, { json: { priority } }),
    setSendPriority: (id, priority) => request('PATCH', `/sends/${id}`, { json: { priority } }),
    retryJob: (id) => request('POST', `/jobs/${id}/retry`),
    deleteJob: (id) => request('DELETE', `/jobs/${id}`),
    deleteSend: (id) => request('DELETE', `/sends/${id}`),
    regenerateDerivative: (id, kind, replace = false) =>
      request('POST', `/assets/${id}/derivatives/${kind}/regenerate`, { json: { replace } }),
    deleteAsset: (id) => request('DELETE', `/assets/${id}`),
    deleteAssets: (ids) => request('POST', '/assets/delete', { json: { ids } }),
    upload,
    /** /ready est public : 200 ou 503 ont tous deux un corps utile. */
    async ready() {
      let res;
      try { res = await fetchImpl(url('/ready'), { headers: { Accept: 'application/json' } }); } catch {
        throw new ApiError('network', 0, DEFAULT_MESSAGES.network);
      }
      try { return await res.json(); } catch { throw new ApiError('server', res.status, DEFAULT_MESSAGES.server); }
    },
  };
}
