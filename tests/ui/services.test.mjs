import { readFileSync } from 'node:fs';
// Tests unitaires des modules sans DOM de l'interface : node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createApi, kindForStatus, mediaUrl, messageFromBody } from '../../mam/ui/static/js/api.js';
import { formatBytes, formatDuration, pageInfo, titleFromFilename } from '../../mam/ui/static/js/format.js';
import { buildTree, can, folderPath, navFor, uploadableFolders } from '../../mam/ui/static/js/perm.js';
import { buildHash, matchRoute, parseHash } from '../../mam/ui/static/js/router.js';
import { canRetry, isProcessing, previewState, showAssetRetry } from '../../mam/ui/static/js/views/asset.js';
import { formatAgo, queueTotals, workerState, workerSummary } from '../../mam/ui/static/js/views/activity.js';

function memoryStorage() {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v), removeItem: (k) => m.delete(k) };
}

function fakeFetch(routes) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    const handler = routes[`${init.method || 'GET'} ${url.split('?')[0]}`];
    if (!handler) throw new TypeError('Failed to fetch');
    const { status = 200, body = null, headers = {} } = handler(url, init);
    return { ok: status >= 200 && status < 300, status, headers: { get: (h) => headers[h] ?? null },
      json: async () => { if (body === null) throw new Error('vide'); return body; } };
  };
  return { impl, calls };
}

test('connexion : jeton stocké puis envoyé, jamais dans l’URL', async () => {
  const storage = memoryStorage();
  const { impl, calls } = fakeFetch({
    'POST /auth/login': () => ({ body: { access_token: 'mam_sess_secret', expires_at: 'x' } }),
    'GET /auth/me': () => ({ body: { email: 'a@b.c' } }),
  });
  const api = createApi({ storage, fetchImpl: impl });
  await api.login('a@b.c', 'pw');
  assert.equal(storage.getItem('mam.session'), 'mam_sess_secret');
  await api.me();
  assert.equal(calls[1].init.headers.Authorization, 'Bearer mam_sess_secret');
  assert.ok(calls.every((c) => !c.url.includes('mam_sess_')));
});

test('401 hors connexion : session effacée et redirection demandée', async () => {
  const storage = memoryStorage();
  storage.setItem('mam.session', 'mam_sess_old');
  let expired = 0;
  const { impl } = fakeFetch({ 'GET /assets': () => ({ status: 401, body: { detail: 'authentification requise' } }) });
  const api = createApi({ storage, fetchImpl: impl, onUnauthorized: () => { expired += 1; } });
  await assert.rejects(api.searchAssets({}), (e) => e instanceof ApiError && e.kind === 'unauthorized');
  assert.equal(expired, 1);
  assert.equal(api.hasSession(), false);
});

test('401 sur /auth/login : erreur d’identifiants, pas d’expiration de session', async () => {
  let expired = 0;
  const { impl } = fakeFetch({ 'POST /auth/login': () => ({ status: 401, body: { detail: 'identifiants invalides' } }) });
  const api = createApi({ fetchImpl: impl, onUnauthorized: () => { expired += 1; } });
  await assert.rejects(api.login('a', 'b'), (e) => e.kind === 'unauthorized' && e.message === 'Identifiants invalides.');
  assert.equal(expired, 0);
});

test('erreurs : chaque statut HTTP donne un type et un message compréhensible', async () => {
  const responses = {
    403: { detail: 'droit « delete » requis' }, 404: { detail: 'asset introuvable' }, 409: { detail: 'rien à relancer' },
    413: { detail: 'fichier trop volumineux' },
    507: { detail: 'espace des médias plein : 1,0 To utilisés sur 1,0 To autorisés (MINIO_MAX_SIZE).' }, 422: { detail: [{ loc: ['query', 'limit'], msg: 'trop grand' }] },
    500: { detail: 'Traceback interne' }, 503: null,
  };
  const impl = async (url) => {
    const status = Number(url.split('/').pop());
    return { ok: false, status, headers: { get: () => null },
      json: async () => { if (!responses[status]) throw new Error('vide'); return responses[status]; } };
  };
  const api = createApi({ fetchImpl: impl });
  const expect = {
    403: ['forbidden', 'Droit « delete » requis.'], 404: ['not_found', 'Asset introuvable.'], 409: ['conflict', 'Rien à relancer.'],
    413: ['too_large', 'Fichier trop volumineux.'],
    507: ['storage_full', 'Espace des médias plein : 1,0 To utilisés sur 1,0 To autorisés (MINIO_MAX_SIZE).'], 422: ['validation', 'Valeurs invalides — limit : trop grand.'],
    500: ['server', /Erreur inattendue/], 503: ['unavailable', /temporairement indisponible/],
  };
  for (const [status, [kind, message]] of Object.entries(expect)) {
    await assert.rejects(api.asset(status), (e) => {
      assert.equal(e.kind, kind, `statut ${status}`);
      if (message instanceof RegExp) assert.match(e.message, message); else assert.equal(e.message, message);
      return true;
    });
  }
  // Un détail technique d'erreur 500 n'est jamais montré à l'utilisateur.
  assert.equal(messageFromBody('server', { detail: 'Traceback interne' }).includes('Traceback'), false);
  assert.equal(kindForStatus(429), 'rate_limited');
  const offline = createApi({ fetchImpl: async () => { throw new TypeError('Failed to fetch'); } });
  await assert.rejects(offline.me(), (e) => e.kind === 'network' && /réseau/.test(e.message));
});

test('429 : délai de reprise indiqué', async () => {
  const { impl } = fakeFetch({ 'POST /auth/login': () => ({ status: 429, body: { detail: 'trop' }, headers: { 'Retry-After': '600' } }) });
  const api = createApi({ fetchImpl: impl });
  await assert.rejects(api.login('a', 'b'), (e) => e.kind === 'rate_limited' && /10 min/.test(e.message));
});

test('recherche : paramètres vides omis, 204 renvoie null', async () => {
  const { impl, calls } = fakeFetch({
    'GET /assets': () => ({ body: { items: [], total: 0 } }),
    'DELETE /assets/1': () => ({ status: 204 }),
  });
  const api = createApi({ fetchImpl: impl });
  await api.searchAssets({ q: 'été', type: '', status: undefined, limit: 24 });
  assert.equal(calls[0].url, '/assets?q=%C3%A9t%C3%A9&limit=24');
  assert.equal(await api.deleteAsset('1'), null);
});

test('déconnexion : jeton effacé même si le serveur échoue', async () => {
  const storage = memoryStorage();
  storage.setItem('mam.session', 'mam_sess_x');
  const api = createApi({ storage, fetchImpl: async () => { throw new TypeError('offline'); } });
  await assert.rejects(api.logout());
  assert.equal(api.hasSession(), false);
});

test('formats', () => {
  assert.equal(formatBytes(0), '0 o');
  assert.equal(formatBytes(1536), '1,5 Ko');
  assert.equal(formatBytes(null), '—');
  assert.equal(formatDuration(3725), '1 h 02 min 05 s');
  assert.equal(formatDuration(65), '1 min 05 s');
  assert.equal(titleFromFilename('interview_marie.final.mp4'), 'interview marie.final');
  assert.deepEqual(pageInfo(50, 24, 24), { page: 2, pages: 3, hasPrev: true, hasNext: true });
  assert.deepEqual(pageInfo(0, 24, 0), { page: 1, pages: 1, hasPrev: false, hasNext: false });
});

const FOLDERS = [
  { id: 'r', name: 'Racine', parent_id: null, rights: ['read'] },
  { id: 'b', name: 'Bêta', parent_id: 'r', rights: ['read', 'upload'] },
  { id: 'a', name: 'Alpha', parent_id: 'r', rights: ['read', 'upload', 'edit', 'delete', 'admin'] },
  { id: 'o', name: 'Orphelin', parent_id: 'invisible', rights: ['read'] },
];

test('arborescence : tri, parents invisibles, chemin', () => {
  const tree = buildTree(FOLDERS);
  assert.deepEqual(tree.map((n) => n.name), ['Orphelin', 'Racine']);
  assert.deepEqual(tree[1].children.map((n) => n.name), ['Alpha', 'Bêta']);
  assert.deepEqual(folderPath(FOLDERS, 'a').map((f) => f.name), ['Racine', 'Alpha']);
  assert.deepEqual(uploadableFolders(FOLDERS).map((f) => f.id), ['b', 'a']);
  assert.equal(can(['read'], 'delete'), false);
});

test('navigation selon le rôle', () => {
  const ids = (me, folders) => navFor(me, folders).map((i) => i.id);
  // Navigation principale : Accueil, Médias, Jobs, Ingest (administrateurs et droit de dépôt), Dossiers (gestion),
  // Activité ; Déposer et le compte sont à part.
  const user = { is_admin: false, capabilities: ['ingest.view', 'activity.view', 'assets.download'] };   // compte ordinaire
  assert.deepEqual(ids(user, [FOLDERS[0]]), ['dashboard', 'library', 'jobs', 'folders', 'activity']);
  assert.deepEqual(ids(user, FOLDERS.slice(0, 2)), ['dashboard', 'library', 'jobs', 'ingest', 'folders', 'activity']);
  assert.deepEqual(ids(user, FOLDERS), ['dashboard', 'library', 'jobs', 'ingest', 'folders', 'activity']);
  assert.deepEqual(ids({ is_admin: true }, []), ['dashboard', 'library', 'jobs', 'ingest', 'mxl', 'workflows', 'storages', 'folders', 'activity']);
  assert.deepEqual(ids({ is_admin: false, capabilities: ['workflows.view'] }, []), ['dashboard', 'library', 'jobs', 'workflows', 'folders']);
  assert.deepEqual(navFor(user, []).map((i) => i.label), ['Accueil', 'Médias', 'Jobs', 'Dossiers', 'Activité']);
  // Droits sur les outils : sans « voir », l'entrée disparaît ; « gérer » l'Ingest suffit, même sans dossier de dépôt.
  assert.deepEqual(ids({ is_admin: false, capabilities: [] }, FOLDERS), ['dashboard', 'library', 'jobs', 'folders']);
  assert.deepEqual(ids({ is_admin: false, capabilities: ['ingest.manage', 'storages.view', 'mxl.view'] }, []),
    ['dashboard', 'library', 'jobs', 'ingest', 'mxl', 'storages', 'folders']);
});

test('routeur', () => {
  assert.deepEqual(parseHash('#/library?q=a%20b&page=2'), { path: '/library', params: { q: 'a b', page: '2' } });
  assert.deepEqual(parseHash(''), { path: '/', params: {} });
  assert.equal(buildHash('/library', { q: 'été', page: undefined, status: '' }), '#/library?q=%C3%A9t%C3%A9');
  const routes = [{ path: '/' }, { path: '/assets/:id' }];
  assert.deepEqual(matchRoute(routes, '/assets/abc').args, { id: 'abc' });
  assert.equal(matchRoute(routes, '/assets/abc/x'), null);
});

test('fiche média : traitement en cours et relance possible', () => {
  const base = { status: 'indexed', media_metadata: { detected_kind: 'video' }, derivatives: [] };
  assert.equal(isProcessing({ ...base, status: 'pending' }), true);
  assert.equal(isProcessing(base), true);  // dérivés attendus pas encore créés
  const done = { ...base, derivatives: [{ kind: 'thumbnail', status: 'ready' }, { kind: 'proxy', status: 'failed' }] };
  assert.equal(isProcessing(done), false);
  assert.equal(canRetry(done), true);
  assert.equal(canRetry({ ...done, derivatives: [{ kind: 'thumbnail', status: 'ready' }, { kind: 'proxy', status: 'ready' }] }), false);
  assert.equal(isProcessing({ status: 'indexed', media_metadata: { detected_kind: null }, derivatives: [] }), false);
});

test('401 tardif d’un ancien jeton : la nouvelle session est conservée', async () => {
  const storage = memoryStorage();
  storage.setItem('mam.session', 'mam_sess_ancien');
  let release;
  const slow = new Promise((r) => { release = r; });
  let expired = 0;
  const api = createApi({ storage, onUnauthorized: () => { expired += 1; }, fetchImpl: async (url) => {
    if (url.startsWith('/assets')) { await slow; return { ok: false, status: 401, headers: { get: () => null }, json: async () => ({}) }; }
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ access_token: 'mam_sess_nouveau' }) };
  } });
  const stale = api.searchAssets({});
  await api.login('a', 'b');           // reconnexion pendant que l'ancienne requête est en vol
  release();
  await assert.rejects(stale, (e) => e.kind === 'unauthorized');
  assert.equal(storage.getItem('mam.session'), 'mam_sess_nouveau');
  assert.equal(expired, 0);
});

test('droits affichés dans l’ordre croissant', async () => {
  const { rightsText } = await import('../../mam/ui/static/js/format.js');
  assert.equal(rightsText(['admin', 'delete', 'edit', 'read', 'upload']), 'lire, déposer, modifier, supprimer, administrer');
  assert.equal(rightsText([]), '');
});

test('configuration initiale : statut et création, sans jeton envoyé', async () => {
  const { impl, calls } = fakeFetch({
    'GET /setup/status': () => ({ body: { needs_setup: true } }),
    'POST /setup': () => ({ status: 201, body: { email: 'root@example.org', is_admin: true } }),
  });
  const api = createApi({ storage: memoryStorage(), fetchImpl: impl });
  assert.deepEqual(await api.setupStatus(), { needs_setup: true });
  await api.setup('regie', 'phrase secrète du premier admin', null, 'abcd-ef01');   // identifiant sans « @ », sans e-mail
  assert.equal(calls[1].init.method, 'POST');
  assert.deepEqual(JSON.parse(calls[1].init.body), { username: 'regie', password: 'phrase secrète du premier admin', email: null, setup_code: 'abcd-ef01' });
  assert.ok(calls.every((c) => !c.init.headers.Authorization));
});

test('configuration déjà faite : 409 → erreur « conflict »', async () => {
  const { impl } = fakeFetch({ 'POST /setup': () => ({ status: 409, body: { detail: 'la configuration initiale est déjà faite' } }) });
  const api = createApi({ storage: memoryStorage(), fetchImpl: impl });
  await assert.rejects(api.setup('x@example.org', 'phrase secrète'), (e) => e.kind === 'conflict');
});

test('mot de passe à changer : la session se charge sans appeler /folders (refusé par l’API)', async () => {
  const { loadSession, state, resetState } = await import('../../mam/ui/static/js/store.js');
  const { impl, calls } = fakeFetch({
    'GET /auth/me': () => ({ body: { email: 'carol@example.org', is_admin: false, must_change_password: true } }),
    'GET /folders': () => ({ status: 403, body: { detail: 'changement de mot de passe requis' } }),
  });
  const storage = memoryStorage();
  storage.setItem('mam.session', 'mam_sess_x');
  const api = createApi({ storage, fetchImpl: impl });
  await loadSession(api);
  assert.equal(state.me.must_change_password, true);
  assert.deepEqual(state.folders, []);
  assert.ok(!calls.some((c) => c.url.startsWith('/folders')));
  resetState();
});

test('mot de passe changé : la session charge normalement les dossiers', async () => {
  const { loadSession, state, resetState } = await import('../../mam/ui/static/js/store.js');
  const { impl } = fakeFetch({
    'GET /auth/me': () => ({ body: { email: 'carol@example.org', is_admin: false, must_change_password: false } }),
    'GET /folders': () => ({ body: [{ id: 'f1', name: 'Médias', rights: ['read'] }] }),
  });
  const storage = memoryStorage();
  storage.setItem('mam.session', 'mam_sess_x');
  await loadSession(createApi({ storage, fetchImpl: impl }));
  assert.equal(state.folders.length, 1);
  resetState();
});

test('URL des médias : jeton encodé, jamais d’en-tête requis', () => {
  assert.equal(mediaUrl('a1', 'proxy', 'mam_media_x+y/z'), '/assets/a1/proxy?access=mam_media_x%2By%2Fz');
});

test('jeton média : mis en cache puis renouvelé avant expiration, effacé à la déconnexion', async () => {
  const { mediaToken, resetState, state } = await import('../../mam/ui/static/js/store.js');
  let calls = 0;
  const now = Date.parse('2026-11-25T12:00:00Z');
  const api = { mediaToken: async () => { calls += 1; return { token: `t${calls}`, expires_at: new Date(now + 600000).toISOString() }; } };
  resetState();
  assert.equal(await mediaToken(api, now), 't1');
  assert.equal(await mediaToken(api, now + 60000), 't1');          // encore valable : cache
  assert.equal(await mediaToken(api, now + 500000), 't2');         // moins de 2 min restantes : renouvelé
  resetState();
  assert.equal(state.media, null);
});

test('aperçu : vidéo si le proxy est prêt, sinon vignette, préparation ou échec', () => {
  const base = { status: 'indexed', media_metadata: { detected_kind: 'video' } };
  const d = (kind, status) => ({ kind, status });
  assert.deepEqual(previewState({ ...base, derivatives: [d('thumbnail', 'ready'), d('proxy', 'ready')] }), { mode: 'video', poster: true });
  assert.deepEqual(previewState({ ...base, derivatives: [d('thumbnail', 'ready'), d('proxy', 'processing')] }), { mode: 'image', proxy: 'pending' });
  assert.deepEqual(previewState({ ...base, derivatives: [d('thumbnail', 'ready'), d('proxy', 'failed')] }), { mode: 'image', proxy: 'failed' });
  assert.deepEqual(previewState({ ...base, derivatives: [d('thumbnail', 'failed'), d('proxy', 'failed')] }), { mode: 'failed' });
  assert.deepEqual(previewState({ ...base, derivatives: [] }), { mode: 'pending' });
  assert.deepEqual(previewState({ status: 'processing', media_metadata: null, derivatives: [] }), { mode: 'pending' });
  assert.deepEqual(previewState({ status: 'failed', media_metadata: null, derivatives: [] }), { mode: 'failed' });
  assert.deepEqual(previewState({ status: 'indexed', media_metadata: { detected_kind: 'audio' }, derivatives: [] }), { mode: 'none' });
  assert.deepEqual(previewState({ status: 'indexed', media_metadata: { detected_kind: 'image' }, derivatives: [d('thumbnail', 'ready')] }), { mode: 'image', proxy: null });
});

test('jobs : texte de progression et cadence d’actualisation', async () => {
  const { progressText, refreshDelay } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.equal(progressText({ status: 'processing', progress: 42 }), '42 %');
  assert.equal(progressText({ status: 'processing', progress: null }), 'En cours…');
  assert.equal(progressText({ status: 'pending', progress: null }), 'En attente');
  assert.equal(progressText({ status: 'ready', progress: 100 }), 'Terminé');
  assert.equal(progressText({ status: 'failed', progress: 37 }), 'Interrompu à 37 %');
  assert.equal(progressText({ status: 'failed', progress: null }), '—');
  assert.equal(refreshDelay([{ status: 'ready' }, { status: 'processing' }]), 3000);
  assert.equal(refreshDelay([{ status: 'ready' }, { status: 'failed' }]), 15000);
});

test('niveaux d’accès : libellés et accès effectif', async () => {
  const { ROLE_LABELS, LEVEL_ROLES, accessLabel } = await import('../../mam/ui/static/js/format.js');
  assert.deepEqual(LEVEL_ROLES.map((r) => ROLE_LABELS[r]), ['Interdit', 'Lecture seule', 'Modification']);
  assert.equal(accessLabel({ access: 'read_only', rights: ['read'] }), 'Lecture seule');
  assert.equal(accessLabel({ access: 'modify', rights: ['edit', 'read', 'upload'] }), 'Modification');
  assert.equal(accessLabel({ access: 'modify', rights: ['admin', 'delete', 'edit', 'read', 'upload'] }), 'Gestion du dossier (tous les droits)');
});

test('classement : cibles autorisées selon le droit « modifier » sur l’origine et la cible', async () => {
  const { canMoveTo, movableTargets } = await import('../../mam/ui/static/js/perm.js');
  const folders = [
    { id: 'p', name: 'Projets', rights: ['edit', 'read', 'upload'] },
    { id: 't', name: 'À trier', parent_id: 'p', rights: ['edit', 'read', 'upload'] },
    { id: 'a', name: 'Archives', rights: ['read'] },
  ];
  const inProjects = { id: 'x', folder_id: 'p' };
  assert.equal(canMoveTo(inProjects, folders[1], folders), true);
  assert.equal(canMoveTo(inProjects, folders[2], folders), false);       // cible en lecture seule
  assert.equal(canMoveTo(inProjects, folders[0], folders), false);       // dossier actuel
  assert.equal(canMoveTo({ id: 'y', folder_id: 'a' }, folders[0], folders), false);  // origine en lecture seule
  assert.equal(canMoveTo({ id: 'z', folder_id: 'inconnu' }, folders[0], folders), false);
  assert.deepEqual(movableTargets(inProjects, folders).map((f) => f.id), ['t']);
});

test('en-tête : liens du compte et bouton Déposer selon le profil', async () => {
  const { accountLinks, canUpload } = await import('../../mam/ui/static/js/perm.js');
  assert.deepEqual(accountLinks({ is_admin: false }).map((l) => l.label), ['Mon compte']);
  assert.deepEqual(accountLinks({ is_admin: true }).map((l) => l.label), ['Mon compte', 'Utilisateurs', 'Groupes', 'Annuaire AD/LDAP', 'Paramètres']);
  assert.equal(canUpload([{ rights: ['read'] }]), false);
  assert.equal(canUpload([{ rights: ['read'] }, { rights: ['read', 'upload'] }]), true);
});

// --- Métadonnées personnalisées : validation côté interface (mêmes règles que l'API) -----------
import { LIMITS, validateMetadata } from '../../mam/ui/static/js/metadata.js';

test('métadonnées : normalisation, lignes vides ignorées, ordre conservé', () => {
  const { items, errors } = validateMetadata([
    { key: '  Lieu   de tournage ', value: '  Paris ' }, { key: '', value: '  ' }, { key: 'Notes', value: 'a\nb' }]);
  assert.deepEqual(errors, []);
  assert.deepEqual(items, [{ key: 'Lieu de tournage', value: 'Paris' }, { key: 'Notes', value: 'a\nb' }]);
});

test('métadonnées : erreurs rattachées à la ligne et au champ', () => {
  const { errors } = validateMetadata([
    { key: 'Lieu', value: 'x' }, { key: 'LIEU', value: 'y' }, { key: 'Clé', value: '' }, { key: '', value: 'orpheline' },
    { key: 'a\nb', value: 'x' }, { key: 'k'.repeat(LIMITS.key + 1), value: 'x' }, { key: 'v', value: 'v'.repeat(LIMITS.value + 1) },
    { key: 'esc', value: 'a\u001bb' }]);
  assert.deepEqual(errors.map((e) => [e.index, e.field]),
    [[1, 'key'], [2, 'value'], [3, 'key'], [4, 'key'], [5, 'key'], [6, 'value'], [7, 'value']]);
  assert.match(errors[0].message, /ligne 1/);
});

test('métadonnées : 50 paires au maximum', () => {
  const rows = Array.from({ length: LIMITS.items + 1 }, (_, i) => ({ key: `k${i}`, value: 'v' }));
  assert.ok(validateMetadata(rows).errors.some((e) => e.index === null));
  assert.deepEqual(validateMetadata(rows.slice(0, LIMITS.items)).errors, []);
});

test('API : métadonnées envoyées en PUT avec le jeton', async () => {
  const storage = memoryStorage();
  storage.setItem('mam.session', 'jeton');
  const { impl, calls } = fakeFetch({ 'PUT /assets/a1/metadata': () => ({ body: { id: 'a1', custom_metadata: [{ key: 'k', value: 'v' }] } }) });
  const api = createApi({ storage, fetchImpl: impl });
  const res = await api.setAssetMetadata('a1', [{ key: 'k', value: 'v' }]);
  assert.deepEqual(res.custom_metadata, [{ key: 'k', value: 'v' }]);
  assert.equal(calls[0].init.headers.Authorization, 'Bearer jeton');
  assert.deepEqual(JSON.parse(calls[0].init.body), { items: [{ key: 'k', value: 'v' }] });
});

// --- Ingest : contrôles de saisie, avancement, erreurs de champ renvoyées par l'API --------------
import { fieldErrors } from '../../mam/ui/static/js/api.js';
import { bitrate, refreshDelay as ingestDelay, validateSource } from '../../mam/ui/static/js/views/ingest.js';

const SRT = { protocol: 'srt', port_min: 9000, port_max: 9003, max_duration_seconds: 43200, max_bytes: null };
const SRT_CAPPED = { ...SRT, max_bytes: 4 * 1024 ** 3 };
const okSource = { name: 'Plateau A', folder_id: 'f1', port: '9000', latency_ms: '120', passphrase: 'phrase-secrete-42', max_minutes: '60', max_gb: '2' };

test('ingest : formulaire valide, puis erreurs par champ', () => {
  assert.deepEqual(validateSource(okSource, { creating: true, protocol: SRT }), {});
  const e = validateSource({ ...okSource, name: ' ', folder_id: '', port: '8999', latency_ms: '5', passphrase: 'court',
    max_minutes: '800', max_gb: '5' }, { creating: true, protocol: SRT_CAPPED });
  assert.deepEqual(Object.keys(e).sort(), ['folder_id', 'latency_ms', 'max_bytes', 'max_duration_seconds', 'name', 'passphrase', 'port']);
  assert.match(validateSource({ ...okSource, passphrase: 'phrase accentuée é' }, { creating: true, protocol: SRT }).passphrase, /ASCII/);
  // modification : phrase vide = conservée ; création : obligatoire
  assert.deepEqual(validateSource({ ...okSource, passphrase: '' }, { creating: false, protocol: SRT }), {});
  assert.ok(validateSource({ ...okSource, passphrase: '' }, { creating: true, protocol: SRT }).passphrase);
});

test('ingest : taille facultative (vide = sans limite), durée jusqu’à 12 h', () => {
  assert.deepEqual(validateSource({ ...okSource, max_gb: '' }, { creating: true, protocol: SRT }), {});
  assert.deepEqual(validateSource({ ...okSource, max_gb: '500' }, { creating: true, protocol: SRT }), {});   // au-delà de 4 Gio
  assert.deepEqual(validateSource({ ...okSource, max_minutes: '720' }, { creating: true, protocol: SRT }), {});
  assert.ok(validateSource({ ...okSource, max_minutes: '721' }, { creating: true, protocol: SRT }).max_duration_seconds);
  assert.ok(validateSource({ ...okSource, max_gb: '0' }, { creating: true, protocol: SRT }).max_bytes);
  assert.ok(validateSource({ ...okSource, max_gb: '' }, { creating: true, protocol: SRT_CAPPED }).max_bytes);  // plafond serveur
});

test('ingest : débit, rythme d’actualisation', () => {
  assert.equal(bitrate({ bytes_received: 1_250_000, duration_seconds: 2 }), '5 Mbit/s');
  assert.equal(bitrate({ bytes_received: 0, duration_seconds: null }), '—');
  assert.equal(ingestDelay([{ state: 'receiving' }], []), 2000);
  assert.equal(ingestDelay([{ state: 'listening' }], [{ status: 'finalizing' }]), 2000);
  assert.equal(ingestDelay([{ state: 'listening' }], [{ status: 'completed' }]), 3000);
  assert.equal(ingestDelay([{ state: 'stopped' }], [{ status: 'completed' }]), 10000);
});

test('API : erreurs de validation rangées par champ', () => {
  assert.deepEqual(fieldErrors({ detail: [{ loc: ['body', 'config', 'port'], msg: 'port hors plage' }, { loc: ['body', 'name'], msg: 'nom' }] }),
    { port: 'port hors plage', name: 'nom' });
  assert.equal(fieldErrors({ detail: 'texte' }), null);
});

// --- Stockage : contrôles de saisie et résumé d'indexation ------------------------------------------
import { scanSummary, validateStorage } from '../../mam/ui/static/js/views/storages.js';

const okSmb = { name: 'NAS', protocol: 'smb', host: 'nas.local', share: 'videos', username: 'mam', password: 'x', folder_id: 'f', scan_interval_minutes: '60' };

test('stockage : formulaire SMB/NFS valide, injections et oublis refusés', () => {
  assert.deepEqual(validateStorage(okSmb, { creating: true }), {});
  assert.deepEqual(validateStorage({ ...okSmb, protocol: 'nfs', share: '/exports/videos', username: '' }, { creating: true }), {});
  const e = validateStorage({ ...okSmb, name: '', host: 'nas,uid=0', share: 'v,rw', username: 'a,b', folder_id: '', scan_interval_minutes: '-1' }, { creating: true });
  assert.deepEqual(Object.keys(e).sort(), ['folder_id', 'host', 'name', 'scan_interval_minutes', 'share', 'username']);
  assert.ok(validateStorage({ ...okSmb, password: '' }, { creating: true }).password);            // création : mot de passe exigé
  assert.equal(validateStorage({ ...okSmb, password: '' }, { creating: false }).password, undefined); // modification : conservé
  assert.ok(validateStorage({ ...okSmb, protocol: 'nfs', share: '/exports/../etc', username: '' }, { creating: true }).share);
});

test('stockage : résumé du dernier scan', () => {
  assert.equal(scanSummary(null), 'Jamais indexé');
  assert.equal(scanSummary({ status: 'running' }), 'Indexation en cours…');
  assert.equal(scanSummary({ status: 'completed', files_seen: 3, added: 2, updated: 0, missing: 1, restored: 0, skipped: 0 }),
    '3 fichiers média vus · 2 ajoutés · 1 absent');
  assert.match(scanSummary({ status: 'failed', error: 'stockage non monté' }), /^Échec : stockage non monté/);
});

// --- Format pivot : état et actions sur la fiche, paramètres ----------------------------------------
import { pivotState } from '../../mam/ui/static/js/views/asset.js';
import { sizeHint } from '../../mam/ui/static/js/views/settings.js';

const PV = { profile: 'mxf_xdcam_hd422', profiles: [{ id: 'mxf_xdcam_hd422', label: 'MXF XDCAM' }, { id: 'mov_prores_422', label: 'ProRes' }] };
const vid = (derivatives = []) => ({ status: 'indexed', derivatives });

test('pivot : générer, relancer, régénérer après un changement de format, droits', () => {
  assert.equal(pivotState(vid(), PV, true).action, 'generate');
  assert.equal(pivotState(vid(), PV, false).action, null);                                // lecture seule
  assert.equal(pivotState(vid(), { ...PV, profile: 'none' }, true).text, 'Aucun format pivot configuré');
  assert.equal(pivotState(vid([{ kind: 'pivot', status: 'failed' }]), PV, true).action, 'retry');
  const old = pivotState(vid([{ kind: 'pivot', status: 'ready', profile: 'mov_prores_422' }]), PV, true);
  assert.ok(old.outdated && old.action === 'regenerate' && old.download && old.text === 'ProRes');
  const same = pivotState(vid([{ kind: 'pivot', status: 'ready', profile: 'mxf_xdcam_hd422', uses_original: true }]), PV, true);
  assert.equal(same.action, null);
  assert.match(same.text, /l’original est déjà au format pivot/);
});

test('pivot : la fiche suit les Paramètres actuels (échecs sans objet masqués, ancien format signalé)', () => {
  const NONE = { ...PV, profile: 'none' };
  const failedOld = { kind: 'pivot', status: 'failed', profile: 'mxf_xdcam_hd422', error: 'espace disque insuffisant' };
  // Pivot désactivé : l'ancien échec n'est plus montré ni relancé.
  const off = pivotState(vid([failedOld]), NONE, true);
  assert.deepEqual([off.derivative, off.status, off.action, off.text], [undefined, null, null, 'Aucun format pivot configuré']);
  // Échec retiré de la page Jobs : idem, et proposition de générer au format actuel.
  const removed = pivotState(vid([{ ...failedOld, removed_at: '2026-12-03T10:00:00Z' }]), PV, true);
  assert.deepEqual([removed.status, removed.action, removed.target], [null, 'generate', 'MXF XDCAM']);
  // Échec dans un autre format que l'actuel : générer au format actuel, pas relancer l'ancien.
  const other = pivotState(vid([{ ...failedOld, profile: 'mov_prores_422' }]), PV, true);
  assert.deepEqual([other.status, other.action], [null, 'generate']);
  // Échec au format actuel, non retiré : relance.
  assert.equal(pivotState(vid([failedOld]), PV, true).action, 'retry');
  // Pivot prêt dans l'ancien format, pivot désactivé : toujours téléchargeable, signalé, pas de régénération.
  const kept = pivotState(vid([{ kind: 'pivot', status: 'ready', profile: 'mxf_xdcam_hd422' }]), NONE, true);
  assert.ok(kept.download && !kept.outdated && kept.action === null);
  assert.equal(kept.note, 'ancien format ; aucun format pivot configuré actuellement');
  const changed = pivotState(vid([{ kind: 'pivot', status: 'ready', profile: 'mov_prores_422' }]), PV, true);
  assert.equal(changed.note, 'ancien format ; format actuel : MXF XDCAM');
  assert.equal(pivotState(vid([{ kind: 'pivot', status: 'ready', profile: 'mxf_xdcam_hd422' }]), PV, true).note, null);
});

test('pivot : estimation d’espace lisible', () => {
  assert.equal(sizeHint(375), '≈ 375 Mo par minute de vidéo (22,5 Go par heure)');
});

// --- Explorateur de dossiers : noms, confirmation des déplacements sensibles --------------------------
import { folderNameError, impactLines, needsConfirmation } from '../../mam/ui/static/js/views/explorer.js';

test('dossiers : noms refusés (vide, /, \\, .., conflit sans casse) et normalisés', () => {
  assert.equal(folderNameError('  Été   2026 ', ['Projets']), null);
  assert.match(folderNameError('   '), /Saisissez/);
  assert.match(folderNameError('a/b'), /interdits/);
  assert.match(folderNameError('a\\b'), /interdits/);
  assert.match(folderNameError('..'), /interdits/);
  assert.match(folderNameError('PROJETS', ['Projets']), /existe déjà/);
  assert.match(folderNameError('x'.repeat(256)), /255/);
});

test('dossiers : confirmation seulement si plusieurs médias ou accès différents', () => {
  const same = { same_access: true, newly_visible: 0, no_longer_visible: 0, level_changed: 0 };
  assert.equal(needsConfirmation(1, same), false);
  assert.equal(needsConfirmation(2, same), true);
  assert.equal(needsConfirmation(1, { ...same, same_access: false, newly_visible: 3 }), true);
  assert.equal(needsConfirmation(1, null), true);                         // impact inconnu : prudence
  assert.deepEqual(impactLines({ same_access: false, newly_visible: 3, no_longer_visible: 1, level_changed: 0 }),
    ['3 personnes pourront le voir alors qu’elles ne le voyaient pas', '1 personne ne pourra plus le voir']);
});

// --- Proxy en cours de création (lecteur du direct) -------------------------------------------------------
import { LIVE_TYPE, mediaSourceFor, parsePlaylist, segmentAt, startIndex } from '../../mam/ui/static/js/liveplayer.js';
import { liveStatusText } from '../../mam/ui/static/js/livepanel.js';
import { liveInfo } from '../../mam/ui/static/js/views/ingest.js';

const LIST = '#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-MAP:URI="init.mp4?access=t"\n'
  + '#EXTINF:2.000,\nseg_00000.m4s?access=t\n#EXTINF:2.000,\nseg_00001.m4s?access=t\n#EXTINF:1.960,\nseg_00002.m4s?access=t\n'
  + '#EXTINF:2.000,\nseg_00003.m4s?access=t\n#EXTINF:2.000,\nseg_00004.m4s?access=t\n';

test('proxy en direct : liste HLS lue, segment par instant, départ près du direct', () => {
  const p = parsePlaylist(LIST);
  assert.equal(p.init, 'init.mp4?access=t');
  assert.equal(p.segments.length, 5);
  assert.equal(p.ended, false);
  assert.ok(Math.abs(p.total - 9.96) < 1e-9);
  assert.deepEqual(p.segments[2], { uri: 'seg_00002.m4s?access=t', duration: 1.96, start: 4 });
  assert.equal(segmentAt(p.segments, 0), 0);
  assert.equal(segmentAt(p.segments, 5.5), 2);
  assert.equal(segmentAt(p.segments, 5.97), 3);
  assert.equal(segmentAt(p.segments, 99), 4);
  assert.equal(startIndex(p), 2);                                   // ≈ 3 segments de retard sur le direct
  assert.equal(startIndex(p, { atLiveEdge: false }), 0);
  const ended = parsePlaylist(`${LIST}#EXT-X-ENDLIST\n`);
  assert.equal(ended.ended, true);
  assert.equal(startIndex(ended), 0);                               // terminé : lecture depuis le début
  assert.deepEqual(parsePlaylist('#EXTM3U\n'), { init: null, segments: [], ended: false, total: 0 });
});

test('proxy en direct : navigateur sans Media Source → lecture déclarée impossible', () => {
  assert.equal(mediaSourceFor({}), null);
  assert.equal(mediaSourceFor({ MediaSource: { isTypeSupported: () => false } }), null);
  const MS = { isTypeSupported: (t) => t === LIVE_TYPE };
  assert.deepEqual(mediaSourceFor({ MediaSource: MS }), { MS, managed: false });
  assert.deepEqual(mediaSourceFor({ ManagedMediaSource: MS, MediaSource: {} }), { MS, managed: true });   // Safari iOS
  assert.match(LIVE_TYPE, /avc1\.64/);                               // H.264 High
});

test('proxy en direct : états affichés, jamais « lisible » sans segment publié', () => {
  assert.equal(liveInfo({ live_status: 'pending' }).watch, false);
  assert.equal(liveInfo({ live_status: 'live', live_segments: 0 }).watch, false);
  assert.deepEqual(liveInfo({ live_status: 'live', live_segments: 3, live_duration_seconds: 6 }), { text: 'Proxy en direct : 0 min 06 s lisibles', watch: true });
  assert.equal(liveInfo({ live_status: 'complete', live_segments: 4 }).watch, true);
  assert.equal(liveInfo({ live_status: 'failed', live_segments: 0, live_error: 'x' }).watch, false);
  assert.equal(liveInfo({ live_status: 'replaced', live_segments: 0 }).text, null);
  assert.equal(liveInfo({ live_status: null }).text, null);
  assert.match(liveStatusText({ state: 'live', latency: 7.4 }), /En direct · retard d’environ 7 s/);
  assert.match(liveStatusText({ state: 'ended' }), /proxy définitif/);
  assert.match(liveStatusText({ state: 'replaced' }), /Proxy définitif prêt/);
  assert.match(liveStatusText({ state: 'unsupported', message: 'MSE absent' }), /MSE absent/);
});

// --- Refonte UI : thème, lecteur (timecode, raccourcis), médias (filtres, sélection), jobs, formats --------
import { resolveTheme } from '../../mam/ui/static/js/theme.js';
import { formatTimecode, parseFps, playerKeyAction, stepVolume, volumeIcon } from '../../mam/ui/static/js/player.js';
import { parseTimecode, rangeDuration, rangeProblem } from '../../mam/ui/static/js/subclips.js';
import { bufferedEnd, percent, snapToFrame } from '../../mam/ui/static/js/markers.js';
import { clipText } from '../../mam/ui/static/js/send.js';
import { activeFilters, moveSelection, parseBools } from '../../mam/ui/static/js/views/library.js';
import { workflowsBadge } from '../../mam/ui/static/js/jobs-count.js';
import { jobsBadge, retryable } from '../../mam/ui/static/js/views/jobs.js';
import { formatClock, formatElapsed, formatRelative } from '../../mam/ui/static/js/format.js';

test('thème : sombre par défaut, clair au choix, auto selon le système', () => {
  assert.equal(resolveTheme(undefined), 'dark');
  assert.equal(resolveTheme('light'), 'light');
  assert.equal(resolveTheme('auto', true), 'light');
  assert.equal(resolveTheme('auto', false), 'dark');
  assert.equal(resolveTheme('n’importe quoi'), 'dark');
});

test('lecteur : cadence lue dans les métadonnées, timecode SMPTE', () => {
  assert.equal(parseFps({ streams: [{ codec_type: 'video', r_frame_rate: '30000/1001' }] }), 29.97);
  assert.equal(parseFps({ streams: [{ codec_type: 'audio' }, { codec_type: 'video', r_frame_rate: '25/1' }] }), 25);
  assert.equal(parseFps({ streams: [{ codec_type: 'video' }] }), null);           // média indexé avant : inconnu
  assert.equal(parseFps({ streams: [{ codec_type: 'video', r_frame_rate: '0/0' }] }), null);
  assert.equal(parseFps(null), null);
  assert.equal(formatTimecode(0, 25), '00:00:00:00');
  assert.equal(formatTimecode(1.04, 25), '00:00:01:01');
  assert.equal(formatTimecode(3725.5, 25), '01:02:05:12');
  assert.equal(formatTimecode(1 / 29.97 * 31, 29.97), '00:00:01:01');             // base 30 images
  assert.equal(formatTimecode(-3, 25), '00:00:00:00');
});

test('lecteur : raccourcis de montage', () => {
  assert.deepEqual(playerKeyAction(' '), { type: 'toggle' });
  assert.deepEqual(playerKeyAction('k'), { type: 'toggle' });
  assert.deepEqual(playerKeyAction('j'), { type: 'seek', value: -5 });
  assert.deepEqual(playerKeyAction('L'), { type: 'seek', value: 5 });
  assert.deepEqual(playerKeyAction('ArrowRight'), { type: 'frame', value: 1 });
  assert.deepEqual(playerKeyAction('ArrowLeft', true), { type: 'seek', value: -1 });
  assert.deepEqual(playerKeyAction('Home'), { type: 'start' });
  assert.deepEqual(playerKeyAction('m'), { type: 'mute' });
  assert.equal(playerKeyAction('x'), null);
  assert.deepEqual(playerKeyAction('i'), { type: 'mark', value: 'in' });
  assert.deepEqual(playerKeyAction('o'), { type: 'mark', value: 'out' });
  assert.deepEqual(playerKeyAction('O'), { type: 'mark', value: 'out' });          // verrouillage majuscules
  assert.deepEqual(playerKeyAction('I', true), { type: 'goto', value: 'in' });
  assert.deepEqual(playerKeyAction('f'), { type: 'fullscreen' });
  assert.deepEqual(playerKeyAction('O', true), { type: 'goto', value: 'out' });
});

test('lecteur : volume au clavier (↑ / ↓ par pas de 5 %), icône du son, partie chargée de la barre', () => {
  assert.deepEqual(playerKeyAction('ArrowUp'), { type: 'volume', value: 0.05 });
  assert.deepEqual(playerKeyAction('ArrowDown'), { type: 'volume', value: -0.05 });
  assert.equal(stepVolume(0.5, 0.05), 0.55);
  assert.equal(stepVolume(0.98, 0.05), 1);                         // borné à 100 %
  assert.equal(stepVolume(0.02, -0.05), 0);                        // borné à 0
  assert.equal(stepVolume(0.333, 0.05), 0.4);                      // recalé sur le pas de 5 %
  assert.equal(volumeIcon(0.8, false), 'volume');
  assert.equal(volumeIcon(0.3, false), 'volume-low');
  assert.equal(volumeIcon(0.8, true), 'muted');
  assert.equal(volumeIcon(0, false), 'muted');
  assert.equal(bufferedEnd([[0, 12], [30, 45]], 5), 12);           // plage qui contient la position
  assert.equal(bufferedEnd([[0, 12], [30, 45]], 31), 45);
  assert.equal(bufferedEnd([[0, 12]], 20), 20);                    // hors plage chargée : rien devant
  assert.equal(bufferedEnd(null, 3), 3);
  const ranges = { length: 1, start: () => 2, end: () => 9 };      // TimeRanges du navigateur
  assert.equal(bufferedEnd(ranges, 4), 9);
});

test('subclips : timecode saisi ↔ secondes (même image à l’affichage), segment validé comme par l’API', () => {
  assert.equal(parseTimecode('00:00:01:06', 25), 1.24);
  assert.equal(parseTimecode(' 01:02:03:24 ', 25), 3723.96);
  assert.equal(parseTimecode('00:00:01:25', 25), null);               // image hors cadence
  assert.equal(parseTimecode('1:2:3', 25), null);
  assert.equal(parseTimecode('', 25), null);
  for (const fps of [25, 29.97, 50, 23.976]) {                          // aller-retour image par image
    for (const tc of ['00:00:00:01', '00:00:10:07', '00:59:59:12']) assert.equal(formatTimecode(parseTimecode(tc, fps), fps), tc);
  }
  assert.equal(rangeProblem(1, 2, 60), null);
  assert.equal(rangeProblem(null, 2, 60).field, 'in');
  assert.equal(rangeProblem(2, 2.02, 60, 25).field, 'out');             // moins d'une image
  assert.equal(rangeProblem(2, 2.04, 60, 25), null);
  assert.match(rangeProblem(10, 61, 60).text, /durée/);
  assert.equal(rangeProblem(10, 61, null), null);                       // durée inconnue : l'API tranche
  assert.equal(rangeDuration(1, 3, 25), '00:00:02:00');
  assert.equal(rangeDuration(1.24, 2.48, 25), '00:00:01:06');
  assert.equal(rangeDuration(3, 1, 25), '—');
  assert.equal(rangeDuration(null, 1, 25), '—');
  assert.equal(snapToFrame(1.239, 25), 1.2);                        // début de l'image affichée
  assert.equal(snapToFrame(1.24, 25), 1.24);
  assert.equal(formatTimecode(snapToFrame(10.0101, 29.97), 29.97), formatTimecode(10.0101, 29.97));
  assert.equal(snapToFrame(-3, 25), 0);
  assert.equal(snapToFrame(99, 25, 60), 60);
  assert.equal(percent(15, 60), 25);
  assert.equal(percent(90, 60), 100);
  assert.equal(percent(5, 0), 0);
  assert.equal(clipText({ clip_in: null }), null);
  assert.equal(clipText({ clip_in: 1.24, clip_out: 2.48, clip_title: 'Lancement' }, 25), 'subclip « Lancement » : 00:00:01:06 → 00:00:02:12');
});

test('médias : filtres actifs retirables, sélection au clavier bornée', () => {
  assert.deepEqual(activeFilters({ q: 'mire', type: 'video', status: 'failed', sort: 'newest', folder: 'f1' }),
    [{ key: 'q', label: '« mire »' }, { key: 'type', label: 'Vidéo' }, { key: 'status', label: 'En échec' }, { key: 'sort', label: 'Plus récents' }]);
  assert.deepEqual(activeFilters({}), []);
  assert.equal(moveSelection(-1, 'ArrowDown', 3), 0);
  assert.equal(moveSelection(2, 'ArrowDown', 3), 2);
  assert.equal(moveSelection(0, 'ArrowUp', 3), 0);
  assert.equal(moveSelection(1, 'End', 3), 2);
  assert.equal(moveSelection(2, 'Home', 3), 0);
  assert.equal(moveSelection(0, 'ArrowDown', 0), -1);
});

test('jobs : pastille de navigation, échecs relançables', () => {
  assert.deepEqual(jobsBadge({ failed: 2, processing: 1 }), { text: '2', kind: 'failed', label: '2 jobs en échec' });
  assert.deepEqual(jobsBadge({ failed: 0, processing: 1, pending: 2 }), { text: '3', kind: 'busy', label: '3 jobs en cours ou en attente' });
  assert.equal(jobsBadge({ failed: 0, processing: 0, pending: 0, ready: 9 }), null);
  assert.equal(jobsBadge(null), null);
  assert.deepEqual(workflowsBadge({ failed: 2, processing: 3, pending: 1 }), { text: '4', kind: 'busy', label: '4 jobs en cours ou en attente' });
  assert.equal(workflowsBadge({ failed: 2, processing: 0, pending: 0 }).kind, 'failed');
  assert.equal(workflowsBadge(undefined), null);
  const items = [{ status: 'failed', can_retry: true }, { status: 'failed', can_retry: false }, { status: 'ready', can_retry: false }];
  assert.equal(retryable(items).length, 1);
});

test('formats : durée compacte et date relative', () => {
  assert.equal(formatClock(3), '0:03');
  assert.equal(formatClock(725), '12:05');
  assert.equal(formatClock(3723), '1:02:03');
  assert.equal(formatClock(null), '—');
  const now = Date.parse('2026-11-26T12:00:00Z');
  assert.equal(formatElapsed('2026-11-26T11:55:40Z', now), '4 min');     // « depuis 4 min », jamais « depuis il y a… »
  assert.equal(formatElapsed('2026-11-26T11:59:50Z', now), '10 s');
  assert.equal(formatElapsed('2026-11-23T10:00:00Z', now), '3 j 2 h');
  assert.equal(formatRelative('2026-11-26T11:59:50Z', now), 'à l’instant');
  assert.equal(formatRelative('2026-11-26T11:57:00Z', now), 'il y a 3 minutes');
  assert.equal(formatRelative('2026-11-26T09:00:00Z', now), 'il y a 3 heures');
  assert.equal(formatRelative('2026-11-24T12:00:00Z', now), 'avant-hier');
  assert.equal(formatRelative(null, now), '—');
});

test('dates de l’API : sans fuseau = UTC', async () => {
  const { parseApiDate } = await import('../../mam/ui/static/js/format.js');
  assert.equal(parseApiDate('2026-11-26T12:00:00').toISOString(), '2026-11-26T12:00:00.000Z');
  assert.equal(parseApiDate('2026-11-26T12:00:00+01:00').toISOString(), '2026-11-26T11:00:00.000Z');
  assert.equal(parseApiDate('2026-11-26T12:00:00Z').toISOString(), '2026-11-26T12:00:00.000Z');
  assert.ok(Number.isNaN(parseApiDate(null).getTime()));
});

test('menu contextuel : relance proxy/vignette selon droits, type et état ; plan selon le dérivé actuel', async () => {
  const { regenAvailability, regenPlan, jobStatusText } = await import('../../mam/ui/static/js/regenerate.js');
  const edit = { rights: ['read', 'edit'] };
  const read = { rights: ['read'] };
  const video = { title: 'Reportage', mime_type: 'video/mp4', status: 'indexed' };
  const image = { title: 'Photo', mime_type: 'image/jpeg', status: 'indexed' };
  assert.equal(regenAvailability(video, edit, 'proxy').disabled, false);
  assert.equal(regenAvailability(video, edit, 'thumbnail').disabled, false);
  assert.match(regenAvailability(video, read, 'proxy').hint, /Modification/);
  assert.match(regenAvailability(video, null, 'thumbnail').hint, /Modification/);
  assert.match(regenAvailability(image, edit, 'proxy').hint, /vidéos uniquement/);
  assert.equal(regenAvailability(image, edit, 'thumbnail').disabled, false);
  assert.equal(regenAvailability({ ...video, mime_type: 'application/mxf' }, edit, 'proxy').disabled, false);
  assert.equal(regenAvailability({ ...video, mime_type: 'video/quicktime' }, edit, 'proxy').disabled, false);
  assert.match(regenAvailability({ ...video, status: 'failed' }, edit, 'proxy').hint, /indexation/);
  assert.equal(regenPlan(undefined), 'launch');
  assert.equal(regenPlan({ status: 'failed' }), 'launch');
  assert.equal(regenPlan({ status: 'ready' }), 'confirm');
  assert.equal(regenPlan({ status: 'pending' }), 'busy');
  assert.equal(regenPlan({ status: 'processing' }), 'busy');
  assert.match(jobStatusText({ kind: 'proxy', status: 'pending' }, 'X'), /en attente d’un emplacement de transcodage \(tous les emplacements sont occupés\)/);
  assert.equal(jobStatusText({ kind: 'proxy', status: 'processing', progress: 40 }, 'X'), 'Le proxy vidéo de « X » : en cours (40 %)…');
  assert.equal(jobStatusText({ kind: 'thumbnail', status: 'ready' }, 'X'), 'La vignette de « X » est prête.');
  assert.equal(jobStatusText({ kind: 'proxy', status: 'failed', error: 'délai' }, 'X'), 'Le proxy vidéo de « X » : échec — délai.');
});

test('renommage : titre normalisé et validé comme par l’API', async () => {
  const { checkTitle, TITLE_MAX } = await import('../../mam/ui/static/js/versions.js');
  assert.deepEqual(checkTitle('  Journal   de 20 h '), { title: 'Journal de 20 h' });
  assert.match(checkTitle('   ').error, /Saisissez/);
  assert.match(checkTitle('x'.repeat(TITLE_MAX + 1)).error, /dépasse 255/);
  assert.deepEqual(checkTitle('x'.repeat(TITLE_MAX)), { title: 'x'.repeat(TITLE_MAX) });
});

test('stockage : adresse, états de connexion et d’indexation, actions sans ambiguïté, résultat de test', async () => {
  const { storageAddress, connectionState, indexState, indexActions, testResultText, scanSummary: summary } = await import('../../mam/ui/static/js/views/storages.js');
  assert.equal(storageAddress('smb', 'nas.local', '/videos/'), '//nas.local/videos');
  assert.equal(storageAddress('nfs', 'nas', '/exports/v'), 'nas:/exports/v');
  assert.equal(storageAddress('smb', '', ''), '//serveur/partage');
  const base = { enabled: true, state: 'mounted', scan_paused: false, scan_interval_minutes: 0, last_scan: null };
  assert.equal(connectionState({ ...base, enabled: false }), 'disabled');
  assert.equal(indexState(base), 'never');
  assert.deepEqual(indexActions(base).map((a) => a.label), ['Indexer maintenant']);
  assert.deepEqual(indexActions({ ...base, scan_interval_minutes: 60 }).map((a) => a.id), ['scan', 'pause']);
  const running = { ...base, last_scan: { status: 'running', files_seen: 1200, added: 3 } };
  assert.equal(indexState(running), 'running');
  assert.deepEqual(indexActions(running).map((a) => a.id), ['pause']);
  assert.equal(summary(running.last_scan), 'Indexation en cours : 1 200 fichiers média examinés, 3 ajoutés…');
  const paused = { ...base, scan_paused: true, last_scan: { status: 'cancelled', files_seen: 2, added: 2, updated: 0, missing: 0, restored: 0, skipped: 0 } };
  assert.equal(indexState(paused), 'paused');
  assert.deepEqual(indexActions(paused).map((a) => [a.id, a.label]), [['resume', 'Reprendre l’indexation']]);
  assert.equal(indexActions({ ...paused, state: 'error' })[0].disabled, true);            // non connecté : action désactivée
  assert.equal(indexActions({ ...base, last_scan: { status: 'failed' } })[0].label, 'Relancer l’indexation');
  assert.match(summary(paused.last_scan), /^Interrompue \(pause\) · 2 fichiers/);
  assert.equal(testResultText({ ok: true, entries: 3, total_bytes: 4e12, free_bytes: 1e12, writable: true }),
    `Connexion réussie · 3 éléments à la racine · ${formatBytes(1e12)} libres sur ${formatBytes(4e12)} · écriture vérifiée`);
  assert.equal(testResultText({ ok: false, message: 'accès refusé' }), 'Connexion impossible : accès refusé');
});

test('ingest : port libre proposé, phrase secrète générée, format pivot, part des limites', async () => {
  const { freePort, generatePassphrase, pivotText } = await import('../../mam/ui/static/js/views/ingest.js');
  assert.equal(freePort([{ listen_port: 9000 }, { listen_port: 9001 }], SRT), 9002);
  assert.equal(freePort([], SRT), 9000);
  const p = generatePassphrase((n) => Uint32Array.from({ length: n }, (_, i) => i));
  assert.equal(p.length, 32);
  assert.ok(/^[\x20-\x7e]+$/.test(p) && !/[0O1lI]/.test(p));                 // ASCII, sans caractère ambigu
  assert.deepEqual(validateSource({ ...okSource, passphrase: generatePassphrase() }, { creating: true, protocol: SRT }), {});
  const settings = { profile: 'mxf_xdcam_hd422', auto: true, profiles: [{ id: 'mxf_xdcam_hd422', label: 'MXF XDCAM HD422' }] };
  assert.equal(pivotText(settings), 'MXF XDCAM HD422 — généré automatiquement après la réception');
  assert.equal(pivotText({ ...settings, auto: false }), 'MXF XDCAM HD422 — généré à la demande depuis la fiche');
  assert.match(pivotText({ profile: 'none' }), /désactivé/);
});

test('format pivot : libellé et résumé court de la décision', async () => {
  const { decisionLabel, decisionDetail } = await import('../../mam/ui/static/js/decision.js');
  const convert = { outcome: 'convert', criteria: [{ label: 'Conteneur', ok: false, expected: 'MXF OP1a', actual: 'mp4' },
    { label: 'Codec vidéo', ok: false }, { label: 'Résolution', ok: true }] };
  assert.equal(decisionLabel(convert), 'Conversion nécessaire');
  assert.equal(decisionDetail(convert), 'conteneur, codec vidéo');
  assert.equal(decisionLabel({ outcome: 'conform', criteria: [] }), 'Conforme — transcodage ignoré');
  assert.equal(decisionDetail({ outcome: 'conform', criteria: [{}, {}, {}] }), '3 critères vérifiés');
  assert.equal(decisionLabel(null), null);
});

test('stockage : surveillance (watch folder), intervalle et détails affichés', async () => {
  const { intervalText, watchDetails, WATCH_STATES, scanSummary: summary } = await import('../../mam/ui/static/js/views/storages.js');
  assert.equal(intervalText(60), '1 min');
  assert.equal(intervalText(120), '2 min');
  assert.equal(intervalText(5400), '1 h 30 min');
  assert.equal(intervalText(3600), '1 h');
  assert.deepEqual(watchDetails({ watch: { state: 'off' } }), []);
  assert.deepEqual(watchDetails({ watch: { state: 'active', interval_seconds: 120, pending_files: 0, unreadable: [] } }), ['Scan toutes les 2 min']);
  const d = watchDetails({ watch: { state: 'active', interval_seconds: 300, pending_files: 1, unreadable: ['a.mxf'] } });
  assert.equal(d[1], '1 fichier en attente de fin de copie (indexé dès que taille et date ne changent plus)');
  assert.match(d[2], /^1 fichier illisible/);
  for (const k of ['off', 'active', 'scanning', 'paused', 'interrupted']) assert.ok(WATCH_STATES[k]);
  assert.match(summary({ status: 'completed', files_seen: 3, added: 1, pending: 2 }), /1 ajouté · 2 en attente de fin de copie/);
});

test('métadonnées descriptives : validation, affichage, clés et filtres', async () => {
  const { validateFields, formatFieldValue, parseTags } = await import('../../mam/ui/static/js/fields.js');
  const { slugify, parseChoices } = await import('../../mam/ui/static/js/fields-admin.js');
  const { activeFilters: filters, hasMetaFilters } = await import('../../mam/ui/static/js/views/library.js');
  const defs = [{ key: 'description', type: 'textarea', required: true }, { key: 'tags', type: 'tags' },
    { key: 'shot_date', type: 'date' }, { key: 'n', type: 'number' }, { key: 'statut', type: 'choice', choices: ['Libre'] },
    { key: 'old', type: 'text', active: false }];
  const ok = validateFields(defs, { description: ' Sujet ', tags: 'Sport, sport, JT', shot_date: '2026-09-01', n: '3,5', statut: 'Libre', old: 'x' });
  assert.deepEqual(ok, { values: { description: 'Sujet', tags: ['Sport', 'JT'], shot_date: '2026-09-01', n: '3.5', statut: 'Libre' }, errors: {} });
  const ko = validateFields(defs, { description: '', n: 'douze', statut: 'Autre', tags: Array.from({ length: 31 }, (_, i) => `t${i}`).join(',') });
  assert.deepEqual(Object.keys(ko.errors).sort(), ['description', 'n', 'statut', 'tags']);
  assert.equal(formatFieldValue({ type: 'date' }, '2026-09-01'), '1 septembre 2026');
  assert.equal(formatFieldValue({ type: 'tags' }, ['a', 'b']), 'a, b');
  assert.equal(formatFieldValue({ type: 'text' }, ''), '—');
  assert.deepEqual(parseTags(' a ,, b  c, A'), ['a', 'b c']);
  assert.equal(slugify('N° de sujet'), 'n_de_sujet');
  assert.equal(slugify('Émission / Cœur'), 'emission_coeur');
  assert.equal(slugify('2e partie'), 'champ_2e_partie');
  assert.deepEqual(parseChoices('Libre\n\n Restreint \n'), ['Libre', 'Restreint']);
  assert.deepEqual(filters({ tag: 'Sport', shot_to: '2026-09-30', field: 'statut=Libre' }, { statut: 'Statut' }).map((f) => f.label),
    ['Mot-clé : Sport', 'Tournage jusqu’au 30/09/2026', 'Statut : Libre']);
  assert.equal(hasMetaFilters({ q: 'x' }), false);
  assert.equal(hasMetaFilters({ programme: 'JT' }), true);
});

test('groupes : origine des droits et règles affichées', async () => {
  const { sourceText, RULE_TEXT, LEVEL_LABELS, RULES_HELP } = await import('../../mam/ui/static/js/access.js');
  assert.equal(sourceText({ kind: 'group', group_name: 'Rédaction', role: 'editor', inherited: true, granted_on_name: 'Actualités' }),
    'Groupe Rédaction : Modification, hérité de « Actualités »');
  assert.equal(sourceText({ kind: 'direct', role: 'none', inherited: false }), 'Accès direct : Interdit');
  for (const k of ['admin', 'single', 'union', 'direct_forbidden']) assert.ok(RULE_TEXT[k]);
  assert.deepEqual(Object.keys(LEVEL_LABELS), ['forbidden', 'read_only', 'modify']);
  assert.equal(RULES_HELP.length, 4);
});

test('fiche : une seule commande de relance par échec (barre d’actions pour l’indexation, ligne du job sinon)', () => {
  const derivFailed = { status: 'indexed', derivatives: [{ kind: 'proxy', status: 'failed' }] };
  assert.equal(canRetry(derivFailed), true);              // relance possible (ligne « Traitements », jobs, menu contextuel)
  assert.equal(showAssetRetry(derivFailed), false);       // mais pas de bouton global en double sur la fiche
  assert.equal(showAssetRetry({ status: 'failed', derivatives: [] }), true);   // échec d'indexation : bouton global
  assert.equal(showAssetRetry({ status: 'indexed', derivatives: [] }), false);
});

test('identité Theia : contrastes WCAG AA des couleurs du thème (sombre et clair), lus dans app.css', async () => {
  const { readFileSync } = await import('node:fs');
  const css = readFileSync(new URL('../../mam/ui/static/css/app.css', import.meta.url), 'utf8');
  const block = (selector) => {
    const start = css.indexOf(selector);
    const body = css.slice(css.indexOf('{', start) + 1, css.indexOf('\n}', start));
    return Object.fromEntries([...body.matchAll(/--([a-z0-9-]+):\s*(#[0-9a-f]{6})/gi)].map((m) => [m[1], m[2]]));
  };
  const lum = (hex) => {
    const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  const dark = block(':root, :root[data-theme="dark"]');
  const light = { ...dark, ...block(':root[data-theme="light"]') };
  // [premier plan, fond, seuil] : texte 4,5:1 ; logo (élément graphique) 3:1
  const pairs = [['text', 'bg', 4.5], ['text', 'surface', 4.5], ['muted', 'surface', 4.5], ['muted', 'surface-2', 4.5],
    ['faint', 'surface', 4.5], ['primary', 'bg', 4.5], ['primary', 'surface', 4.5], ['primary-text', 'primary-strong', 4.5],
    ['text', 'primary-soft', 4.5], ['info', 'info-bg', 4.5], ['ok', 'ok-bg', 4.5], ['warn', 'warn-bg', 4.5], ['err', 'err-bg', 4.5],
    ['danger-text', 'danger-strong', 4.5], ['danger', 'surface', 4.5], ['brand-ember', 'hero-bg', 3], ['brand-ember', 'surface', 3],
    ['brand-silver', 'surface', 3], ['field-border', 'bg', 3], ['field-border', 'surface', 3], ['focus', 'bg', 3], ['focus', 'surface', 3]];
  for (const [name, theme] of [['sombre', dark], ['clair', light]]) {
    for (const [fg, bg, min] of pairs) {
      assert.ok(theme[fg] && theme[bg], `${name} : jeton --${fg} ou --${bg} absent`);
      const r = ratio(theme[fg], theme[bg]);
      assert.ok(r >= min, `${name} : --${fg} sur --${bg} = ${r.toFixed(2)} < ${min}`);
    }
  }
  // couleurs d'état distinctes de la couleur d'action ; la braise de l'identité n'est jamais une couleur d'état
  for (const theme of [dark, light]) {
    assert.notEqual(theme.info, theme.primary);
    for (const state of ['ok', 'warn', 'err', 'info', 'live']) assert.notEqual(theme['brand-ember'], theme[state]);
  }
});

test('identité Theia : nom, logo et décor de l’écran de connexion', async () => {
  const { PRODUCT_NAME } = await import('../../mam/ui/static/js/auth-layout.js');
  const { LOGO_SHAPES } = await import('../../mam/ui/static/js/icons.js');
  assert.equal(PRODUCT_NAME, 'Theia');
  const css = readFileSync(new URL('../../mam/ui/static/css/app.css', import.meta.url), 'utf8');
  for (const img of ['planete', 'theia', 'orbite', 'etoiles']) {
    assert.ok(css.includes(`url("../img/${img}.png")`), img);
    assert.ok(readFileSync(new URL(`../../mam/ui/static/img/${img}.png`, import.meta.url)).length < 400_000, img);
  }
  // Orbite et Theia entières à l'écran, sans toucher le formulaire (41 % de la largeur, à droite) : rayon 25vw au plus, centre à 29,5 %.
  assert.match(css, /--r: min\(38vh, 25vw\); --x: 29\.5%/);
  assert.ok(29.5 + 25 * (1 + .27 / 2) < 59 && 29.5 - 25 * (1 + .27 / 2) > 0);
  // planète Theia, croissant éclairé, Lune plus petite que la planète
  assert.ok(LOGO_SHAPES.crescent.startsWith('M') && LOGO_SHAPES.planet.r > LOGO_SHAPES.moon.r);
});

// --- Send to : contrôles et libellés ------------------------------------------------------------------
test('send to : nom de fichier contrôlé comme par l’API, libellés de la source et des destinations', async () => {
  const { filenameProblem, sourceText, targetLabel, qcSummary, MODE_LABELS } = await import('../../mam/ui/static/js/send.js');
  assert.equal(filenameProblem('JT 13h - ouverture.mxf'), null);
  assert.equal(filenameProblem('Sujet été (v2).mxf'), null);
  for (const bad of ['', '   ', '.cache', 'a/b.mxf', '..\\x', 'x'.repeat(201)]) assert.ok(filenameProblem(bad), bad);
  assert.equal(sourceText({ label: 'PAD HD CST-RT-040 v1.2', text: 'Copie sans transcodage si conforme.' }),
    'Livraison au profil PAD HD CST-RT-040 v1.2. Copie sans transcodage si conforme.');
  assert.match(targetLabel({ name: 'Playout A', protocol: 'smb', state: 'mounted', free_bytes: 2 * 1024 ** 3 }), /^Playout A — SMB · 2/);
  assert.match(targetLabel({ name: 'Playout B', protocol: 'nfs', state: 'error', free_bytes: null }), /non monté/);
  assert.equal(qcSummary(null), null);
  assert.equal(qcSummary({ conform: true, checks: [{ ok: true }, { ok: true }] }), 'Conforme : 2 contrôles réussis');
  assert.equal(qcSummary({ conform: false, checks: [{ ok: true, label: 'Vidéo' }, { ok: false, label: 'Niveaux vidéo (EBU R 103)' }] }),
    'Non conforme : Niveaux vidéo (EBU R 103)');
  assert.match(MODE_LABELS.copy, /sans transcodage/);
});

test('stockages : mode playout (étiquette ply) dans le formulaire', async () => {
  const { MODES, storageMode, storageTags } = await import('../../mam/ui/static/js/views/storages.js');
  assert.deepEqual(MODES.map(([v]) => v), ['ro', 'rw', 'ply']);
  assert.equal(storageMode(null), 'ro');
  assert.equal(storageMode({ read_only: true }), 'ro');
  assert.equal(storageMode({ read_only: false }), 'rw');
  assert.equal(storageMode({ read_only: false, playout: true, tags: ['ply'] }), 'ply');
  assert.deepEqual(storageTags(['archive'], true), ['archive', 'ply']);
  assert.deepEqual(storageTags(['archive', 'ply'], false), ['archive']);
  assert.deepEqual(storageTags(undefined, true), ['ply']);
});

test('stockages : conséquences annoncées avant suppression (médias retirés de Theia, fichiers du partage conservés)', async () => {
  const { deleteConsequences } = await import('../../mam/ui/static/js/views/storages.js');
  const indexed = deleteConsequences({ assets: 3, playout: false });
  assert.match(indexed[0], /^3 médias indexés depuis ce stockage sont retirés de Theia/);
  assert.ok(indexed.some((c) => c.includes('Aucun fichier n’est supprimé sur le serveur SMB/NFS')));
  assert.match(deleteConsequences({ assets: 1 })[0], /^1 média indexé depuis ce stockage est retiré/);
  const arch = deleteConsequences({ assets: 5, archives: 2 });
  assert.match(arch[0], /^ATTENTION : ce stockage contient 2 originaux archivés\. .*restaurez-les d’abord\.$/);
  assert.match(arch[1], /^5 médias indexés/);
  assert.match(deleteConsequences({ assets: 0 })[0], /Aucun média/);
  assert.match(deleteConsequences({ assets: 0, playout: true })[0], /historique des envois/);
});

test('ingest : stockages proposés (pas ply, lecture et écriture confirmées), stockage actuel conservé', async () => {
  const { ingestTargets } = await import('../../mam/ui/static/js/views/ingest.js');
  const list = [{ id: 'a', ingest_target: true }, { id: 'p', ingest_target: false, playout: true }, { id: 'u', ingest_target: false },
    { id: 'r', ingest_target: false, read_only: true }];
  assert.deepEqual(ingestTargets(list).map((x) => x.id), ['a']);
  assert.deepEqual(ingestTargets(list, 'u').map((x) => x.id), ['a', 'u']);     // déjà affecté : affiché « à changer »
  assert.deepEqual(ingestTargets(list, 'p').map((x) => x.id), ['a']);          // un stockage ply n'est jamais proposé
});

test('stockages : droits constatés affichés', async () => {
  const { accessText } = await import('../../mam/ui/static/js/views/storages.js');
  assert.match(accessText({ access: null }), /^non confirmés/);
  assert.match(accessText({ access: 'rw', ingest_target: true }), /^lecture et écriture · peut recevoir un ingest$/);
  assert.match(accessText({ access: 'wo' }), /^écriture sans lecture/);
  assert.match(accessText({ access: 'rw', ingest_target: false, ingest_problem: 'non monté sur le nœud worker (accès refusé)' }),
    /· ingest impossible : non monté sur le nœud worker/);
});

test('stockages : état par nœud (Swarm à deux nœuds)', async () => {
  const { nodeLines } = await import('../../mam/ui/static/js/views/storages.js');
  assert.deepEqual(nodeLines({ nodes: [] }), []);
  const lines = nodeLines({ nodes: [
    { node: 'manager', role: 'app', primary: true, state: 'mounted', access: 'rw' },
    { node: 'worker', role: 'media,ingest', primary: false, state: 'error', state_message: 'accès refusé', access: null },
    { node: 'w2', role: 'media', primary: false, state: 'offline', state_message: 'sans nouvelles' },
    { node: 'w3', role: 'media', primary: false, state: 'mounted', access: 'ro' },
  ] });
  assert.deepEqual(lines.map((l) => l.ok), [true, false, false, true]);
  assert.equal(lines[0].text, 'manager (API, indexation) : monté · lecture et écriture');
  assert.equal(lines[1].text, 'worker (FFmpeg, ingest) : erreur — accès refusé');
  assert.match(lines[2].text, /^w2 \(FFmpeg\) : sans nouvelles/);
  assert.match(lines[3].text, /^w3 \(FFmpeg\) : monté · lecture seule/);
});

test('jobs : envois Send to filtrés comme un type de job distinct', async () => {
  const { sendStatusFilter, showSends } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.equal(sendStatusFilter('ready'), 'done');
  assert.equal(sendStatusFilter('failed'), 'failed');
  assert.equal(sendStatusFilter(''), '');
  assert.ok(showSends('') && showSends('send') && !showSends('proxy') && !showSends('pivot'));
});

test('jobs : pastille de navigation comptant aussi les envois Send to', async () => {
  const { mergeCounts, jobsBadge } = await import('../../mam/ui/static/js/views/jobs.js');
  const c = mergeCounts({ failed: 0, processing: 1, pending: 0, ready: 5 }, { failed: 0, processing: 2, pending: 1, done: 3 });
  assert.deepEqual(c, { failed: 0, processing: 3, pending: 1, ready: 8 });
  assert.equal(jobsBadge(c).text, '4');                                   // 3 en cours + 1 en attente
  assert.equal(jobsBadge(mergeCounts({}, { failed: 1 })).kind, 'failed'); // un envoi en échec signalé
  assert.deepEqual(mergeCounts({ failed: 2 }), { failed: 2, processing: 0, pending: 0, ready: 0 });
});

test('send to : libellé du mode « format pivot » (Envoyer quand même)', async () => {
  const { MODE_LABELS } = await import('../../mam/ui/static/js/send.js');
  assert.match(MODE_LABELS.pivot, /format pivot \(produit si nécessaire\)/);
});

test('jobs : erreur affichée une seule fois, jamais répétée', async () => {
  const { splitError, sendErrorText } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.deepEqual(splitError('court'), { head: 'court', tail: '' });
  const long = 'ffmpeg : lanceur : HTTP 422 la liste des arguments dépasse la limite autorisée pour un job de transcodage PAD';
  const { head, tail } = splitError(long);
  assert.equal(head + tail, long);                                             // début + suite = le texte, une fois
  assert.ok(head.length <= 90 && tail.length > 0 && !tail.startsWith(head));
  const qcFail = { error: 'non conforme après transcodage : Niveaux vidéo (EBU R 103) (voir le rapport ; fichier non publié)', qc: { conform: false } };
  assert.match(sendErrorText(qcFail), /^Fichier non publié/);                  // le détail est déjà dans « Conformité »
  assert.equal(sendErrorText({ error: 'écriture refusée sur « NAS1 »', qc: null }), 'écriture refusée sur « NAS1 »');
  assert.equal(sendErrorText({ error: null }), null);
});

test('jobs : étape d’un envoi terminé courte (chemin déjà en « Destination »)', async () => {
  const { sendStepText } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.match(sendStepText({ status: 'done', bytes_done: 32 * 1024 ** 2 }), /^fichier vérifié à destination \(32/);
  assert.equal(sendStepText({ status: 'failed', detail: 'x' }), 'échec');
  assert.equal(sendStepText({ status: 'processing', detail: 'transcodage' }), 'transcodage');
});

test('jobs : adresse de la page conservant les filtres (filtre appliqué sur place)', async () => {
  const { jobsHash } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.equal(jobsHash({}), '#/jobs');
  assert.equal(jobsHash({ status: 'failed' }), '#/jobs?status=failed');
  assert.equal(jobsHash({ status: 'ready', kind: 'proxy', asset: 'a1', page: undefined }), '#/jobs?status=ready&kind=proxy&asset=a1');
  assert.equal(jobsHash({ status: '', kind: 'send' }), '#/jobs?kind=send');
});

test('utilisateurs : filtres, recherche sans accents, actions possibles et mot de passe généré', async () => {
  const { USER_FILTERS, countUsers, filterUsers, generatePassword, userActions } = await import('../../mam/ui/static/js/views/users.js');
  const users = [
    { id: 'a', username: 'chef', email: 'admin@example.org', is_active: true, is_admin: true, must_change_password: false, last_login_at: '2026-11-30T10:00:00Z', groups: [] },
    { id: 'b', username: 'monteur01', email: null, is_active: true, is_admin: false, must_change_password: true, last_login_at: null, groups: [{ id: 'g', name: 'Régie' }] },
    { id: 'c', username: 'ancien@example.org', email: 'ancien@example.org', is_active: false, is_admin: false, must_change_password: false, last_login_at: null, groups: [] },
  ];
  assert.deepEqual(countUsers(users), { all: 3, active: 2, inactive: 1, admin: 1, password: 1, never: 2, directory: 0, missing: 0 });
  assert.equal(USER_FILTERS[0].key, 'all');
  assert.deepEqual(filterUsers(users, { query: 'REGIE' }).map((u) => u.id), ['b']);          // groupe, casse et accents
  assert.deepEqual(filterUsers(users, { query: 'monteur 01' }).map((u) => u.id), ['b']);      // plusieurs mots, sans e-mail
  assert.deepEqual(filterUsers(users, { query: 'admin@example' }).map((u) => u.id), ['a']);    // par e-mail
  assert.deepEqual(filterUsers(users, { filter: 'inactive' }).map((u) => u.id), ['c']);
  assert.deepEqual(filterUsers(users, { filter: 'inconnu' }).length, 3);
  const byKey = (list) => Object.fromEntries(list.map((a) => [a.key, a]));
  const self = byKey(userActions(users[0], { meId: 'a', activeAdmins: 1 }));
  assert.ok(self.delete.disabled && self['toggle-active'].disabled && !self.rights.disabled);
  const lastAdmin = byKey(userActions(users[0], { meId: 'b', activeAdmins: 1 }));
  assert.ok(lastAdmin.delete.disabled && /Dernier administrateur/.test(lastAdmin.delete.hint));
  assert.ok(!byKey(userActions(users[0], { meId: 'b', activeAdmins: 2 })).delete.disabled);
  assert.ok(!byKey(userActions(users[1], { meId: 'a', activeAdmins: 1 })).delete.disabled);
  assert.ok(!byKey(userActions(users[1], { meId: 'a', activeAdmins: 1 })).unlock.disabled);
  assert.ok(byKey(userActions(users[1], { meId: 'x', activeAdmins: 1, meAdmin: false })).unlock.disabled);     // administrateurs seulement
  const pw = generatePassword();
  assert.equal(pw.length, 20);
  assert.match(pw, /^[A-Za-z2-9._-]+$/);
  assert.notEqual(pw, generatePassword());
});

test('utilisateurs : suppression envoyée en DELETE', async () => {
  const { impl, calls } = fakeFetch({ 'DELETE /users/u1': () => ({ status: 204 }) });
  const api = createApi({ fetchImpl: impl, storage: memoryStorage() });
  assert.equal(await api.deleteUser('u1'), null);
  assert.equal(calls[0].init.method, 'DELETE');
});


test('identifiant : règles identiques à l’API, « @ » jamais exigé', async () => {
  const { usernameError, isEmail } = await import('../../mam/ui/static/js/format.js');
  for (const ok of ['jdupont', 'Jean.Dupont', 'monteur_01', 'a@b.fr', 'r-2']) assert.equal(usernameError(ok), null, ok);
  for (const bad of ['', 'x', '-x', 'a b', 'régie', 'a'.repeat(65)]) assert.ok(usernameError(bad), bad);
  assert.ok(isEmail('a@b.fr') && !isEmail('regie'));
});

test('connexion : identifiant envoyé dans « username »', async () => {
  const { impl, calls } = fakeFetch({ 'POST /auth/login': () => ({ body: { access_token: 'mam_sess_x', expires_at: 'x' } }) });
  const api = createApi({ storage: memoryStorage(), fetchImpl: impl });
  await api.login('monteur01', 'pw');
  assert.deepEqual(JSON.parse(calls[0].init.body), { username: 'monteur01', password: 'pw' });
});

test('sélection multiple : état de « tout sélectionner », élagage, compte-rendu sans faux succès', async () => {
  const { pruneSelection, runEach, selectionState, summarizeBulk } = await import('../../mam/ui/static/js/bulk.js');
  const set = new Set(['a', 'b', 'z']);
  assert.equal(selectionState(['a', 'b', 'c'], new Set()), 'none');
  assert.equal(selectionState(['a', 'b', 'c'], set), 'some');
  assert.equal(selectionState(['a', 'b'], set), 'all');
  assert.deepEqual([...pruneSelection(set, ['a', 'c'])], ['a']);            // élément disparu de la liste : décoché
  const ok = summarizeBulk({ succeeded: ['1', '2'], failed: [] }, { verb: 'supprimé', one: 'média', many: 'médias' });
  assert.deepEqual([ok.kind, ok.text], ['ok', '2 médias supprimés.']);
  const part = summarizeBulk({ succeeded: ['1'], failed: [{ id: '2', status: 403, detail: 'droit insuffisant' }] },
    { verb: 'supprimé', one: 'média', many: 'médias', nameOf: (id) => `« m${id} »` });
  assert.equal(part.kind, 'error');
  assert.equal(part.text, 'Opération partielle : 1 média supprimé, 1 échec.');
  assert.deepEqual(part.reasons, ['« m2 » : droit insuffisant']);
  const none = summarizeBulk({ succeeded: [], failed: [{ id: 'x', detail: 'introuvable' }] }, { verb: 'supprimé', one: 'compte', many: 'comptes' });
  assert.equal(none.text, 'Aucun élément supprimé : 1 échec.');
  const moved = summarizeBulk({ succeeded: ['1', '2'], failed: [] }, { verb: 'classé', where: ' dans « Rushes »', one: 'média', many: 'médias' });
  assert.equal(moved.text, '2 médias classés dans « Rushes ».');
  const ran = await runEach(['a', 'b', 'c'], async (id) => { if (id === 'b') { const e = new Error('refusé'); e.status = 403; throw e; } });
  assert.deepEqual(ran, { succeeded: ['a', 'c'], failed: [{ id: 'b', status: 403, detail: 'refusé' }] });   // l'échec n'arrête pas la suite
});

test('suppression groupée : un seul appel POST avec les identifiants', async () => {
  const { impl, calls } = fakeFetch({
    'POST /assets/delete': () => ({ body: { requested: 2, succeeded: ['a'], failed: [{ id: 'b', status: 403, detail: 'x' }] } }),
    'POST /users/delete': () => ({ body: { requested: 1, succeeded: ['u'], failed: [] } }),
  });
  const api = createApi({ storage: memoryStorage(), fetchImpl: impl });
  assert.equal((await api.deleteAssets(['a', 'b'])).failed.length, 1);
  await api.deleteUsers(['u']);
  assert.deepEqual(calls.map((c) => [c.init.method, JSON.parse(c.init.body)]), [['POST', { ids: ['a', 'b'] }], ['POST', { ids: ['u'] }]]);
});

test('sélection multiple : Ctrl/Cmd + clic, Maj + clic (plage, ordre affiché), Ctrl/Cmd + A hors champs de saisie', async () => {
  const { applySelection, clickMode, isSelectAll, rangeIds } = await import('../../mam/ui/static/js/bulk.js');
  const ids = ['a', 'b', 'c', 'd', 'e'];
  assert.deepEqual(rangeIds(ids, 'b', 'd'), ['b', 'c', 'd']);
  assert.deepEqual(rangeIds(ids, 'd', 'b'), ['b', 'c', 'd']);              // vers le haut : même plage
  assert.deepEqual(rangeIds(ids, 'zz', 'c'), ['c']);                       // ancre disparue (page, filtre) : l'élément seul
  const sel = new Set(['e']);
  let anchor = applySelection(sel, ids, 'b', { mode: 'toggle', anchor: null });
  assert.deepEqual([...sel].sort(), ['b', 'e']);                            // les autres restent cochés
  assert.equal(anchor, 'b');
  anchor = applySelection(sel, ids, 'd', { mode: 'range', anchor });
  assert.deepEqual([...sel].sort(), ['b', 'c', 'd', 'e']);
  assert.equal(anchor, 'b');                                                // l'ancre reste pour un autre Maj + clic
  applySelection(sel, ids, 'b', { mode: 'toggle', anchor });
  assert.ok(!sel.has('b') && sel.has('c'));                                 // décocher un élément seul
  const hidden = new Set(['x']);                                            // élément hors de la liste : jamais touché
  applySelection(hidden, ids, 'x', { mode: 'toggle', anchor: null });
  assert.ok(hidden.has('x'));
  const shown = ['c', 'a', 'b'];                                            // autre tri : la plage suit l'ordre affiché
  const s2 = new Set();
  applySelection(s2, shown, 'b', { mode: 'range', anchor: 'c' });
  assert.deepEqual([...s2].sort(), ['a', 'b', 'c']);
  assert.equal(clickMode({ shiftKey: true }), 'range');
  assert.equal(clickMode({ ctrlKey: true }), 'toggle');
  assert.equal(clickMode({ metaKey: true }), 'toggle');
  assert.equal(clickMode({}), null);
  const key = (target, extra = {}) => ({ key: 'a', ctrlKey: true, target, ...extra });
  assert.ok(isSelectAll(key({ tagName: 'TR' })));
  assert.ok(isSelectAll({ key: 'A', metaKey: true, target: { tagName: 'DIV' } }));
  assert.ok(isSelectAll(key({ tagName: 'INPUT', type: 'checkbox' })));       // case de la liste : sélection de la liste
  assert.ok(!isSelectAll(key({ tagName: 'INPUT', type: 'search' })));        // champ de recherche : texte du champ
  assert.ok(!isSelectAll(key({ tagName: 'TEXTAREA' })));
  assert.ok(!isSelectAll(key({ tagName: 'DIV', isContentEditable: true })));
  assert.ok(!isSelectAll({ key: 'a', target: { tagName: 'TR' } }));          // sans Ctrl/Cmd
  assert.ok(!isSelectAll(key({ tagName: 'TR' }, { altKey: true })));
});

test('annuaire AD/LDAP : validation du formulaire, résumé d’exécution, fréquence, action de mot de passe', async () => {
  const { validateLdapForm, runSummary, intervalLabel, runStatusLabel } = await import('../../mam/ui/static/js/views/directory.js');
  const ok = { enabled: true, has_password: true, host: 'dc1.exemple.local', port: 636, base_dn: 'DC=exemple,DC=local',
    bind_dn: 'svc@exemple.local', user_filter: '(&(objectClass=user)(mail=*))', missing_max_percent: 20,
    attributes: { id: 'objectGUID', username: 'sAMAccountName', email: 'mail', groups: 'memberOf' }, group_mappings: [] };
  assert.deepEqual(validateLdapForm(ok), {});
  const bad = validateLdapForm({ ...ok, host: 'ldaps://dc1', port: 0, base_dn: 'exemple', bind_dn: 'svc', user_filter: '(a=b',
    has_password: false, missing_max_percent: 0, attributes: { id: '', username: '', email: '', groups: '' },
    group_mappings: [{ ldap_dn: 'Régie', group_id: '' }] });
  assert.deepEqual(Object.keys(bad).sort(), ['base_dn', 'bind_dn', 'bind_password', 'groups', 'host', 'id', 'map-dn-0', 'map-group-0',
    'missing_max_percent', 'port', 'user_filter', 'username'].sort());
  assert.ok(validateLdapForm({ ...ok, host: 'dc1:636' }).host);
  assert.equal(validateLdapForm({ ...ok, enabled: false, has_password: false }).bind_password, undefined);
  assert.equal(runSummary({ found: 12, created: 2, updated: 1, unchanged: 9, missing: 1, disabled: 0, reactivated: 0, memberships: 3 }),
    '12 comptes lus : 2 comptes créés, 1 mis à jour, 1 absent de l’annuaire, 3 appartenances aux groupes modifiées, 9 inchangés.');
  assert.equal(runSummary({ found: 0, created: 0, updated: 0, unchanged: 0, missing: 0, disabled: 0, reactivated: 0, memberships: 0 }), '0 compte lu.');
  assert.equal(intervalLabel(1440), 'Une fois par jour');
  assert.equal(intervalLabel(120), 'Toutes les 2 heures');
  assert.equal(runStatusLabel('partial'), 'Terminée avec des erreurs');
  const { userActions } = await import('../../mam/ui/static/js/views/users.js');
  const pw = (u) => userActions(u, { meId: 'moi', activeAdmins: 2 }).find((a) => a.key === 'password');
  assert.ok(pw({ id: 'x', auth_source: 'ldap' }).disabled && pw({ id: 'x', auth_source: 'ldap' }).hint.includes('annuaire'));
  assert.ok(!pw({ id: 'x', auth_source: 'local' }).disabled);
});

test('MXL (bêta) : saisie du domaine, mesures en direct, étapes du changement, navigation administrateur', async () => {
  const { domainInputError, liveSummary, changeSteps, domainName } = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(domainInputError(''), null);                         // la racine
  assert.equal(domainInputError('domain_1'), null);
  assert.equal(domainInputError('/regie/cam_1/'), null);
  assert.ok(domainInputError('../etc'));
  assert.ok(domainInputError('a/b/c'));
  assert.ok(domainInputError('régie'));
  assert.ok(domainInputError('x.mxl-flow'));
  assert.equal(domainName(''), 'racine');
  assert.equal(liveSummary({ 'Latency (grains, ms)': '2, [37 .. 77]', 'Head index': '42', 'Grain/sample rate': '25/1' }),
    'latence 2, [37 .. 77] · index 42 · 25/1');
  assert.equal(liveSummary(null), null);
  assert.deepEqual(changeSteps({ requested: 'd2', status: 'pending' }, 'd2').map((s) => s.state), ['ok', 'wait']);
  assert.deepEqual(changeSteps({ requested: 'd2', status: 'applied' }, 'd2').map((s) => s.state), ['ok', 'ok']);
  assert.equal(changeSteps({ requested: 'd2', status: 'failed', apply_error: 'introuvable' }, 'd2')[1].label.includes('introuvable'), true);
  assert.equal(changeSteps({ requested: 'd2', status: 'unknown' }, 'd2')[1].state, 'warn');
  assert.equal(changeSteps({ requested: 'd3', status: 'applied' }, 'd2')[1].state, 'error');   // remplacée par une autre
  const { navFor } = await import('../../mam/ui/static/js/perm.js');
  assert.ok(navFor({ is_admin: true }, []).some((i) => i.id === 'mxl'));
  assert.ok(!navFor({ is_admin: false }, []).some((i) => i.id === 'mxl'));
});

test('MXL (bêta) : débit lisible (inconnu ≠ zéro), format en clair, courbe, états', async () => {
  const { bitrateText, formatText, sparkline, FLOW_STATE, REC_STATE } = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(bitrateText(null), null);                                  // inconnu
  assert.equal(bitrateText(undefined), null);
  assert.equal(bitrateText(0), '0 bit/s');                                // zéro mesuré
  assert.equal(bitrateText(62_208_000), '497,7 Mbit/s');                  // 1280×720 v210 à 25 i/s
  assert.equal(bitrateText(384_000), '3,1 Mbit/s');
  assert.equal(bitrateText(200), '1,6 kbit/s');
  assert.equal(bitrateText(260_000_000), '2,1 Gbit/s');
  assert.match(formatText('video/v210'), /non compressée 10 bits 4:2:2/);
  assert.match(formatText('audio/float32'), /flottant 32 bits/);
  assert.equal(formatText('video/autre'), 'video/autre');
  assert.equal(formatText(null), null);
  assert.equal(sparkline([[1, 10]]), null);                               // un seul point : pas de courbe
  assert.equal(sparkline([[1, 10], [2, 20]], 100, 40), '0.0,20.0 100.0,2.0');
  assert.deepEqual(Object.keys(FLOW_STATE), ['active', 'interrupted', 'stopped']);
  assert.deepEqual(Object.keys(REC_STATE), ['starting', 'recording', 'finalizing', 'done', 'error', 'stopped']);
});

test('annuaire AD/LDAP : base DN proposée, type détecté, étapes, conseils après échec, action après enregistrement', async () => {
  const { baseDnFromHost, detectType, setupSteps, testAdvice, nextAction, DEFAULT_PORT } = await import('../../mam/ui/static/js/views/directory.js');
  assert.equal(baseDnFromHost('dc1.exemple.local'), 'DC=exemple,DC=local');
  assert.equal(baseDnFromHost('DC01.Paris.Groupe.FR'), 'DC=paris,DC=groupe,DC=fr');
  assert.equal(baseDnFromHost('192.168.1.10'), null);
  assert.equal(baseDnFromHost('exemple.local'), null);                     // pas de nom de serveur à retirer
  assert.equal(baseDnFromHost(''), null);
  assert.equal(detectType({ directory_type: 'openldap' }), 'openldap');
  assert.equal(detectType({ host: '', attributes: { id: 'objectGUID' } }), '');   // nouvelle configuration : à choisir
  assert.equal(detectType({ host: 'dc1', attributes: { id: 'objectGUID' } }), 'ad');
  assert.equal(detectType({ host: 'ldap', attributes: { id: 'entryUUID' } }), 'openldap');
  assert.equal(detectType({ host: 'ldap', attributes: { id: 'uidNumber' } }), 'custom');
  assert.deepEqual(DEFAULT_PORT, { ldaps: 636, starttls: 389 });
  const v = { host: 'dc1', bind_dn: 'svc@x', directory_type: 'ad', base_dn: 'DC=x', user_filter: '(a=b)', attributes: { id: 'objectGUID', username: 'sAMAccountName' }, enabled: false };
  assert.deepEqual(setupSteps(v, { hasPassword: true, tested: false }).map((s) => s.ok), [true, true, true, false, false]);
  assert.deepEqual(setupSteps({ ...v, enabled: true }, { hasPassword: false, tested: true }).map((s) => s.ok), [true, false, true, true, true]);
  assert.match(testAdvice('connect', 'connexion refusée par dc1:636'), /pare-feu/);
  assert.match(testAdvice('connect', 'nom « dc9 » introuvable (DNS)'), /orthographe/);
  assert.match(testAdvice('tls', 'certificat du serveur refusé (autorité inconnue)'), /certificat de l’autorité/);
  assert.match(testAdvice('tls', 'le certificat de 10.0.0.1:636 ne correspond pas au nom'), /nom DNS exact/);
  assert.match(testAdvice('tls', 'échec de la négociation TLS'), /636.*389/);
  assert.match(testAdvice('bind', 'refusé'), /verrouillé/);
  assert.match(testAdvice('search', 'base DN « x » introuvable'), /base DN/);
  assert.match(testAdvice('search', 'aucun compte trouvé'), /Élargissez/);
  assert.match(testAdvice('attributes', ''), /type d’annuaire/);
  assert.equal(testAdvice('inconnu'), null);
  const cfg = { enabled: true, host: 'dc1', base_dn: 'DC=x', attributes: { id: 'objectGUID' }, interval_minutes: 1440 };
  assert.equal(nextAction(cfg, { ...cfg, enabled: false }).kind, 'enable');
  assert.equal(nextAction({ ...cfg, enabled: false }, cfg).kind, 'wait');
  assert.equal(nextAction(cfg, { ...cfg, base_dn: 'DC=y' }).kind, 'sync');
  assert.equal(nextAction(cfg, { ...cfg, attributes: { id: 'entryUUID' } }).kind, 'sync');
  assert.equal(nextAction(cfg, { ...cfg }, { passwordChanged: true }).kind, 'sync');
  assert.equal(nextAction(cfg, { ...cfg, interval_minutes: 60 }).kind, 'none');   // fréquence : rien à refaire
});

test('MXL (bêta) : textes du lecteur en direct, type vidéo seule, lecteur paramétrable', async () => {
  const { liveText, MXL_LIVE_TYPE } = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(MXL_LIVE_TYPE, 'video/mp4; codecs="avc1.42E01F"');           // pas de piste audio annoncée
  assert.match(liveText({ state: 'live', latency: 6.4 }), /En direct · retard d’environ 6 s · aperçu léger \(288 lignes, 12,5 i\/s\), sans son/);
  assert.match(liveText({ state: 'waiting' }), /premiers segments/);
  assert.equal(liveText({ state: 'ended' }), 'Lecture arrêtée.');
  assert.match(liveText({ state: 'error', message: 'x' }), /interrompue : x/);
  const { mediaSourceFor, LIVE_TYPE } = await import('../../mam/ui/static/js/liveplayer.js');
  const asked = [];
  const win = { MediaSource: { isTypeSupported: (t) => { asked.push(t); return true; } } };
  assert.ok(mediaSourceFor(win, MXL_LIVE_TYPE) && mediaSourceFor(win));
  assert.deepEqual(asked, [MXL_LIVE_TYPE, LIVE_TYPE]);                        // proxy en direct : inchangé
});

test('Jobs : « Supprimer le job » selon l’état et les droits', async () => {
  const { deleteInfo } = await import('../../mam/ui/static/js/views/jobs.js');
  const job = (status, can_delete = true) => ({ kind: 'proxy', status, can_delete, asset: { title: 'Sujet' } });
  const running = deleteInfo(job('processing'));
  assert.ok(running.disabled && /en cours d’exécution/.test(running.hint));               // jamais supprimé en silence
  assert.ok(deleteInfo(job('failed', false)).disabled && /Droit de suppression/.test(deleteInfo(job('failed', false)).hint));
  const pending = deleteInfo(job('pending'));
  assert.ok(!pending.disabled && /annulé/.test(pending.consequences[0]));
  assert.match(deleteInfo(job('ready')).consequences.join(' '), /fichier produit est conservé/);
  assert.match(deleteInfo(job('failed')).what, /proxy vidéo de « Sujet »/i);
});

test('Jobs : « Supprimer l’envoi » (Send to) selon l’état et les droits', async () => {
  const { sendDeleteInfo } = await import('../../mam/ui/static/js/views/jobs.js');
  const send = (status, can_delete = true) => ({ status, can_delete, asset_title: 'Sujet', storage_name: 'Playout A', path: 'Antenne/sujet.mxf' });
  const running = sendDeleteInfo(send('processing'));
  assert.ok(running.disabled && /en cours d’exécution/.test(running.hint));               // jamais de fichier partiel
  assert.ok(sendDeleteInfo(send('failed', false)).disabled && /Droit de suppression/.test(sendDeleteInfo(send('failed', false)).hint));
  assert.ok(/annulé/.test(sendDeleteInfo(send('pending')).consequences[0]));
  assert.match(sendDeleteInfo(send('done')).consequences.join(' '), /reste sur le stockage de playout/);   // fichier livré conservé
  assert.match(sendDeleteInfo(send('done')).what, /envoi de « Sujet » vers Playout A › Antenne\/sujet\.mxf/);
  assert.match(sendDeleteInfo({ ...send('failed'), asset_title: null, storage_name: null }).what, /média supprimé.*stockage supprimé/);
});

test('Ingest SRT : lecture proposée selon l’état de l’enregistrement (même lecteur que la fiche)', async () => {
  const { recordingPlayback } = await import('../../mam/ui/static/js/views/ingest.js');
  const { previewSettles } = await import('../../mam/ui/static/js/views/asset.js');
  assert.deepEqual(recordingPlayback({ status: 'completed', asset_id: 'a1', live_status: null }), { play: true, live: false, text: null });
  const rx = recordingPlayback({ status: 'receiving', live_status: 'live', live_segments: 3, live_duration_seconds: 6 });
  assert.ok(!rx.play && rx.live && /lisibles/.test(rx.text));                               // direct pendant la réception
  const fin = recordingPlayback({ status: 'finalizing', live_status: 'complete', live_segments: 3 });
  assert.ok(!fin.play && fin.live && /dès sa création/.test(fin.text));
  const ko = recordingPlayback({ status: 'failed', can_retry: true, live_status: null });
  assert.ok(!ko.play && !ko.live && /a échoué \(« Relancer l’envoi »\)/.test(ko.text));
  assert.deepEqual(recordingPlayback({ status: 'completed', asset_id: null }), { play: false, live: false, text: null });
  // lecteur ouvert hors de la fiche : relu tant que le proxy définitif n'est pas prêt, puis plus d'appel
  assert.ok(previewSettles({ mode: 'live' }) && previewSettles({ mode: 'pending' }) && previewSettles({ mode: 'image', proxy: 'pending' }));
  assert.ok(!previewSettles({ mode: 'video' }) && !previewSettles({ mode: 'failed' }) && !previewSettles({ mode: 'image', proxy: 'failed' }));
});

test('Groupes : recherche, filtres, actions et conséquences d’une suppression (comme la page Utilisateurs)', async () => {
  const { filterGroups, countGroups, groupActions, deleteConsequences } = await import('../../mam/ui/static/js/views/groups.js');
  const groups = [
    { id: '1', name: 'Rédaction', description: 'Journalistes', members: 3, grants: 2 },
    { id: '2', name: 'Régie B', description: null, members: 0, grants: 0 },
    { id: '3', name: 'régie A', description: 'Plateau', members: 1, grants: 0 },
  ];
  assert.deepEqual(filterGroups(groups, { query: 'REGIE' }).map((g) => g.id), ['3', '2']);        // sans casse ni accents, trié
  assert.deepEqual(filterGroups(groups, { query: 'plateau' }).map((g) => g.id), ['3']);            // description
  assert.deepEqual(filterGroups(groups, { filter: 'empty' }).map((g) => g.id), ['2']);
  assert.deepEqual(filterGroups(groups, { filter: 'nogrants', query: 'régie a' }).map((g) => g.id), ['3']);
  assert.deepEqual(countGroups(groups), { all: 3, members: 2, empty: 1, grants: 1, nogrants: 2 });
  assert.deepEqual(groupActions().map((a) => a.key), ['manage', 'rename', 'delete']);
  assert.ok(groupActions().find((a) => a.key === 'delete').danger);
  const one = deleteConsequences([groups[0]]);
  assert.equal(one[0], 'Groupe : « Rédaction ».');
  assert.match(one[1], /^3 appartenances supprimées : les membres perdent aussitôt les accès que ce groupe leur donnait \(2 accès par dossier\)\.$/);
  const many = deleteConsequences([groups[1], groups[2]]);
  assert.match(many[0], /^2 groupes : « Régie B », « régie A »\.$/);
  assert.match(many[1], /1 appartenance supprimée : .* ces groupes leur donnaient\.$/);
  assert.match(deleteConsequences([groups[1]])[1], /^Aucun membre : personne ne perd d’accès\.$/);
  assert.ok(many.includes('Cette action ne peut pas être annulée.'));
});

test('MXL : destination d’un enregistrement (stockage objet par défaut, ou stockage réseau)', async () => {
  const { destText } = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(destText({ storage_id: null }), 'Stockage objet de Theia');
  assert.equal(destText({ storage_id: 's', storage_name: 'NAS régie', storage_subdir: 'Direct/MXL' }), 'Stockage « NAS régie », dossier « Direct/MXL »');
  assert.equal(destText({ storage_id: 's', storage_name: null }), 'Stockage « supprimé »');
});

test('MXL : informations des flux (cadence, latence, signal, tampon, filtres, groupes, champs du SDK)', async () => {
  const m = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(m.rateValue('25'), 25);
  assert.ok(Math.abs(m.rateValue('30000/1001') - 29.97) < 0.01);
  assert.equal(m.rateValue('48000 Hz'), 48000);
  assert.equal(m.rateValue(null), null);
  const ok = m.cadenceCheck({ rate: '25', measured: { grain_rate: 25.2 } });
  assert.ok(ok.ok && Math.abs(ok.deviation - 0.008) < 1e-9);
  assert.equal(m.cadenceCheck({ rate: '25', measured: { grain_rate: 20 } }).ok, false);
  assert.equal(m.cadenceCheck({ rate: '25', measured: null }), null);                     // pas de mesure : rien d'affirmé
  assert.deepEqual(m.parseLatency('2, [55.53 .. 95.53]'), { grains: 2, min: 55.53, max: 95.53 });   // sortie réelle de mxl-info
  assert.equal(m.parseLatency('n/a'), null);
  assert.equal(m.latencyText('2, [55.53 .. 95.53]', 'video'), '2 grains · 55,5 à 95,5 ms');
  assert.equal(m.latencyText('2016, [41.98 .. 42.01]', 'audio'), '2 016 échantillons · 42 ms');
  assert.equal(m.ageText(0.04), '0,04 s');
  assert.equal(m.ageText(42), '42 s');
  assert.equal(m.ageText(600), '10 min');
  assert.equal(m.ageText(null), null);
  assert.equal(m.writeAge('2026-12-02T10:00:04.5Z', '2026-12-02T10:00:05Z'), 0.5);
  assert.equal(m.writeAge(null, '2026-12-02T10:00:05Z'), null);
  const vid = { kind: 'video', width: 1920, height: 1080, rate: '25', interlace: 'progressive', bit_depth: 10, sampling: '4:2:2' };
  assert.equal(m.signalSummary(vid), '1920×1080p25 · 10 bits · 4:2:2');
  assert.equal(m.signalSummary({ ...vid, interlace: 'interlaced_tff' }), '1920×1080i25 · 10 bits · 4:2:2');
  assert.equal(m.signalSummary({ kind: 'audio', channels: 2, rate: '48000 Hz', bit_depth: 32 }), '2 voies · 48 kHz · 32 bits');
  assert.equal(m.signalSummary({ kind: 'audio', channels: 1, rate: '25' }), '1 voie · 25 Hz');                     // jamais « 0 kHz »
  assert.equal(m.signalSummary({ kind: 'video', width: 1920, height: 1080, rate: '25' }), '1920×1080 · 25 i/s');    // balayage inconnu
  assert.equal(m.bufferText({ kind: 'video', rate: '25', live: { 'Grain count': '5' } }), '5 grains (200 ms)');
  assert.equal(m.bufferText({ kind: 'audio', rate: '48000 Hz', live: { 'Buffer length': '19456' } }), '19 456 échantillons (405 ms)');
  assert.equal(m.bufferText({ kind: 'video', rate: '25', live: null }), null);
  const flows = [
    { id: 'f1', label: 'Caméra 1', kind: 'video', state: 'active', group: 'Régie A', measured: { bytes_per_second: 1000 } },
    { id: 'f2', label: 'Son plateau', kind: 'audio', state: 'active', group: 'Régie A', measured: { bytes_per_second: 500 } },
    { id: 'f3', label: 'Caméra 2', kind: 'video', state: 'stopped', group: null, measured: { bytes_per_second: 9999 } },
    { id: 'f4', label: 'Titrage', kind: 'video', state: 'interrupted', group: 'Régie B' },
  ];
  assert.deepEqual(m.filterFlows(flows, { q: 'camera' }).map((f) => f.id), ['f1', 'f3']);        // accents et casse ignorés
  assert.deepEqual(m.filterFlows(flows, { q: 'régie   B' }).map((f) => f.id), ['f4']);               // groupe, espaces, casse
  assert.deepEqual(m.filterFlows(flows, { state: 'active', kind: 'audio' }).map((f) => f.id), ['f2']);
  assert.deepEqual(m.groupFlows(flows).map((g) => [g.name, g.flows.length]), [['Régie A', 2], ['Régie B', 1], [null, 1]]);   // sans groupe : à la fin
  assert.deepEqual(m.flowCounts(flows), { total: 4, active: 2, interrupted: 1, stopped: 1, bytes: 1500 });     // flux arrêté exclu du débit
  assert.equal(m.flowCounts([]).bytes, null);
  assert.equal(m.nsToIso('1796246554591743228'), '2026-12-02T21:22:34.591Z');
  assert.equal(m.nsToIso('abc'), null);
  const rows = m.infoRows({ 'Head index': '42', 'Payload Location': 'Host', Active: 'true', 'Champ inconnu': 'x' });
  assert.deepEqual(rows.map((r) => r[0]), ['Index de tête', 'Emplacement des données', 'Actif (SDK)', 'Champ inconnu']);
  assert.equal(rows[2][1], 'oui');
  assert.equal(rows[3][2], 'Champ inconnu');
});

// Faux navigateur minimal pour le lecteur du proxy en direct (Media Source Extensions).
function fakeMse() {
  const appended = [];
  class FakeSb extends EventTarget { constructor() { super(); this.updating = false; this.mode = ''; }
    appendBuffer(d) { appended.push(d); } remove() {} abort() {} }
  class FakeMs extends EventTarget { constructor() { super(); this.readyState = 'open'; setTimeout(() => this.dispatchEvent(new Event('sourceopen')), 0); }
    static isTypeSupported() { return true; } addSourceBuffer() { return new FakeSb(); } endOfStream() {} }
  const video = Object.assign(new EventTarget(), { buffered: { length: 0 }, currentTime: 0, play: () => Promise.resolve(),
    removeAttribute() {}, load() {} });
  return { FakeMs, video, appended };
}

test('lecteur en direct : attend les premiers segments au-delà de deux essais (aperçu MXL à la demande)', async () => {
  const { createLivePlayer } = await import('../../mam/ui/static/js/liveplayer.js');
  const { FakeMs, video, appended } = fakeMse();
  const saved = { MediaSource: globalThis.MediaSource, URL_c: URL.createObjectURL, URL_r: URL.revokeObjectURL, location: globalThis.location };
  globalThis.MediaSource = FakeMs; URL.createObjectURL = () => 'blob:x'; URL.revokeObjectURL = () => {};
  globalThis.location = { href: 'http://theia.test/' };
  let calls = 0;
  const empty = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n';
  const ready = `${empty}#EXTINF:1.000,\nseg_00000.m4s\n`;
  const fetchImpl = async (url) => {
    if (url.includes('index.m3u8')) { calls += 1; return { ok: true, status: 200, text: async () => (calls >= 4 ? ready : empty) }; }
    return { ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(8) };
  };
  const states = [];
  const p = createLivePlayer({ video, playlistUrl: '/mxl/live/s/index.m3u8', fetchImpl, type: 'video/mp4', pollMs: 5, firstWaitMs: 5000,
    onStatus: (st) => states.push(st.state) });
  try {
    for (let i = 0; i < 200 && !states.includes('live'); i += 1) await new Promise((r) => setTimeout(r, 5));
    assert.ok(calls >= 4, `liste relue ${calls} fois`);
    assert.ok(states.includes('waiting') && states.includes('live'), states.join(','));   // attente puis direct
    assert.equal(appended.length, 2);                                                    // init + premier segment
  } finally {
    p.destroy();
    globalThis.MediaSource = saved.MediaSource; URL.createObjectURL = saved.URL_c; URL.revokeObjectURL = saved.URL_r; globalThis.location = saved.location;
  }
});

test('lecteur en direct : abandon clair si aucune image après l’attente maximale', async () => {
  const { createLivePlayer } = await import('../../mam/ui/static/js/liveplayer.js');
  const { FakeMs, video } = fakeMse();
  const saved = { MediaSource: globalThis.MediaSource, URL_c: URL.createObjectURL, URL_r: URL.revokeObjectURL, location: globalThis.location };
  globalThis.MediaSource = FakeMs; URL.createObjectURL = () => 'blob:x'; URL.revokeObjectURL = () => {};
  globalThis.location = { href: 'http://theia.test/' };
  const fetchImpl = async () => ({ ok: true, status: 200, text: async () => '#EXTM3U\n' });
  let last = null;
  const p = createLivePlayer({ video, playlistUrl: '/l/index.m3u8', fetchImpl, type: 'video/mp4', pollMs: 5, firstWaitMs: 60, onStatus: (st) => { last = st; } });
  try {
    for (let i = 0; i < 100 && last?.state !== 'error'; i += 1) await new Promise((r) => setTimeout(r, 5));
    assert.equal(last.state, 'error');
    assert.match(last.message, /aucune image reçue après/);
  } finally {
    p.destroy();
    globalThis.MediaSource = saved.MediaSource; URL.createObjectURL = saved.URL_c; URL.revokeObjectURL = saved.URL_r; globalThis.location = saved.location;
  }
});

test('MXL : domaine d’un enregistrement (le sien, ou le domaine par défaut pour les anciens)', async () => {
  const { recDomainText } = await import('../../mam/ui/static/js/views/mxl.js');
  assert.equal(recDomainText({ domain: 'studio' }), 'studio');
  assert.equal(recDomainText({ domain: '' }), 'racine');
  assert.equal(recDomainText({ domain: null }), 'domaine par défaut');
  assert.equal(recDomainText({ domain: 'studio' }, (d) => `Studio (${d})`), 'Studio (studio)');
});

// --- Page Activité : workers ---------------------------------------------------------------------------------
const W = (service, state, extra = {}) => ({ service, state, instances: state === 'down' ? 0 : 1, threads: 2, busy: 0,
  last_seen_seconds: state === 'down' ? null : (state === 'late' ? 120 : 4),
  queues: [{ name: 'q', pending: 0, processing: 0, failed: 0, stale: 0, oldest_processing_seconds: 0 }], ...extra });

test('activité : dernier signal lisible', () => {
  assert.equal(formatAgo(null), 'jamais');
  assert.equal(formatAgo(4.2), 'il y a 4 s');
  assert.equal(formatAgo(180), 'il y a 3 min');
  assert.equal(formatAgo(7200), 'il y a 2 h');
});

test('activité : libellés et couleurs des états de worker', () => {
  assert.deepEqual(workerState({ state: 'ok' }), { label: 'Actif', badge: 'ok' });
  assert.deepEqual(workerState({ state: 'late' }), { label: 'Sans nouvelles', badge: 'warn' });
  assert.deepEqual(workerState({ state: 'down' }), { label: 'Arrêté', badge: 'error' });
  assert.deepEqual(workerState({ state: 'inconnu' }), { label: 'Arrêté', badge: 'error' });
});

test('activité : totaux des files (transcodage = derive + derive-live)', () => {
  assert.deepEqual(queueTotals([{ pending: 3, processing: 1, failed: 0, stale: 0 }, { pending: 1, processing: 1, failed: 2, stale: 1 }]),
    { pending: 4, processing: 2, failed: 2, stale: 1 });
});

test('activité : seuls les échecs des dernières 24 h comptent (failed_recent)', () => {
  assert.equal(queueTotals([{ pending: 0, processing: 0, failed: 11, failed_recent: 0, stale: 0 },
    { pending: 0, processing: 0, failed: 2, failed_recent: 1, stale: 0 }]).failed, 1);
});

test('activité : synthèse, worker arrêté, en retard, tâches bloquées', () => {
  const allOk = workerSummary({ workers: [W('indexer', 'ok'), W('transcoder', 'ok'), W('search-sync', 'ok')] });
  assert.equal(allOk.ok, true);
  assert.equal(allOk.title, 'Tous les workers sont actifs.');
  assert.deepEqual(allOk.alerts, []);
  const bad = workerSummary({ workers: [W('indexer', 'ok', { queues: [{ pending: 0, processing: 1, failed: 0, stale: 1 }] }),
    W('transcoder', 'down'), W('search-sync', 'late')] });
  assert.equal(bad.ok, false);
  assert.equal(bad.title, 'Au moins un worker ne répond pas.');
  assert.equal(bad.alerts.length, 3);
  assert.match(bad.alerts[0], /^Transcodage : aucun worker en marche.*« transcoder »/);
  assert.match(bad.alerts[1], /^Synchronisation de la recherche : pas de signal depuis 2 min/);
  assert.match(bad.alerts[2], /^Indexation : 1 tâche\(s\) en cours sans nouvelles/);
});

test('droits sur les outils et actions : hasCap, liens du compte, cases de l’éditeur', async () => {
  const { accountLinks, capabilityRows, hasCap } = await import('../../mam/ui/static/js/perm.js');
  const { editableCaps, removedCaps, capSourceText } = await import('../../mam/ui/static/js/capabilities.js');
  const ops = { is_admin: false, capabilities: ['users.manage', 'ingest.view'] };
  assert.equal(hasCap(ops, 'users.manage'), true);
  assert.equal(hasCap(ops, 'storages.manage'), false);
  assert.equal(hasCap({ is_admin: true }, 'storages.manage'), true);
  assert.equal(hasCap(null, 'ingest.view'), false);
  assert.deepEqual(accountLinks(ops).map((l) => l.id), ['account', 'users']);
  const catalog = [
    { key: 'ingest.view', label: 'Voir', description: 'd', category: 'Ingest', kind: 'tool' },
    { key: 'ingest.manage', label: 'Gérer', description: 'd', category: 'Ingest', kind: 'tool' },
    { key: 'assets.send', label: 'Send to', description: 'd', category: 'Actions sur les médias', kind: 'action' },
  ];
  const rows = capabilityRows(catalog, { selected: ['ingest.view'], inherited: { 'assets.send': 'le groupe « Régie »' },
    editable: editableCaps(ops, catalog) });
  assert.deepEqual(rows.map((r) => [r.category, r.items.length]), [['Ingest', 2], ['Actions sur les médias', 1]]);
  const [view, manage] = rows[0].items;
  assert.equal(view.checked && !view.disabled, true);
  assert.equal(manage.disabled, true);                         // droit non détenu par la personne qui édite
  assert.match(manage.reason, /administrateur/);
  assert.equal(rows[1].items[0].via, 'le groupe « Régie »');   // hérité : affiché coché et grisé
  assert.equal(editableCaps({ is_admin: true }, catalog), null);
  assert.deepEqual(removedCaps(['a', 'b'], ['b', 'c']), ['a']);
  assert.equal(capSourceText({ type: 'group', name: 'Régie' }), 'groupe « Régie »');
});

test('menu contextuel : relance refusée sans le droit « Relancer les traitements »', async () => {
  const { regenAvailability } = await import('../../mam/ui/static/js/regenerate.js');
  const video = { mime_type: 'video/mp4', status: 'indexed' };
  const edit = { rights: ['read', 'edit'] };
  assert.equal(regenAvailability(video, edit, 'proxy', { is_admin: false, capabilities: ['jobs.retry'] }).disabled, false);
  assert.match(regenAvailability(video, edit, 'proxy', { is_admin: false, capabilities: [] }).hint, /Relancer les traitements/);
});

test('classer en lecture seule et stockages Send to dans l’éditeur', async () => {
  const { canMoveTo } = await import('../../mam/ui/static/js/perm.js');
  const { sendStorageRows } = await import('../../mam/ui/static/js/capabilities.js');
  const folders = [{ id: 'ing', rights: ['read', 'edit'] }, { id: 'arch', rights: ['read'] }, { id: 'x', rights: [] }];
  const asset = { id: 'a', folder_id: 'ing' };
  assert.equal(canMoveTo(asset, folders[1], folders, { is_admin: false, capabilities: [] }), false);
  assert.equal(canMoveTo(asset, folders[1], folders, { is_admin: false, capabilities: ['assets.classify'] }), true);
  assert.equal(canMoveTo(asset, folders[2], folders, { is_admin: false, capabilities: ['assets.classify'] }), false);
  assert.equal(canMoveTo({ id: 'b', folder_id: 'arch' }, folders[0], folders, { is_admin: false, capabilities: ['assets.classify'] }), false);
  const rows = sendStorageRows([{ id: 's1', name: 'NAS DIFF', enabled: true }, { id: 's2', name: 'PLAY 2', enabled: false }],
    { selected: ['s1'], inherited: { s2: 'le groupe « Exploit »' } });
  assert.deepEqual(rows.map((r) => [r.name, r.checked, r.via, r.enabled]),
    [['NAS DIFF', true, null, true], ['PLAY 2', false, 'le groupe « Exploit »', false]]);
});

test('contrôle PAD : état des accélérations, moteur des prochains envois, échantillonnage, rapport', async () => {
  const { accelStatus, gpuStatus, nextEngineText, resourcesText, samplingText } = await import('../../mam/ui/static/js/pad-qc.js');
  const { analysisText } = await import('../../mam/ui/static/js/send.js');
  // État jamais vérifié : signalé, jamais présenté comme disponible.
  assert.equal(accelStatus(null).tone, 'muted');
  assert.match(accelStatus(null).text, /Pas encore vérifiée/);
  assert.equal(accelStatus({ available: true, reason: 'essai réussi' }).tone, 'ok');
  const no = accelStatus({ available: false, reason: 'aucun GPU NVIDIA accessible' });
  assert.equal(no.tone, 'warn');
  assert.match(no.text, /CPU utilisé : aucun GPU NVIDIA accessible/);
  assert.match(accelStatus({ available: true, reason: 'x' }, { enabled: false, offText: 'FFMPEG_OPENCL=off' }).text, /Non utilisée : FFMPEG_OPENCL=off/);
  assert.deepEqual(gpuStatus({ models: ['NVIDIA GeForce GTX 1050 Ti'], driver: '580.196.07' }), { tone: 'ok', text: 'NVIDIA GeForce GTX 1050 Ti · pilote 580.196.07' });
  const lost = gpuStatus({ models: ['NVIDIA GeForce GTX 1050 Ti'], driver: '580.196.07', responding: false });
  assert.equal(lost.tone, 'warn');
  assert.match(lost.text, /ne répond plus/);
  assert.equal(gpuStatus({ models: [] }).tone, 'warn');
  assert.equal(gpuStatus(null).tone, 'muted');
  // Moteur annoncé : CPU imposé, GPU désactivé, GPU disponible, GPU absent.
  assert.match(nextEngineText('cpu', { opencl_enabled: true, opencl: { available: true } }), /CPU \(imposé\)/);
  assert.match(nextEngineText('auto', { opencl_enabled: false }), /désactivé à l’installation/);
  assert.match(nextEngineText('auto', { opencl_enabled: true, opencl: { available: true } }), /GPU OpenCL.*retour automatique au CPU/);
  assert.match(nextEngineText('auto', { opencl_enabled: true, opencl: null }), /analyse sur CPU/);
  // Plusieurs workers : un seul en ligne avec un GPU suffit ; un worker hors ligne ne compte pas.
  const worker = (online, available) => ({ node: 'w', online, opencl: { available } });
  assert.match(nextEngineText('auto', { opencl_enabled: true, opencl: { available: false }, nodes: [worker(true, false), worker(true, true)] }), /GPU OpenCL/);
  assert.match(nextEngineText('auto', { opencl_enabled: true, opencl: { available: true }, nodes: [worker(true, false), worker(false, true)] }), /analyse sur CPU/);
  const { showNode } = await import('../../mam/ui/static/js/views/jobs.js');
  assert.equal(showNode([{ node: null }, { node: 'w1' }]), true);
  assert.equal(showNode([{ node: null }, {}]), false);
  // Ressources : nombres en français, transcoder pas encore démarré.
  assert.equal(resourcesText({ runner: 'docker', container_cpus: 1.5, qc_threads: 2, effective_limit: 4, host_cpus: 6 }),
    '1,5 CPU par conteneur FFmpeg · contrôle PAD sur 2 fils · 4 conteneurs simultanés au plus · 6 CPU sur le serveur.');
  assert.match(resourcesText(null), /pas encore démarré/);
  assert.equal(samplingText(0, true), 'toutes les images');
  assert.equal(samplingText(1, false), 'images clés, 1 par seconde au plus');
  assert.match(samplingText(0.5, true), /0,5 par seconde.*2 min ou moins/);
  // Rapport d'envoi : moteur utilisé, bascule sur CPU après un échec du GPU.
  assert.equal(analysisText(null), null);
  assert.equal(analysisText({ engine: 'opencl', label: 'GPU OpenCL (NVIDIA)', reason: 'essai réussi' }), 'Analyse EBU R 103 : GPU OpenCL (NVIDIA).');
  assert.equal(analysisText({ engine: 'cpu', label: 'CPU', reason: 'aucun GPU' }), 'Analyse EBU R 103 : CPU (aucun GPU).');
  assert.match(analysisText({ engine: 'cpu', label: 'CPU', reason: 'r', fallback: 'analyse GPU OpenCL en échec (x) : refaite entièrement sur CPU' }),
    /^Analyse EBU R 103 : CPU — analyse GPU OpenCL en échec/);
});

test('contrôle PAD : réglage lu et enregistré par l’API', async () => {
  const { impl, calls } = fakeFetch({
    'GET /settings/pad-qc': () => ({ body: { engine: 'auto', fps: 1, short_all: false, default_fps: 1, state: { opencl_enabled: true } } }),
    'PUT /settings/pad-qc': (url, init) => ({ body: { ...JSON.parse(init.body), default_fps: 1, state: {} } }),
  });
  const api = createApi({ fetchImpl: impl, storage: memoryStorage(), onUnauthorized: () => {} });
  assert.equal((await api.padQcSettings()).engine, 'auto');
  const saved = await api.savePadQcSettings({ engine: 'cpu', fps: 0, short_all: true });
  assert.equal(saved.engine, 'cpu');
  assert.deepEqual(JSON.parse(calls[1].init.body), { engine: 'cpu', fps: 0, short_all: true });
});

test('Ingest, timeline : plage, graduations, position des blocs, lignes par source', async () => {
  const { timelineWindow, timelineTicks, tickStep, recordingEnd, blockLayout, timelineRows, FOLLOW_AT, MIN_WIDTH } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const { timelineRange, TIMELINE_LABELS } = await import('../../mam/ui/static/js/views/ingest.js');
  const MIN = 60_000;
  const now = new Date(2026, 11, 5, 14, 12, 30).getTime();               // heure locale
  // Suivi du direct : « maintenant » à 70 % ; plage figée sinon
  const w = timelineWindow({ now, span: 240, follow: true, start: null });
  assert.equal(w.end - w.start, 240 * MIN);
  assert.equal((now - w.start) / (w.end - w.start), FOLLOW_AT);
  assert.deepEqual(timelineWindow({ now, span: 120, follow: false, start: 1000 }), { start: 1000, end: 1000 + 120 * MIN });
  // Graduations alignées sur l'heure locale, pas selon le zoom
  assert.deepEqual([120, 240, 480, 1440].map(tickStep), [15, 30, 60, 120]);
  assert.deepEqual([15, 30, 60, 2880, 4320, 10080].map(tickStep), [2, 5, 10, 240, 360, 720]);
  const ticks = timelineTicks(w, 240);
  assert.ok(ticks.every((t) => new Date(t.t).getMinutes() % 30 === 0 && new Date(t.t).getSeconds() === 0));
  assert.ok(ticks.every((t) => t.pct >= 0 && t.pct < 100) && ticks.length === 8);
  assert.match(ticks[0].label, /^\d\d:\d\d$/);
  // Blocs : terminé, en cours (jusqu'à maintenant), hors plage, coupé au bord
  const at = (m) => new Date(now + m * MIN).toISOString();
  const done = { status: 'completed', started_at: at(-60), ended_at: at(-30) };
  const rec = { status: 'receiving', started_at: at(-10), ended_at: null };
  assert.equal(recordingEnd(rec, now), now);
  const b = blockLayout(rec, w, now);
  assert.ok(Math.abs(b.left + b.width - FOLLOW_AT * 100) < 1e-9 && !b.cutEnd);
  assert.ok(Math.abs(blockLayout(done, w, now).width - 12.5) < 1e-9);  // 30 min sur 4 h
  assert.equal(blockLayout({ status: 'completed', started_at: at(-400), ended_at: at(-300) }, w, now), null);
  const cut = blockLayout({ status: 'completed', started_at: at(-200), ended_at: at(-150) }, w, now);
  assert.ok(cut.cutStart && cut.left === 0);
  // Bloc très court (enregistrement qui commence) : largeur minimale vers la gauche, fin sur « maintenant »
  const tiny = blockLayout({ status: 'receiving', started_at: new Date(now - 2000).toISOString(), ended_at: null }, w, now);
  assert.ok(Math.abs(tiny.left + tiny.width - FOLLOW_AT * 100) < 1e-9 && tiny.width === MIN_WIDTH);
  // Échec sans fin : début + durée (au moins une minute visible)
  assert.equal(recordingEnd({ status: 'failed', started_at: at(-5), duration_seconds: 0 }, now), now - 4 * MIN);
  // Dates de l'API sans fuseau : UTC (pas l'heure locale du navigateur)
  assert.equal(recordingEnd({ status: 'completed', started_at: '2026-12-05T10:00:00', ended_at: '2026-12-05T10:30:00' }, now), Date.UTC(2026, 11, 5, 10, 30));
  // Lignes : une par source dans l'ordre ; source supprimée regroupée par nom
  const rows = timelineRows([{ id: 'a', name: 'Plateau A' }, { id: 'b', name: 'Car régie' }],
    [{ id: 1, source_id: 'b' }, { id: 2, source_id: null, source_name: 'Ancienne' }, { id: 3, source_id: 'x', source_name: 'Ancienne' }]);
  assert.deepEqual(rows.map((r) => [r.name, r.recordings.map((x) => x.id)]), [['Plateau A', []], ['Car régie', [1]], ['Ancienne', [2, 3]]]);
  assert.equal(rows[2].source, null);
  // Plage lue : élargie d'une demi-largeur de chaque côté
  assert.deepEqual(timelineRange({ start: 1000, end: 3000 }), { start: 0, end: 4000 });
  assert.equal(TIMELINE_LABELS.receiving, 'En enregistrement');
});

test('Ingest, timeline : boutons REC / STOP selon les droits et l’état de la source', async () => {
  const { recControls } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const src = (over) => ({ rec_supported: true, can_record: true, enabled: true, rec_armed: false, state: 'connected', ...over });
  assert.equal(recControls({ rec_supported: false }), null);                       // protocole sans REC / STOP
  let c = recControls(src());
  assert.ok(!c.rec.disabled && c.stop.disabled && /Aucun enregistrement/.test(c.stop.hint) && !c.waiting);
  c = recControls(src({ rec_armed: true, state: 'receiving' }));
  assert.ok(c.rec.disabled && !c.stop.disabled && !c.waiting);
  c = recControls(src({ rec_armed: true, state: 'listening' }));                   // armé, émetteur absent
  assert.ok(c.waiting && !c.stop.disabled);
  c = recControls(src({ can_record: false, rec_armed: true }));
  assert.ok(c.rec.disabled && c.stop.disabled && /Droit « Ingest : enregistrer »/.test(c.rec.hint));
  assert.match(recControls(src({ enabled: false })).rec.hint, /Écoute arrêtée/);
});

test('planification : glisser arrondi à 5 min, texte de répétition, corps envoyé à l’API (heure locale, nuit)', async () => {
  const { snapRange, repeatText, scheduleBody, localParts } = await import('../../mam/ui/static/js/ingest-schedule.js');
  const { recControls, slotLayout, timeAt } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const M = 60_000;
  const t = Date.UTC(2026, 11, 7, 12, 0);
  assert.deepEqual(snapRange(t + 37 * M, t + 2 * M), { start: t, end: t + 35 * M });            // à l'envers, arrondi
  assert.deepEqual(snapRange(t + 1 * M, t + 2 * M), { start: t, end: t + 5 * M });              // 5 min au moins
  assert.equal(timeAt(50, 100, { start: 0, end: 1000 }), 500);
  assert.equal(timeAt(-20, 100, { start: 0, end: 1000 }), 0);
  assert.equal(repeatText({ repeat: 'weekly', repeat_days: [1, 4], repeat_until: '2026-12-31' }), 'Mar., Ven. jusqu’au 31/12/2026');
  assert.equal(repeatText({ repeat: 'daily' }), 'Chaque jour');
  const base = { title: '  JT   13h ', source_id: 's1', date: '2026-12-07', start: '23:30', end: '00:15', repeat: 'none', pre_roll: '1', post_roll: '2', metadata: [{ key: 'Émission', value: 'JT' }, { key: '', value: '' }] };
  const { body } = scheduleBody(base, 'Europe/Paris');
  assert.equal(body.title, 'JT 13h');
  assert.equal(Date.parse(body.ends_at) - Date.parse(body.starts_at), 45 * M);                  // fin le lendemain
  assert.equal(localParts(Date.parse(body.starts_at)).time, '23:30');
  assert.deepEqual([body.pre_roll_seconds, body.post_roll_seconds, body.repeat_until], [60, 120, null]);
  assert.deepEqual(body.custom_metadata, [{ key: 'Émission', value: 'JT' }]);
  const bad = scheduleBody({ ...base, title: ' ', repeat: 'weekly', repeat_days: [], pre_roll: '30' });
  assert.deepEqual(Object.keys(bad.errors).sort(), ['pre_roll', 'repeat_days', 'title']);
  assert.ok(scheduleBody({ ...base, repeat: 'daily', repeat_until: '2026-12-01' }).errors.repeat_until);
  // créneau planifié en cours : STOP actif sans REC armé ; position du créneau marges comprises
  const c = recControls({ rec_supported: true, can_record: true, enabled: true, rec_armed: false, scheduled_title: 'JT', state: 'listening' });
  assert.equal(c.stop.disabled, false);
  assert.equal(c.waiting, true);
  assert.equal(c.scheduled, 'JT');
  const pos = slotLayout({ record_from: '2026-12-07T12:00:00Z', record_until: '2026-12-07T13:00:00Z' }, { start: Date.UTC(2026, 11, 7, 11), end: Date.UTC(2026, 11, 7, 15) });
  assert.deepEqual([pos.left, pos.width], [25, 25]);
});

test('timeline : bords d’un créneau (rallonger / raccourcir), barre de défilement, décalage d’une planification', async () => {
  const { resizeSlot, scrollMetrics, SCROLL_DAYS } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const { scheduleFromRule } = await import('../../mam/ui/static/js/ingest-schedule.js');
  const M = 60_000;
  const o = { start: '2026-12-07T12:00:00Z', end: '2026-12-07T12:30:00Z' };
  const t = Date.parse(o.start);
  assert.deepEqual(resizeSlot(o, 'end', 13 * M), { start: t, end: t + 45 * M });           // à droite : rallonge (arrondi 5 min)
  assert.deepEqual(resizeSlot(o, 'end', -11 * M), { start: t, end: t + 20 * M });          // à gauche : raccourcit
  assert.deepEqual(resizeSlot(o, 'end', -60 * M), { start: t, end: t + 5 * M });           // 5 min au moins
  assert.deepEqual(resizeSlot(o, 'start', -10 * M), { start: t - 10 * M, end: t + 30 * M });   // bord gauche vers la gauche : rallonge
  assert.deepEqual(resizeSlot(o, 'start', 40 * M), { start: t + 25 * M, end: t + 30 * M });
  const now = Date.UTC(2026, 11, 7, 12);
  const m = scrollMetrics({ start: now - 168 * M, end: now + 72 * M }, now);
  assert.equal(m.max - m.min, 2 * SCROLL_DAYS * 24 * 60 * M);
  assert.ok(Math.abs(m.left + m.width / 2 - 50) < 1);                                       // direct au milieu de la barre
  const far = scrollMetrics({ start: now + 10 * 24 * 60 * M, end: now + 10 * 24 * 60 * M + 240 * M }, now);
  assert.ok(far.left + far.width <= 100.0001 && far.max >= now + 10 * 24 * 60 * M);          // au-delà : la barre s'élargit
  const x = { source_id: 's', title: 'JT', timezone: 'Europe/Paris', starts_at: '2026-12-07T12:00:00Z', ends_at: '2026-12-07T12:30:00Z',
    repeat: 'daily', repeat_days: [], repeat_until: null, pre_roll_seconds: 60, post_roll_seconds: 0, folder_id: null, custom_metadata: [{ key: 'a', value: 'b' }] };
  const b = scheduleFromRule(x, 0, 15 * M);
  assert.equal(b.ends_at, '2026-12-07T12:45:00.000Z');
  assert.equal(b.starts_at, '2026-12-07T12:00:00.000Z');
  assert.deepEqual([b.repeat, b.pre_roll_seconds, b.custom_metadata.length], ['daily', 60, 1]);
});

test('timeline : déplacer un créneau (arrondi 5 min, autre source)', async () => {
  const { moveSlot } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const M = 60_000;
  const o = { start: '2026-12-07T12:00:00Z', end: '2026-12-07T12:30:00Z', source_id: 'a' };
  const t = Date.parse(o.start);
  assert.deepEqual(moveSlot(o, 22 * M), { start: t + 20 * M, end: t + 50 * M, source_id: 'a' });
  assert.deepEqual(moveSlot(o, -8 * M, 'b'), { start: t - 10 * M, end: t + 20 * M, source_id: 'b' });
});

test('timeline : zoom libre autour du pointeur, bornes, texte de la plage', async () => {
  const { zoomAt, spanText, ZOOM_MIN, ZOOM_MAX } = await import('../../mam/ui/static/js/ingest-timeline.js');
  const M = 60_000;
  const win = { start: 0, end: 240 * M };
  const z = zoomAt(win, 0.5, 60 * M);                     // zoom avant, pointeur au quart de la plage
  assert.equal(z.span, 120);
  assert.equal((60 * M - z.start) / (z.span * M), 0.25);   // l'instant pointé reste au même endroit
  assert.equal(zoomAt(win, 1e-6).span, ZOOM_MIN);
  assert.equal(zoomAt(win, 1e6).span, ZOOM_MAX);
  assert.deepEqual([45, 60, 150, 1440, 4320, 3600].map(spanText), ['45 min', '1 h', '2 h 30', '24 h', '3 j', '2,5 j']);
});

test('mon compte : durées des tokens jusqu’à 1 an, permissions ordonnées, expiration lisible', async () => {
  const { validityChoices, orderScopes, expiryInfo } = await import('../../mam/ui/static/js/views/account.js');
  assert.deepEqual(validityChoices(365).map((c) => c.days), [7, 30, 90, 182, 365]);
  assert.equal(validityChoices(365).at(-1).label, '1 an (maximum)');
  assert.deepEqual(validityChoices(90).map((c) => c.label), ['7 jours', '30 jours', '90 jours (maximum)']);
  assert.deepEqual(validityChoices(45).map((c) => c.days), [7, 30, 45]);                   // maximum réglé à la baisse
  assert.equal(validityChoices(45).at(-1).label, '45 jours (maximum)');
  assert.deepEqual(orderScopes(['delete', 'edit', 'read']), ['read', 'edit', 'delete']);    // l'API trie par ordre alphabétique
  const now = Date.parse('2026-12-09T10:00:00Z');
  assert.deepEqual(expiryInfo('2026-12-09T20:00:00Z', now), { text: 'aujourd’hui', soon: true });
  assert.deepEqual(expiryInfo('2026-12-14T11:00:00Z', now), { text: 'dans 5 jours', soon: true });
  assert.deepEqual(expiryInfo('2027-01-08T11:00:00Z', now), { text: 'dans 30 jours', soon: false });
  assert.deepEqual(expiryInfo('2027-03-09T11:00:00Z', now), { text: 'dans 3 mois', soon: false });
  assert.deepEqual(expiryInfo('2027-12-09T09:00:00Z', now), { text: 'dans 1 an', soon: false });
});

test('erreurs de validation pydantic : préfixe « Value error, » retiré', () => {
  const body = { detail: [{ loc: ['body', 'host'], msg: 'Value error, adresse du serveur obligatoire' }] };
  assert.equal(messageFromBody('validation', body), 'Valeurs invalides — host : adresse du serveur obligatoire.');
});

test('médias : filtre « Autre champ » Oui / non et liste de choix', async () => {
  const { fieldValueOptions } = await import('../../mam/ui/static/js/fields.js');
  assert.deepEqual(fieldValueOptions({ type: 'bool' }).map(([v]) => v), ['oui', 'non']);
  assert.deepEqual(fieldValueOptions({ type: 'choice', choices: ['A'] }), [['', '— Choisir —'], ['A', 'A']]);
  assert.equal(fieldValueOptions({ type: 'text' }), null);
});

test('filtres Oui / non : lecture, écriture et pastille', () => {
  assert.deepEqual(parseBools('pad=oui;pret=non;x=peut-etre;=oui'), { pad: 'oui', pret: 'non' });
  assert.deepEqual(activeFilters({ bools: 'pad=non' }, { pad: 'PAD' }), [{ key: 'bools', label: 'PAD : Non' }]);
});

test('workflows : « Supprimer les jobs annulés / en échec » envoie bien le workflow et l’état', async () => {
  // Constaté en production : corps vide, l’API répondait « Field required ».
  const { impl, calls } = fakeFetch({ 'POST /workflow-runs/delete-failed': () => ({ body: { deleted: 2 } }) });
  const api = createApi({ storage: memoryStorage(), fetchImpl: impl });
  assert.deepEqual(await api.deleteWorkflowRuns('w1', 'cancelled'), { deleted: 2 });
  await api.deleteWorkflowRuns(null, 'failed');
  assert.deepEqual(calls.map((c) => JSON.parse(c.init.body)), [{ workflow_id: 'w1', status: 'cancelled' }, { workflow_id: null, status: 'failed' }]);
  assert.equal(calls[0].init.headers['Content-Type'], 'application/json');
});

test('client API : aucun corps passé sous le nom « body », ignoré en silence', async () => {
  const { readFile } = await import('node:fs/promises');
  const src = await readFile(new URL('../../mam/ui/static/js/api.js', import.meta.url), 'utf8');
  assert.equal(/request\([^\n]*\{ ?body\b/.test(src), false, 'corps JSON : « json », pas « body »');
});

test('recherche avancée : critères lus, écrits, repris des anciens liens et nommés', async () => {
  const { criterionFields, criterionLabel, formatWhere, legacyCriteria, parseDuration, parseWhere } = await import('../../mam/ui/static/js/criteria.js');
  const list = [{ key: 'type', op: 'not', value: 'subclip' }, { key: 'title', op: 'contains', value: '50 % ; à 20:00' }];
  assert.equal(formatWhere(list), 'type:not:subclip;title:contains:50 %25 %3B à 20:00');
  assert.deepEqual(parseWhere(formatWhere(list)), list);
  assert.deepEqual(parseWhere('type:not;;x'), []);
  assert.equal(formatWhere([]), undefined);
  assert.deepEqual(legacyCriteria({ programme: 'JT', shot_to: '2026-12-01', field: 'statut=Libre', bools: 'pad=non' }).map((c) => Object.values(c).join(':')),
    ['programme:is:JT', 'shot_date:lte:2026-12-01', 'f.statut:is:Libre', 'f.pad:is:non']);
  assert.deepEqual(['5', '1,5', '05:00', '1:30:00', 'abc', '1:99'].map(parseDuration), [300, 90, 300, 5400, null, null]);
  const fields = criterionFields([{ key: 'pad', label: 'PAD', type: 'bool' }, { key: 'tags', label: 'x', type: 'tags', builtin: true }]);
  const label = (text) => criterionLabel(parseWhere(text)[0], fields);
  assert.equal(label('type:not:subclip'), 'Type n’est pas Subclip');
  assert.equal(label('resolution:gt:1080'), 'Résolution plus grande que Full HD (1080 lignes)');
  assert.equal(label('duration:lte:5400'), 'Durée au plus 1:30:00');
  assert.equal(label('shot_date:gte:2026-12-01'), 'Date de tournage à partir du 01/12/2026');
  assert.equal(label('f.pad:is:oui'), 'PAD est Oui (coché)');
  assert.deepEqual(activeFilters({ where: 'type:is:audio;size:gt:1073741824' }).map((f) => [f.key, f.index]), [['where', 0], ['where', 1]]);
});

test('GPU : bouton « Revérifier », attend le résultat de sa demande', async () => {
  const { checkGpu } = await import('../../mam/ui/static/js/pad-qc.js');
  const wait = async () => {};
  const fake = (states) => ({ checkGpu: async () => ({ id: 'b' }), padQcSettings: async () => ({ state: states.length > 1 ? states.shift() : states[0] }) });
  const ok = { refresh: { id: 'b', done: true }, opencl: { available: true } };
  assert.equal(await checkGpu(fake([{ refresh: null }, { refresh: { id: 'a', done: true } }, ok]), { wait }), ok);
  assert.equal(await checkGpu(fake([{ refresh: { id: 'b', done: false } }]), { wait }), null);
  assert.equal(await checkGpu(fake([{ refresh: null }]), { wait }), null);
});

import { logoName } from '../../mam/ui/static/js/logos-admin.js';
test('logos : nom proposé d’après le fichier', () => {
  assert.equal(logoName('Logo_chaine-2.png'), 'Logo chaine 2');
  assert.equal(logoName('.png'), 'Logo');
  assert.equal(logoName('x'.repeat(200) + '.jpg').length, 100);
});

import { profileSummary } from '../../mam/ui/static/js/encode-profiles-admin.js';
test('profils d’encodage : résumé d’après les réglages visibles', () => {
  const params = [{ key: 'container', choices: { mp4: 'MP4', mov: 'MOV' } }, { key: 'video_codec', choices: { h264: 'H.264', prores: 'ProRes' } },
    { key: 'prores_profile', choices: { hq: '422 HQ' }, when: ['video_codec', ['prores']] }, { key: 'crf', when: ['video_codec', ['h264']] },
    { key: 'video_bitrate', when: ['video_codec', ['h264']] }, { key: 'resolution', choices: { keep: 'Conserver', custom: 'Autre' } }, { key: 'audio_codec', choices: { aac: 'AAC' } }];
  assert.equal(profileSummary(params, { container: 'mp4', video_codec: 'h264', rate_control: 'bitrate', video_bitrate: 8000, crf: 20, resolution: 'custom', width: 960, height: 540, audio_codec: 'aac' }),
    'MP4 · H.264 · VBR 8000 kbit/s · 960 × 540 · AAC');
  assert.equal(profileSummary(params, { container: 'mov', video_codec: 'prores', prores_profile: 'hq', crf: 20, resolution: 'keep', audio_codec: 'aac' }), 'MOV · ProRes · 422 HQ · AAC');
});

test('statistiques : heures lisibles, séries par service, haut de l’axe', async () => {
  const { airTime, hoursText, niceMax, series } = await import('../../mam/ui/static/js/stats.js');
  assert.deepEqual([0, 20, 1800, 45000].map(hoursText), ['0 h', '1 min', '30 min', '12,5 h']);
  assert.deepEqual([0, 0.3, 7, 100, 101].map(niceMax), [1, 0.5, 10, 100, 200]);
  assert.deepEqual([12.4, 95, 7200].map(airTime), ['12 s', '1 min 35', '2 h']);
  const a = (seconds) => ({ count: 1, seconds, bytes: 2 });
  const data = { months: ['2026-11', '2026-12'], rows: [{ month: '2026-12', folder: 'A', ingested: a(10) }, { month: '2026-12', folder: 'B', ingested: a(5) }] };
  assert.deepEqual(series(data, 'ingested').map((p) => p.seconds), [0, 15]);
  assert.deepEqual(series(data, 'ingested', 'B')[1], { month: '2026-12', count: 1, seconds: 5, bytes: 2 });
});

test('ingest RTMP : clé de flux contrôlée, ni latence ni chiffrement demandés', () => {
  const RTMP = { ...SRT, protocol: 'rtmp', port_min: 1935, port_max: 1938 };
  const src = { ...okSource, port: '1935', latency_ms: '', passphrase: 'cle-de-flux-0123456789' };
  assert.deepEqual(validateSource(src, { creating: true, protocol: RTMP }), {});
  for (const passphrase of ['', 'courte', 'clé-accentuée-012345', 'cle/avec/barres/0123']) {
    assert.deepEqual(Object.keys(validateSource({ ...src, passphrase }, { creating: true, protocol: RTMP })), ['passphrase']);
  }
  assert.deepEqual(validateSource({ ...src, passphrase: '' }, { creating: false, protocol: RTMP }), {});
  assert.ok(validateSource({ ...src, port: '9000' }, { creating: true, protocol: RTMP }).port);
});

test('flux en direct : débit récent, courbe et image à rafraîchir', async () => {
  const { addRate, sparkPoints } = await import('../../mam/ui/static/js/views/ingest.js');
  const { thumbSegment, REFRESH_MS } = await import('../../mam/ui/static/js/livethumb.js');
  assert.deepEqual(addRate([], { t: 10, bytes: 0 }, { t: 12, bytes: 1000 }), [4000]);
  assert.deepEqual(addRate([1], { t: 10, bytes: 500 }, { t: 12, bytes: 0 }), [1]);      // compteur reparti de zéro
  assert.deepEqual(addRate([1], { t: 10, bytes: 0 }, { t: 10, bytes: 9 }), [1]);
  assert.equal(addRate(Array(20).fill(1), { t: 0, bytes: 0 }, { t: 1, bytes: 1 }).length, 20);
  assert.equal(sparkPoints([5], 90, 22), '');
  assert.equal(sparkPoints([0, 10], 90, 22), '0.0,21.0 90.0,1.0');
  const rec = { live_status: 'live', live_segments: 4 };
  assert.equal(thumbSegment(rec, null, 0), 3);
  assert.equal(thumbSegment({ ...rec, live_segments: 0 }, null, 0), -1);
  assert.equal(thumbSegment({ ...rec, live_status: 'pending' }, null, 0), -1);
  assert.equal(thumbSegment(rec, { at: 0, index: 2 }, REFRESH_MS - 1), -1);             // image encore récente
  assert.equal(thumbSegment(rec, { at: 0, index: 2 }, REFRESH_MS), 3);
  assert.equal(thumbSegment(rec, { at: 0, index: 3 }, REFRESH_MS), -1);                 // même segment
});

test('stockage : espace occupé et stockage affiché', async () => {
  const { spaceUse, pickStorage } = await import('../../mam/ui/static/js/views/storages.js');
  assert.equal(spaceUse({ total_bytes: null, free_bytes: null }), null);
  assert.deepEqual(spaceUse({ total_bytes: 100, free_bytes: 60 }), { percent: 40, level: 'ok' });
  assert.deepEqual(spaceUse({ total_bytes: 100, free_bytes: 20 }), { percent: 80, level: 'warn' });
  assert.deepEqual(spaceUse({ total_bytes: 100, free_bytes: 0 }), { percent: 100, level: 'full' });
  const a = { id: 'a', enabled: true, state: 'mounted' }, b = { id: 'b', enabled: true, state: 'error' }, off = { id: 'c', enabled: false, state: 'error' };
  assert.equal(pickStorage([a, b], 'a'), a);
  assert.equal(pickStorage([a, b], 'supprimé'), b);       // d'abord celui à regarder
  assert.equal(pickStorage([a, off], null), a);           // déconnecté volontairement : pas une erreur
  assert.equal(pickStorage([], null), null);
});

test('ingest : canal en une ligne dans le menu de configuration', async () => {
  const { sourceLine } = await import('../../mam/ui/static/js/views/ingest.js');
  assert.equal(sourceLine({ name: 'Plateau', protocol: 'srt', listen_port: 9000, state: 'receiving' }).startsWith('Plateau · SRT · port 9000 · '), true);
  assert.equal(sourceLine({ name: 'X', protocol: 'rtmp', listen_port: null, state: 'inconnu' }), 'X · RTMP · inconnu');
});
