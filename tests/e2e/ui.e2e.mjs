// Parcours critiques de l'interface dans Firefox (WebDriver BiDi, sans dépendance).
// Lancé par tests/e2e/run_ui_e2e.sh. Usage : node ui.e2e.mjs <port-bidi> <url-ui> <dossier-captures> <pid-serveur>
import { spawn } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';

const [, , bidiPort, BASE, OUT] = process.argv;
const ws = new WebSocket(`ws://127.0.0.1:${bidiPort}/session`);
const pending = new Map();
const consoleErrors = [];
let seq = 0;
ws.onmessage = (m) => {
  const msg = JSON.parse(m.data);
  if (msg.id && pending.has(msg.id)) { const { res, rej } = pending.get(msg.id); pending.delete(msg.id); msg.type === 'error' ? rej(new Error(`${msg.error}: ${msg.message}`)) : res(msg.result); }
  else if (msg.method === 'log.entryAdded' && msg.params.level === 'error') consoleErrors.push(msg.params.text);
};
await new Promise((r) => { ws.onopen = r; });
const send = (method, params = {}) => new Promise((res, rej) => { const id = ++seq; pending.set(id, { res, rej }); ws.send(JSON.stringify({ id, method, params })); });

await send('session.new', { capabilities: {} });
await send('session.subscribe', { events: ['log.entryAdded'] });
const { contexts } = await send('browsingContext.getTree');
const context = contexts[0].context;
const results = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function js(expression) {
  const r = await send('script.evaluate', { expression, target: { context }, awaitPromise: true, resultOwnership: 'none' });
  if (r.type === 'exception') throw new Error(r.exceptionDetails.text);
  const v = r.result;
  return v.type === 'undefined' || v.type === 'null' ? null : v.value;
}
async function waitFor(expr, label, timeout = 15000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { try { if (await js(expr)) return true; } catch { /* page en transition */ } await sleep(200); }
  await shot(`echec-${label.replace(/[^a-z]/gi, '_')}`).catch(() => {});
  const where = await js('location.hash + " | " + (document.querySelector("main")?.innerText || "").slice(0, 160).split("\n").join(" / ")').catch(() => '?');
  throw new Error(`délai dépassé : ${label} [${where}]`);
}
async function step(name, fn) {
  try {
    await fn();
    const leak = await js('/\b(null|undefined|NaN|\[object Object\])\b/.exec(document.body.innerText)?.[0] ?? null').catch(() => null);
    if (leak) throw new Error(`valeur technique affichée : « ${leak} »`);
    results.push(['OK', name]);
  } catch (e) { results.push(['KO', `${name} — ${e.message}`]); }
}
const go = (hash) => js(`location.hash = ${JSON.stringify(hash)}; true`);
const shot = async (name) => { const { data } = await send('browsingContext.captureScreenshot', { context }); writeFileSync(`${OUT}/${name}.png`, Buffer.from(data, 'base64')); };
const text = () => js('document.querySelector("main").innerText');
const fill = (sel, v) => js(`(() => { const el = document.querySelector(${JSON.stringify(sel)}); el.value = ${JSON.stringify(v)}; el.dispatchEvent(new Event('input', {bubbles:true})); return true; })()`);
const click = (label, tag = 'button,a') => js(`(() => { const el = [...document.querySelectorAll(${JSON.stringify(tag)})].find(e => e.textContent.trim() === ${JSON.stringify(label)} && !e.disabled); if (!el) throw new Error('absent : ' + ${JSON.stringify(label)}); el.click(); return true; })()`);
const countLabel = (label, sel = "button,a") => js(`[...document.querySelectorAll(${JSON.stringify(sel)})].filter(e => e.textContent.trim() === ${JSON.stringify(label)} && e.offsetParent !== null).length`);
const has = (label, tag = 'button,a') => js(`[...document.querySelectorAll(${JSON.stringify(tag)})].some(e => e.textContent.trim() === ${JSON.stringify(label)})`);
const h1 = () => js('document.querySelector("h1")?.textContent');
// Vraies entrées souris / clavier (WebDriver BiDi), avec touches de modification maintenues.
const MOD = { ctrl: '\uE009', shift: '\uE008' };
async function realClick(selector, mods = []) {
  const raw = await js(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return null; el.scrollIntoView({block: 'center'});
    const r = el.getBoundingClientRect(); return JSON.stringify({x: Math.round(r.left + Math.min(r.width / 2, 40)), y: Math.round(r.top + r.height / 2)}); })()`);
  const p = raw && JSON.parse(raw);
  if (!p) throw new Error(`élément introuvable : ${selector}`);
  const down = mods.map((m) => ({ type: 'keyDown', value: MOD[m] }));
  const up = mods.map((m) => ({ type: 'keyUp', value: MOD[m] }));
  await send('input.performActions', { context, actions: [
    { type: 'key', id: 'kbd', actions: [...down, { type: 'pause' }, { type: 'pause' }, { type: 'pause' }, ...up] },
    { type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' }, actions: [
      ...down.map(() => ({ type: 'pause' })),
      { type: 'pointerMove', x: p.x, y: p.y }, { type: 'pointerDown', button: 0 }, { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
}
async function realHover(selector, fx = 0.5) {
  const raw = await js(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return null;
    const r = el.getBoundingClientRect(); return JSON.stringify({x: Math.round(r.left + r.width * ${fx}), y: Math.round(r.top + r.height / 2)}); })()`);
  const p = raw && JSON.parse(raw);
  if (!p) throw new Error(`élément introuvable : ${selector}`);
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' },
    actions: [{ type: 'pointerMove', x: p.x, y: p.y, duration: 100 }] }] });
}
async function realKey(key, mods = []) {
  await send('input.performActions', { context, actions: [{ type: 'key', id: 'kbd', actions: [
    ...mods.map((m) => ({ type: 'keyDown', value: MOD[m] })), { type: 'keyDown', value: key }, { type: 'keyUp', value: key },
    ...mods.map((m) => ({ type: 'keyUp', value: MOD[m] }))] }] });
  await send('input.releaseActions', { context });
}
async function login(email, password = 'demo-mot-de-passe') {
  await waitFor('document.querySelector("input[name=username]")', 'formulaire de connexion');
  // Le formulaire peut être redessiné juste après son affichage (retour de déconnexion) : saisie revérifiée avant l'envoi.
  for (let i = 0; i < 5; i += 1) {
    await fill('input[name=username]', email);
    await fill('input[name=password]', password);
    await new Promise((r) => setTimeout(r, 150));
    if (await js(`document.querySelector("input[name=username]")?.value === ${JSON.stringify(email)} && document.querySelector("input[name=password]")?.value !== ""`)) break;
  }
  await js('document.querySelector("main form").requestSubmit(); true');
}
const navLabels = () => js('[...document.querySelectorAll("#nav-list a")].map(a => a.textContent).join("|")');
/** Tous les liens et boutons du cadre : barre supérieure (Déposer, compte) et barre latérale (navigation, administration). */
const headerLabels = () => js('[...document.querySelectorAll("#app-header a, #app-header button, #app-sidebar a, #app-sidebar button")].map(a => a.textContent.trim()).join("|")');
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };

await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
await send('browsingContext.navigate', { context, url: `${BASE}/`, wait: 'complete' });

await step('Premier démarrage : configuration initiale → premier administrateur créé depuis l’interface', async () => {
  await waitFor('location.hash.startsWith("#/setup") && document.querySelector("h1")?.textContent === "Configuration initiale de Theia"', 'page de configuration');
  await waitFor('document.activeElement?.id === "setup-code"', 'focus code d’installation');
  await shot('00-configuration-initiale');
  // code d'installation : `python -m mam.cli setup-code` avec la MAM_SECRET_KEY de démonstration (ui_demo_server.py)
  await fill('#setup-code', 'c080-1640-20ae-722a-282a');
  await fill('#setup-username', 'admin@demo.local');   // « @ » accepté (identifiant historique), jamais exigé
  await js(`(() => { const [p, c] = document.querySelectorAll('main form input[type=password]');
    for (const el of [p, c]) { el.value = 'adminadminadmin'; el.dispatchEvent(new Event('input', {bubbles: true})); }
    document.querySelector('main form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector(".form-msg-error")?.textContent.includes("trop connu")', 'mot de passe par défaut refusé');
  await js(`(() => { const [p, c] = document.querySelectorAll('main form input[type=password]');
    for (const el of [p, c]) { el.value = 'demo-mot-de-passe'; el.dispatchEvent(new Event('input', {bubbles: true})); }
    document.querySelector('main form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'connecté comme administrateur');
  assert(await js('document.querySelector(".sidebar .brand .brand-name")?.textContent === "Theia" && document.title === "Accueil — Theia"'), 'nom Theia absent de la navigation ou du titre');
  assert((await headerLabels()).includes('Utilisateurs'), 'lien administrateur absent');
  const st = await js('fetch("/setup/status").then(r => r.json()).then(j => j.needs_setup)');
  assert(st === false, 'configuration toujours ouverte');
  await click('Se déconnecter');
});
await step('Accès sans session → page de connexion, focus sur l’identifiant', async () => {
  await go('#/');
  await waitFor('location.hash.startsWith("#/login")', 'redirection');
  await waitFor('document.activeElement?.name === "username"', 'focus identifiant');
  // Identité Theia : titre de l'onglet, volet de présentation, titre et champs étiquetés, aucune ancienne appellation
  assert(await js('document.title') === 'Connexion — Theia', `titre de l’onglet : ${await js('document.title')}`);
  assert(await js('document.querySelector(".auth-hero .auth-name")?.textContent === "Theia" && Boolean(document.querySelector(".auth-hero svg.logo"))'), 'identité Theia absente');
  assert(await js('document.querySelector("h1#page-title")?.textContent === "Connexion" && document.querySelector(".auth-panel")?.getAttribute("aria-labelledby") === "page-title"'), 'titre de la connexion');
  assert(await js('[...document.querySelectorAll(".auth-card input")].every(i => i.labels && i.labels.length === 1)'), 'champ sans étiquette');
  assert(await js('!/\\bMAM\\b/.test(document.body.innerText) && !/\\bMAM\\b/.test(document.title)'), 'ancienne appellation visible');
  await shot('01-connexion');
  // Mobile : volets empilés (présentation compacte puis formulaire), sans défilement horizontal
  await send('browsingContext.setViewport', { context, viewport: { width: 390, height: 844 } });
  await waitFor('document.querySelector(".auth-hero").getBoundingClientRect().bottom <= document.querySelector(".auth-panel").getBoundingClientRect().top + 1', 'volets empilés sur mobile');
  assert(await js('document.documentElement.scrollWidth <= window.innerWidth'), 'défilement horizontal (connexion mobile)');
  assert(await js('document.querySelector(".auth-card input[name=username]").getBoundingClientRect().top < window.innerHeight'), 'formulaire hors de l’écran sur mobile');
  await shot('01b-connexion-mobile');
  await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
});
await step('Mauvais mot de passe → message clair', async () => {
  await login('contrib@demo.local', 'faux');
  await waitFor('document.querySelector(".form-msg-error")?.textContent.includes("incorrect")', 'message erreur');
});
await step('Connexion contributeur → tableau de bord adapté au rôle', async () => {
  await login('contrib@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'tableau de bord');
  const nav = await navLabels();
  assert(nav === 'Accueil|Médias|Jobs|Ingest|Dossiers|Activité', `navigation contributeur : ${nav}`);
  const head = await headerLabels();
  assert(head.includes('Déposer') && head.includes('Mon compte') && !head.includes('Utilisateurs'), head);
  await waitFor('document.activeElement?.id === "page-title"', 'focus titre');
  assert(await js('getComputedStyle(document.querySelector(".nav-toggle")).display === "none"'), 'bouton Menu visible sur grand écran');
  await waitFor('document.querySelector("main").innerText.includes("Base de données")', 'services');
  await shot('02-tableau-de-bord-contributeur');
});
let goodId; let badId;
await step('Dépôt réel avec progression puis traitement complet (ffprobe + FFmpeg)', async () => {
  await go('#/upload');
  await waitFor('document.querySelector("input[type=file]")', 'formulaire dépôt');
  await js(`(async () => { const b = await (await fetch('/e2e/sample.mp4')).blob(); const dt = new DataTransfer();
    dt.items.add(new File([b], 'mire_test.mp4', {type: 'video/mp4'})); document.querySelector('input[type=file]').files = dt.files; return true; })()`);
  await fill('input[name=title]', 'Mire de test');
  await js('document.querySelector("main form").requestSubmit(); true');
  await waitFor('[...document.querySelectorAll("a")].some(a => a.textContent === "Ouvrir la fiche")', 'dépôt terminé');
  goodId = await js('[...document.querySelectorAll("a")].find(a => a.textContent === "Ouvrir la fiche").hash.split("/").pop()');
  await waitFor('document.querySelector(".upload-list").innerText.includes("Traitement terminé")', 'traitement', 60000);
  await shot('03-depot');
});
await step('Fichier invalide → échec de traitement visible, file non bloquée', async () => {
  await js(`(() => { const dt = new DataTransfer(); dt.items.add(new File([new Uint8Array(2048).fill(7)], 'casse.mp4', {type: 'video/mp4'}));
    document.querySelector('input[type=file]').files = dt.files; document.querySelector('main form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector(".upload-list li").innerText.includes("En échec")', 'échec visible', 30000);
  badId = await js('document.querySelector(".upload-list li a").hash.split("/").pop()');
});
await step('Organisation : accueil (recherche, médias, jobs, dossiers) et recherche depuis l’en-tête avec « / »', async () => {
  await go('#/');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil" && document.querySelector(\'a[href="#/jobs?status=failed"]\') && document.querySelector(\'a[href="#/library?status=indexed"]\')', 'accueil chargé (médias et jobs)');
  const t = await text();
  for (const s of ['Médias', 'Jobs', 'Dossiers', 'Derniers médias', 'Services']) assert(t.includes(s), `section « ${s} » absente`);
  // une seule commande de recherche : le champ de l'en-tête (plus de second champ sur l'accueil)
  assert(await js('document.querySelectorAll("form[role=search]").length === 1 && !document.querySelector("#hub-search") && Boolean(document.querySelector("#global-search"))'), 'recherche en double sur l’accueil');
  assert(await js('Boolean([...document.querySelectorAll(".folder-list a")].find(a => a.textContent.includes("Actualités") && a.textContent.includes("Modification")))'), 'dossier et niveau d’accès absents');
  assert(!t.includes('n’expose pas encore'), 'ancien message « API manquante » encore affiché');
  await shot('03b-accueil');
  // depuis une autre page, « / » mène à la recherche de l'en-tête
  await go('#/jobs');
  await waitFor('document.querySelector("h1")?.textContent === "Jobs"', 'page Jobs');
  await js('document.activeElement.blur(); document.dispatchEvent(new KeyboardEvent("keydown", { key: "/", bubbles: true })); true');
  await waitFor('document.activeElement?.id === "global-search"', 'raccourci « / »');
  await js('document.querySelector("#global-search").value = "mire"; document.querySelector("#global-search").form.requestSubmit(); true');
  await waitFor('location.hash.startsWith("#/library") && location.hash.includes("q=mire") && document.querySelector("h1")?.textContent === "Médias"', 'résultats dans Médias');
  await waitFor('document.querySelector("main").innerText.includes("Mire de test")', 'média trouvé');
});
await step('Bibliothèque : liste, vignettes, filtre statut, recherche', async () => {
  await go('#/library?view=list');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'liste');
  await shot('04-bibliotheque-liste');
  await js('document.querySelector("input[name=view][value=grid]").click(); true');
  await waitFor('document.querySelectorAll(".grid li").length === 3', 'vignettes');
  // la vidéo traitée affiche sa vraie vignette (servie par l'API avec le jeton média), l'autre un symbole
  await waitFor('[...document.querySelectorAll(".grid .thumb img")].some(i => i.complete && i.naturalWidth > 0)', 'image de vignette chargée', 20000);
  assert(await js('[...document.querySelectorAll(".grid .thumb img")].every(i => i.src.includes("/thumbnail?access=mam_media_"))'), 'URL de vignette');
  await shot('05-bibliotheque-vignettes');
  await go('#/library?status=failed&view=list');
  await waitFor('document.querySelectorAll("tbody tr").length === 1 && document.querySelector("tbody").innerText.includes("casse")', 'filtre');
  await go('#/library?q=introuvable-xyz');
  await waitFor('document.querySelector("main").innerText.includes("Aucun média ne correspond")', 'état vide');
  assert(await countLabel('Effacer les filtres') === 1, '« Effacer les filtres » en double (barre de filtres et état vide)');
  // « Déposer ici » seulement dans un dossier ; à la racine, le bouton « Déposer » de l'en-tête suffit
  await go('#/library?view=list');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'liste (racine)');
  assert(await countLabel('Déposer ici') === 0 && await countLabel('Déposer') === 1, 'dépôt en double à la racine des médias');
  const actuId = await js('fetch("/folders", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(f => f.find(x => x.name === "Actualités").id)');
  await go(`#/library?folder=${actuId}&view=list`);
  await waitFor('document.querySelector("h1")?.textContent.includes("Actualités")', 'dossier Actualités');
  assert(await countLabel('Déposer ici') === 1, '« Déposer ici » absent dans un dossier');
});
await step('Fiche média : dérivés prêts, actions selon les droits (éditeur : pas de suppression)', async () => {
  await go(`#/assets/${goodId}`);
  // vignette et proxy prêts (le format pivot, plus long, est vérifié par son propre parcours)
  const ready = (label) => `[...document.querySelectorAll(".steps li")].some(li => li.innerText.startsWith(${JSON.stringify(label)}) && li.querySelector(".badge-ready"))`;
  await waitFor(`${ready('Vignette')} && ${ready('Proxy vidéo')}`, 'dérivés', 30000);
  assert(!(await has('Supprimer')) && !(await has('Relancer le traitement')), 'actions inattendues');
  const t = await text();
  assert(t.includes('640 × 360') && t.includes('h264'), 'métadonnées');
  assert(!t.includes('ne fournit pas'), 'ancien message « aperçu non disponible » encore affiché');
  // aperçu vidéo réellement lisible : métadonnées chargées depuis le proxy (lecture partielle Range)
  await waitFor('document.querySelector(".preview video")?.readyState >= 1', 'vidéo chargée', 20000);
  const v = JSON.parse(await js('(() => { const el = document.querySelector(".preview video"); return JSON.stringify({ d: el.duration, w: el.videoWidth, poster: el.poster }); })()'));
  assert(v.d > 2 && v.w > 0 && v.poster.includes('/thumbnail?access='), `vidéo : ${JSON.stringify(v)}`);
  await js('document.querySelector(".preview video").currentTime = 1.5; true');
  await waitFor('Math.abs(document.querySelector(".preview video").currentTime - 1.5) < 0.3 && !document.querySelector(".preview video").seeking', 'déplacement dans la vidéo');
  const dl = JSON.parse(await js('fetch([...document.querySelectorAll("a")].find(a => a.textContent === "Télécharger l’original").href).then(r => JSON.stringify([r.status, r.headers.get("content-disposition") || ""]))'));
  assert(dl[0] === 200 && dl[1].startsWith('attachment'), `téléchargement de l’original : ${dl}`);
  const anon = await js(`fetch('/assets/${goodId}/proxy').then(r => r.status)`);
  assert(anon === 401, `proxy accessible sans jeton (${anon})`);
  await shot('06-fiche-media');
  await go(`#/assets/${badId}`);
  await waitFor('document.querySelector("main").innerText.includes("format non pris en charge")', 'erreur affichée');
  await click('Relancer le traitement');
  await waitFor('document.querySelector("main").innerText.includes("Relance demandée")', 'relance');
});
await step('Opérateur : aperçu sans quitter la liste (clavier), timecode et image par image, thème, aide, relance groupée', async () => {
  const key = (k, extra = '') => js(`(() => { const t = document.activeElement || document.body; t.dispatchEvent(new KeyboardEvent("keydown", { key: ${JSON.stringify(k)}, bubbles: true${extra} })); return true; })()`);
  // Médias : ↓ sélectionne et ouvre l'aperçu (lecture du proxy), Échap le ferme, Entrée ouvre la fiche
  await go('#/library?view=list&sort=title');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'liste');
  await js('document.querySelector("tbody tr td:nth-child(2)").click(); true');
  const diag = await js('JSON.stringify([document.querySelector("tbody tr")?.getAttribute("aria-selected"), document.querySelector(".preview-pane")?.hidden, document.activeElement?.tagName])');
  await waitFor('document.querySelector("tbody tr")?.getAttribute("aria-selected") === "true" && !document.querySelector(".preview-pane").hidden', `aperçu du premier média ${diag}`);
  await key('ArrowDown');
  await waitFor('document.querySelectorAll("tbody tr")[1].getAttribute("aria-selected") === "true" && document.activeElement === document.querySelectorAll("tbody tr")[1]', 'sélection au clavier');
  await waitFor('document.querySelector("#pane-title")?.textContent === "Mire de test" && document.querySelector(".preview-pane video")', 'aperçu vidéo dans le panneau');
  await waitFor('(v => v.readyState >= 1 && !v.error)(document.querySelector(".preview-pane video"))', 'proxy lisible dans le panneau', 20000);
  assert(await js('!!document.querySelector(".preview-pane .player[data-source=proxy] .player-bar")'), 'panneau Média : lecteur commun (barre de timecode)');
  assert((await text()).includes('Ouvrir la fiche') && (await text()).includes('640×360'), 'informations du panneau');
  await shot('04b-bibliotheque-apercu');
  await key('Escape');
  await waitFor('document.querySelector(".preview-pane").hidden && document.activeElement?.dataset.asset', 'aperçu fermé, focus conservé');
  await key('Enter');
  await waitFor('document.querySelector("h1")?.textContent === "Mire de test"', 'fiche ouverte au clavier');
  // Fiche : timecode SMPTE et image par image (→), cadence lue dans les métadonnées
  await waitFor('document.querySelector(".tc") && (v => v.readyState >= 1)(document.querySelector(".preview video"))', 'lecteur et timecode', 20000);
  await js('document.activeElement.blur(); true');
  await key('ArrowRight');
  await key('ArrowRight');
  await waitFor('document.querySelector(".tc").textContent === "00:00:00:02"', 'deux images en avant (timecode)');
  await key('Home');
  await waitFor('document.querySelector(".tc").textContent === "00:00:00:00"', 'retour au début');
  assert(!(await js('document.querySelector(".player-bar").innerText.includes("supposé")')), 'cadence non lue');
  // Aide des raccourcis (?) et thème clair / sombre
  await key('?');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Raccourcis clavier")', 'aide des raccourcis');
  await shot('06b-aide-raccourcis');
  await js('document.querySelector("dialog[open]").close(); true');
  await click('Clair');
  await waitFor('document.documentElement.dataset.theme === "light"', 'thème clair');
  await shot('06c-fiche-theme-clair');
  await click('Sombre');
  await waitFor('document.documentElement.dataset.theme === "dark"', 'thème sombre');
  // Jobs : pastille d'échecs dans la navigation, relance groupée proposée avec confirmation
  await waitFor('document.querySelector("a[data-nav=jobs]")?.dataset.badge === "2"', 'pastille Jobs : 2 échecs');
  await go('#/jobs?status=failed');
  await waitFor('document.querySelector("#retry-all")?.textContent.includes("(2)")', 'relance groupée');
  await js('document.querySelector("#retry-all").click(); true');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Relancer 2 jobs en échec")', 'confirmation');
  await click('Annuler', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]") && document.querySelectorAll("tr.job-row.is-failed").length === 2', 'annulé : rien relancé');
});
await step('Jobs : liste, relance par clic droit, menu au clavier, bouton sans clic droit', async () => {
  assert((await navLabels()).includes('Jobs'), 'entrée « Jobs » absente du menu');
  // Fiche d'un média dont seuls des jobs ont échoué : relance sur chaque ligne de « Traitements », pas de bouton global en double
  const retId = await js('fetch("/assets?q=Reportage%20%C3%A0%20retraiter", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(d => d.items[0].id)');
  await go(`#/assets/${retId}`);
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Relancer le proxy") && [...document.querySelectorAll("button")].some(b => b.textContent === "Relancer la vignette")', 'relances par job sur la fiche');
  assert(!(await has('Relancer le traitement')), '« Relancer le traitement » en double des relances par job');
  await go('#/jobs');
  const rowSel = (kind) => `[...document.querySelectorAll("tr.job-row")].find(r => r.innerText.includes("Reportage à retraiter") && r.innerText.includes(${JSON.stringify(kind)}))`;
  await waitFor(`${rowSel('Proxy vidéo')}?.querySelector(".badge-failed") && ${rowSel('Vignette')}?.querySelector(".badge-failed")`, 'deux jobs en échec');
  assert((await text()).includes('échec simulé'), 'erreur du job non affichée');
  // 1. clic droit sur le job du proxy → menu contextuel → « Relancer le job »
  await js(`(() => { const r = ${rowSel('Proxy vidéo')}; const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 40, clientY: b.top + 10 })); return true; })()`);
  await waitFor('document.querySelector(".context-menu[role=menu]") && document.activeElement?.getAttribute("role") === "menuitem"', 'menu contextuel ouvert, focus sur la 1re action');
  await shot('07b-jobs-menu-contextuel');
  await click('Relancer le job');
  await waitFor('document.querySelector("main").innerText.includes("Relance demandée : proxy vidéo")', 'relance du proxy');
  await waitFor(`${rowSel('Proxy vidéo')}?.querySelector(".badge-ready")`, 'proxy prêt après relance (FFmpeg réel)', 40000);
  // 2. clavier : touche Menu sur la ligne de la vignette → menu ; Échap le ferme et rend le focus à la ligne
  await js(`(() => { const r = ${rowSel('Vignette')}; r.focus(); r.dispatchEvent(new KeyboardEvent('keydown', { key: 'ContextMenu', bubbles: true })); return true; })()`);
  await waitFor('document.activeElement?.getAttribute("role") === "menuitem"', 'menu ouvert au clavier');
  await js('document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true');
  await waitFor(`!document.querySelector(".context-menu") && document.activeElement === ${rowSel('Vignette')}`, 'menu fermé, focus rendu');
  // 3. commande sans clic droit : bouton « Relancer » de la ligne
  await js(`(() => { [...${rowSel('Vignette')}.querySelectorAll("button")].find(b => b.textContent === "Relancer").click(); return true; })()`);
  await waitFor(`${rowSel('Vignette')}?.querySelector(".badge-ready")`, 'vignette prête après relance', 40000);
  await shot('07c-jobs-relances');
});
await step('Clic droit sur un asset : relancer proxy et vignette (confirmation, suivi, FFmpeg réel), sans doublon', async () => {
  await go('#/library?view=list');
  const row = '[...document.querySelectorAll("[data-asset]")].find(r => r.innerText.includes("Reportage à retraiter"))';
  await waitFor(row, 'média dans la liste');
  const menuOn = () => js(`(() => { const r = ${row}; const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 60, clientY: b.top + 10 })); return true; })()`);
  // 1. proxy déjà prêt (relancé à l'étape Jobs) : confirmation ; Annuler ne lance rien
  await menuOn();
  await waitFor('document.querySelector(".context-menu[role=menu]")?.innerText.includes("Relancer la création du proxy")', 'menu contextuel de l’asset');
  await shot('07d-asset-menu-contextuel');
  await click('Relancer la création du proxy', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Remplacer le proxy vidéo ?")', 'confirmation de remplacement');
  await click('Annuler', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("Relance annulée")', 'annulation signalée');
  // 2. confirmation → job lancé, suivi jusqu'au proxy prêt (worker FFmpeg réel)
  await menuOn();
  await click('Relancer la création du proxy', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation');
  await click('Remplacer', 'dialog button');
  await waitFor('/Le proxy vidéo de « Reportage à retraiter » : en (attente|cours)/.test(document.querySelector("main").innerText) || document.querySelector("main").innerText.includes("est prêt.")', 'lancement affiché');
  // anti-doublon côté API : une seconde demande pendant le job est refusée (409) ou arrive après la fin (202 avec confirmation)
  await waitFor('document.querySelector("main").innerText.includes("Le proxy vidéo de « Reportage à retraiter » est prêt.")', 'proxy régénéré', 40000);
  await shot('07e-asset-proxy-regenere');
  // 3. vignette au clavier (Maj+F10), confirmation, suivi jusqu'à « prête »
  await js(`(() => { const r = ${row}; r.focus(); r.dispatchEvent(new KeyboardEvent('keydown', { key: 'F10', shiftKey: true, bubbles: true })); return true; })()`);
  await waitFor('document.activeElement?.getAttribute("role") === "menuitem"', 'menu au clavier');
  await click('Relancer la création de la vignette', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Remplacer la vignette ?")', 'confirmation vignette');
  await click('Remplacer', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("La vignette de « Reportage à retraiter » est prête.")', 'vignette régénérée', 40000);
  // 4. double demande simultanée par l'API : un seul job accepté
  const id = await js(`${row}.dataset.asset`);
  const codes = await js(`Promise.all([1, 2].map(() => fetch('/assets/${id}/derivatives/thumbnail/regenerate', {method: 'POST',
    headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: '{"replace": true}'}).then(r => r.status))).then(c => c.sort().join(','))`);
  assert(codes === '202,409', `doublon : ${codes}`);
  // 5. statut visible dans Jobs pour cet asset
  await go(`#/jobs?asset=${id}`);
  await waitFor('[...document.querySelectorAll("tr.job-row")].filter(r => r.innerText.includes("Reportage à retraiter")).length >= 2', 'jobs de l’asset listés');
  await waitFor('[...document.querySelectorAll("tr.job-row")].find(r => r.innerText.includes("Vignette"))?.querySelector(".badge-ready")', 'vignette prête dans Jobs', 40000);
});
await step('Jobs : « Supprimer le job » refusé sans droit de suppression (rôle Modification)', async () => {
  const thumbRow = '[...document.querySelectorAll("tr.job-row")].find(r => r.innerText.includes("Reportage à retraiter") && r.innerText.includes("Vignette"))';
  await waitFor(thumbRow, 'job de la vignette listé');
  await js(`(() => { const r = ${thumbRow}; const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 40, clientY: b.top + 10 })); return true; })()`);
  await waitFor('[...document.querySelectorAll(".context-menu button")].some(b => b.textContent === "Supprimer le job" && b.getAttribute("aria-disabled") === "true" && /Droit de suppression/.test(b.title))', 'action grisée, raison donnée');
  assert(await js('[...document.querySelectorAll(".context-menu button")].map(b => b.textContent).join("|") === "Relancer le job|Ouvrir le média|Voir tous les jobs de ce média|Supprimer le job"'), 'autres actions du menu conservées');
  await js('document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true');
  await waitFor('!document.querySelector(".context-menu")', 'menu fermé');
  const id = await js(`${thumbRow}.dataset.job`);
  const code = await js(`fetch('/jobs/${id}', {method: 'DELETE', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  assert(code === 403, `suppression sans droit par l'API : ${code}`);
});
await step('Glisser-déposer : cible autorisée et refusée visibles, classement, puis « Déplacer » au clavier', async () => {
  await go('#/library?view=list');
  const row = `document.querySelector('tr[data-asset="${goodId}"]')`;
  await waitFor(`${row}?.getAttribute("draggable") === "true"`, 'média glissable');
  const btn = (name) => `[...document.querySelectorAll(".tree button[data-folder]")].find(b => b.textContent === ${JSON.stringify(name)})`;
  await js(`(() => { window.__dt = new DataTransfer(); ${row}.dispatchEvent(new DragEvent('dragstart', { bubbles: true, dataTransfer: window.__dt })); return true; })()`);
  await waitFor(`${btn('À trier')}?.classList.contains('drop-ok') && ${btn('Archives')}?.classList.contains('drop-no') && ${btn('Actualités')}?.classList.contains('drop-no')`, 'cibles signalées');
  await shot('07d-glisser-cibles');
  // cible en lecture seule : le dépôt n'est pas accepté (dragover non annulé)
  const refused = await js(`(() => { const e = new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: window.__dt }); ${btn('Archives')}.dispatchEvent(e); return !e.defaultPrevented; })()`);
  assert(refused, 'dépôt accepté sur un dossier en lecture seule');
  await js(`(() => { const t = ${btn('À trier')}; const o = { bubbles: true, cancelable: true, dataTransfer: window.__dt };
    t.dispatchEvent(new DragEvent('dragover', o)); t.dispatchEvent(new DragEvent('drop', o)); return true; })()`);
  await waitFor('document.querySelector("main").innerText.includes("classé dans « À trier »")', 'message de classement');
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}';
  const folderName = async () => js(`(async () => { const a = await fetch('/assets/${goodId}', ${auth}).then(r => r.json());
    const f = await fetch('/folders', ${auth}).then(r => r.json()); return f.find(x => x.id === a.folder_id).name; })()`);
  assert((await folderName()) === 'À trier', 'média non déplacé');
  // l'API refuse aussi le déplacement vers un dossier en lecture seule
  const archivesId = await js(`fetch('/folders', ${auth}).then(r => r.json()).then(f => f.find(x => x.name === 'Archives').id)`);
  const body = JSON.stringify(JSON.stringify({ folder_id: archivesId }));
  const apiStatus = await js(`fetch('/assets/${goodId}/move', {method: 'POST', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: ${body}}).then(r => r.status)`);
  assert(apiStatus === 403, `API : déplacement vers lecture seule → ${apiStatus}`);
  // alternative sans souris : formulaire « Déplacer vers » de la fiche
  await go(`#/assets/${goodId}`);
  await waitFor('document.querySelector("#move-target")', 'formulaire de déplacement');
  await js(`(() => { const s = document.querySelector('#move-target'); s.value = [...s.options].find(o => o.textContent.endsWith('Actualités')).value;
    s.closest('form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("main").innerText.includes("Média classé dans « Actualités »")', 'déplacé par le formulaire');
  assert((await folderName()) === 'Actualités', 'retour dans Actualités');
});
await step('Métadonnées personnalisées : ajout de paires clé/valeur, erreurs signalées, enregistrement, affichage', async () => {
  await go(`#/assets/${goodId}`);
  await waitFor('document.querySelector("#meta-edit")', 'bouton métadonnées');
  await js('document.querySelector("#meta-edit").click(); true');
  await waitFor('document.activeElement?.classList.contains("meta-key")', 'focus sur la première clé');
  const setRow = (i, k, v) => js(`(() => { const r = document.querySelectorAll('.meta-form tbody tr')[${i}];
    r.querySelector('.meta-key').value = ${JSON.stringify(k)}; r.querySelector('.meta-val').value = ${JSON.stringify(v)}; return true; })()`);
  await setRow(0, 'Réalisateur', 'Agnès Varda');
  await click('Ajouter une paire');
  await setRow(1, 'réalisateur', 'doublon');
  await click('Ajouter une paire');
  await setRow(2, 'Lieu', '');
  await js('document.querySelector(".meta-form").requestSubmit(); true');
  await waitFor('document.querySelectorAll(".meta-form [aria-invalid=true]").length === 2 && document.querySelector("main").innerText.includes("2 erreurs")', 'erreurs signalées');
  assert(await js('document.activeElement.getAttribute("aria-invalid") === "true"'), 'focus non placé sur la première erreur');
  await shot('07e-metadonnees-erreurs');
  await setRow(1, 'Saison', '2');
  await setRow(2, 'Lieu', 'Sète\nPlage');
  await js('document.querySelector(".meta-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Métadonnées enregistrées (3 paires)")', 'enregistrement');
  await go('#/library');
  await waitFor('document.querySelector("h1")?.textContent === "Médias"', 'bibliothèque');
  await go(`#/assets/${goodId}`);
  await waitFor('[...document.querySelectorAll(".custom-meta dt")].map(d => d.textContent).join("|") === "Réalisateur|Saison|Lieu"', 'paires affichées après rechargement');
  assert(await js('[...document.querySelectorAll(".custom-meta dd")].some(d => d.textContent === "Sète\\nPlage")'), 'valeur multiligne');
  await shot('07f-metadonnees-enregistrees');
});
await step('Dossiers (explorateur) : arborescence au clavier, création avec conflit, renommage, glisser-déposer avec annulation, refus, déplacement groupé confirmé, suppression', async () => {
  const actu = await js('fetch("/folders", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(f => f.find(x => x.name === "Actualités").id)');
  await go(`#/folders?id=${actu}`);
  await waitFor('document.querySelector("h2#h-contents")?.textContent === "Actualités" && document.querySelector("tr[data-asset]")', 'contenu d’Actualités');
  // clavier : flèche bas dans l'arborescence
  await js('(() => { const t = document.querySelector("[role=treeitem][tabindex=\'0\']"); t.focus(); t.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); return true; })()');
  assert(await js('document.activeElement?.getAttribute("role") === "treeitem" && document.activeElement.tabIndex === 0'), 'focus clavier dans l’arborescence');
  await shot('17a-dossiers-explorateur');
  // création : conflit de nom (casse ignorée), puis création
  await js('document.querySelector("#new-folder").click(); true');
  await waitFor('document.activeElement?.id === "folder-name"', 'formulaire de dossier');
  await fill('#folder-name', 'à TRIER');
  await js('document.querySelector("#folder-name").closest("form").requestSubmit(); true');
  await waitFor('document.querySelector("#folder-name")?.getAttribute("aria-invalid") === "true" && document.querySelector("main").innerText.includes("existe déjà")', 'conflit de nom');
  await fill('#folder-name', 'Montage');
  await js('document.querySelector("#folder-name").closest("form").requestSubmit(); true');
  await waitFor('[...document.querySelectorAll(".folder-tile")].some(t => t.textContent.includes("Montage"))', 'sous-dossier créé');
  // renommage (dans le sous-dossier)
  await js('[...document.querySelectorAll(".folder-tile")].find(t => t.textContent.includes("Montage")).click(); true');
  await waitFor('document.querySelector("h2#h-contents")?.textContent === "Montage" && document.querySelector("main").innerText.includes("Ce dossier est vide")', 'dossier vide');
  await js('document.querySelector("#rename-folder").click(); true');
  await waitFor('document.activeElement?.id === "folder-name"', 'formulaire de renommage');
  await fill('#folder-name', 'Montage final');
  await js('document.querySelector("#folder-name").closest("form").requestSubmit(); true');
  await waitFor('document.querySelector("h2#h-contents")?.textContent === "Montage final"', 'renommé');
  const montage = await js('new URLSearchParams(location.hash.split("?")[1]).get("id")');
  // glisser-déposer d'un média sur la vignette du sous-dossier (mêmes accès : pas de confirmation), puis annulation
  await go(`#/folders?id=${actu}`);
  await waitFor(`document.querySelector('tr[data-asset="${goodId}"]')`, 'média glissable');
  const dragTo = (sel) => js(`(() => { const dt = new DataTransfer(); document.querySelector('tr[data-asset="${goodId}"]').dispatchEvent(new DragEvent('dragstart', { bubbles: true, dataTransfer: dt }));
    const t = ${sel}; const o = { bubbles: true, cancelable: true, dataTransfer: dt }; const over = new DragEvent('dragover', o); t.dispatchEvent(over);
    const accepted = over.defaultPrevented; const status = document.querySelector('.drop-status').innerText; if (accepted) t.dispatchEvent(new DragEvent('drop', o)); else document.querySelector('tr[data-asset="${goodId}"]').dispatchEvent(new DragEvent('dragend', { bubbles: true }));
    return JSON.stringify({ accepted, status }); })()`);
  const archives = '[...document.querySelectorAll("[role=treeitem]")].find(b => b.textContent.includes("Archives"))';
  const refused = JSON.parse(await dragTo(archives));
  assert(!refused.accepted && refused.status.includes('Modification'), `dépôt sur un dossier en lecture seule : ${JSON.stringify(refused)}`);
  const ok = JSON.parse(await dragTo('[...document.querySelectorAll(".folder-tile")].find(t => t.textContent.includes("Montage final"))'));
  assert(ok.accepted && ok.status.includes('Déposer dans « Actualités › Montage final »'), `destination affichée : ${JSON.stringify(ok)}`);
  await waitFor('document.querySelector("main").innerText.includes("déplacé vers « Montage final »") && document.querySelector("#undo-move")', 'déplacé sans confirmation');
  assert(!(await js('Boolean(document.querySelector("dialog[open]"))')), 'confirmation inattendue (mêmes accès)');
  await shot('17b-dossiers-deplace');
  await js('document.querySelector("#undo-move").click(); true');
  await waitFor(`document.querySelector("main").innerText.includes("déplacé vers « Actualités »") && document.querySelector('tr[data-asset="${goodId}"]')`, 'annulé');
  // déplacement groupé (2 médias) : confirmation, puis retour
  const checkAll = () => js('[...document.querySelectorAll("tr[data-asset] input[type=checkbox]")].slice(0, 2).forEach(c => c.click()); true');
  // Sélection par raccourcis (vraies entrées) : Ctrl + clic sur la 1re ligne, Maj + clic sur la 2e (plage).
  const exRows = JSON.parse(await js('JSON.stringify([...document.querySelectorAll("tr[data-asset]")].map(t => t.dataset.asset))'));
  await realClick(`tr[data-asset="${exRows[0]}"] td:last-child`, ['ctrl']);
  await waitFor('document.querySelector(".selection-bar").innerText.includes("1 sélectionné")', 'explorateur : Ctrl + clic');
  await realClick(`tr[data-asset="${exRows[1]}"] td:last-child`, ['shift']);
  await waitFor('document.querySelector("#move-select") && document.querySelector(".selection-bar").innerText.includes("2 sélectionnés")', 'explorateur : Maj + clic');
  assert(await js('location.hash.startsWith("#/folders")'), 'Ctrl/Maj + clic a quitté l’explorateur');
  await js(`(() => { const s = document.querySelector('#move-select'); s.value = ${JSON.stringify(montage)}; [...document.querySelectorAll('.selection-bar button')].find(b => b.textContent === 'Déplacer').click(); return true; })()`);
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Déplacer 2 médias") && document.querySelector("dialog[open]").innerText.includes("fichier physique n’est ni déplacé ni modifié")', 'confirmation du déplacement groupé');
  await shot('17c-dossiers-confirmation');
  await click('Déplacer', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("2 médias déplacés")', 'déplacement groupé');
  // suppression : refusée tant que le dossier contient des médias
  await go(`#/folders?id=${montage}`);
  await waitFor('document.querySelectorAll("tr[data-asset]").length === 2', 'contenu déplacé');
  await js('document.querySelector("#delete-folder").click(); true');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation de suppression');
  await click('Supprimer le dossier', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("Suppression impossible") && document.querySelector("main").innerText.includes("2 média(s)")', 'suppression refusée');
  await checkAll();
  await waitFor('document.querySelector("#move-select")', 'sélection 2');
  await js(`(() => { const s = document.querySelector('#move-select'); s.value = ${JSON.stringify(actu)}; [...document.querySelectorAll('.selection-bar button')].find(b => b.textContent === 'Déplacer').click(); return true; })()`);
  await waitFor('document.querySelector("dialog[open]")', 'confirmation retour');
  await click('Déplacer', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("Ce dossier est vide")', 'dossier vidé');
  await js('document.querySelector("#delete-folder").click(); true');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation de suppression 2');
  await click('Supprimer le dossier', 'dialog button');
  await waitFor('document.querySelector("h2#h-contents")?.textContent === "Actualités" && !document.querySelector("main").innerText.includes("Montage final")', 'dossier supprimé');
});
await step('Token d’API affiché une seule fois puis effacé du DOM', async () => {
  await go('#/account');
  await waitFor('document.querySelector("main").innerText.includes("Nouveau token")', 'compte');
  await js(`(() => { const f = [...document.querySelectorAll('form')].find(f => f.innerText.includes('Nouveau token'));
    f.querySelector('input[type=text]').value = 'script e2e'; f.requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("dialog input")?.value.startsWith("mam_pat_")', 'dialogue token');
  const token = await js('document.querySelector("dialog input").value');
  await shot('07-token-une-fois');
  await click('J’ai copié le token');
  await waitFor('document.querySelector("main").innerText.includes("script e2e")', 'liste tokens');
  assert(!(await js(`document.documentElement.outerHTML.includes(${JSON.stringify(token)}) || [...document.querySelectorAll('input')].some(i => i.value === ${JSON.stringify(token)})`)), 'token encore présent');
});
await step('Session révoquée → retour à la connexion avec message, puis retour à la page demandée', async () => {
  await js(`(async () => { const t = sessionStorage.getItem('mam.session'); const h = {Authorization: 'Bearer ' + t};
    const s = (await (await fetch('/auth/sessions', {headers: h})).json()).find(x => x.current);
    await fetch('/auth/sessions/' + s.id, {method: 'DELETE', headers: h}); return true; })()`);
  await go('#/library?status=indexed');
  await waitFor('location.hash.startsWith("#/login") && document.querySelector("main").innerText.includes("expiré")', 'session expirée');
  await shot('08-session-expiree');
  await login('contrib@demo.local');
  await waitFor('location.hash === "#/library?status=indexed"', 'retour page demandée');
});
await step('Déconnexion', async () => {
  await click('Se déconnecter');
  await waitFor('document.querySelector("main").innerText.includes("Vous êtes déconnecté")', 'déconnecté');
  assert(!(await js('sessionStorage.getItem("mam.session")')), 'jeton non effacé');
});
await step('Lecteur : lecture seule, pas de dépôt, administration refusée', async () => {
  await login('lecteur@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'tableau de bord');
  const head = await headerLabels();
  assert(!head.includes('Déposer') && !head.includes('Utilisateurs'), head);
  await go(`#/assets/${goodId}`);
  await waitFor('document.querySelector("main").innerText.includes("lecture seule")', 'lecture seule');
  assert(!(await has('Supprimer')), 'suppression visible');
  await waitFor('document.querySelectorAll(".custom-meta dt").length === 3', 'métadonnées lisibles par le lecteur');
  assert(!(await js('Boolean(document.querySelector("#meta-edit"))')), 'modification des métadonnées proposée au lecteur');
  const st = await js(`fetch('/assets/${goodId}/metadata', {method: 'PUT', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: '{"items": []}'}).then(r => r.status)`);
  assert(st === 403, `API : lecteur modifie les métadonnées → ${st}`);
  await go('#/library?view=list');
  await waitFor('document.querySelector("[data-asset]")', 'liste lecteur');
  await js(`(() => { const r = document.querySelector("[data-asset]"); r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 300, clientY: 300 })); return true; })()`);
  await waitFor('[...document.querySelectorAll(".context-menu button")].filter(b => b.textContent.startsWith("Relancer la création") && b.getAttribute("aria-disabled") === "true").length === 2', 'relances désactivées pour le lecteur');
  await js('document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true');
  await go('#/admin/users');
  await waitFor('document.querySelector("main").innerText.includes("Accès refusé")', 'refus utilisateurs');
  await go('#/upload');
  await waitFor('document.querySelector("main").innerText.includes("Accès refusé")', 'refus dépôt');
  await shot('09-lecteur-acces-refuse');
  await click('Se déconnecter');
});
await step('Administrateur : utilisateurs, droits par dossier, audit, suppression confirmée', async () => {
  await login('admin@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'tableau de bord');
  await go('#/admin/users');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'utilisateurs');
  await shot('10-admin-utilisateurs');
  const actu = await js('fetch("/folders", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(f => f.find(x => x.name === "Actualités").id)');
  await go(`#/admin/folders?id=${actu}`);
  await waitFor('document.querySelector("main").innerText.includes("contrib@demo.local")', 'droits');
  await shot('11-dossiers-droits');
  await go('#/activity?tab=audit');
  await waitFor('document.querySelector("main").innerText.includes("Qui a fait quoi") && document.querySelectorAll("tbody tr").length > 3', 'audit');
  await shot('12-activite-audit');
  await go(`#/assets/${goodId}`);
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Supprimer")', 'bouton supprimer');
  await click('Supprimer');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("définitive")', 'confirmation');
  await shot('13-confirmation-suppression');
  await click('Annuler');
  await waitFor('!document.querySelector("dialog")', 'annulé');
  await click('Supprimer');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation 2');
  await click('Supprimer définitivement');
  await waitFor('location.hash.startsWith("#/library")', 'retour bibliothèque');
  const status = await js(`fetch('/assets/${goodId}', {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  assert(status === 404, `asset toujours présent (${status})`);
});
await step('Jobs : « Supprimer le job » par clic droit (administrateur : confirmation nommant le job, annulation, retrait)', async () => {
  const retId = await js('fetch("/assets?q=Reportage%20%C3%A0%20retraiter", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(d => d.items[0].id)');
  await go(`#/jobs?asset=${retId}`);
  const thumbRow = '[...document.querySelectorAll("tr.job-row")].find(r => r.innerText.includes("Reportage à retraiter") && r.innerText.includes("Vignette"))';
  const menuOn = () => js(`(() => { const r = ${thumbRow}; const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 40, clientY: b.top + 10 })); return true; })()`);
  await waitFor(thumbRow, 'job de la vignette listé');
  await menuOn();
  await waitFor('[...document.querySelectorAll(".context-menu button")].some(b => b.textContent === "Supprimer le job" && b.classList.contains("is-danger") && b.getAttribute("aria-disabled") !== "true")', 'action « Supprimer le job » proposée');
  assert(await js('[...document.querySelectorAll(".context-menu button")].map(b => b.textContent).join("|").startsWith("Relancer le job|Ouvrir le média")'), 'autres actions du menu conservées');
  await click('Supprimer le job', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("vignette de « Reportage à retraiter »") && document.querySelector("dialog[open]").innerText.includes("Le fichier produit est conservé")', 'confirmation nommant le job et ses conséquences');
  await shot('07f-jobs-supprimer-confirmation');
  await click('Annuler', 'dialog button');
  await waitFor(`!document.querySelector("dialog[open]") && !!(${thumbRow})`, 'annulé : job toujours listé');
  await menuOn();
  await click('Supprimer le job', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation');
  await click('Supprimer le job', 'dialog button');
  await waitFor(`document.querySelector("main").innerText.includes("Job supprimé : vignette de « Reportage à retraiter »") && !(${thumbRow})`, 'job retiré de la liste, succès affiché');
  assert(await js('[...document.querySelectorAll("tr.job-row")].some(r => r.innerText.includes("Reportage à retraiter") && r.innerText.includes("Proxy vidéo"))'), 'autre job du média conservé');
  // la vignette elle-même n'est pas détruite : toujours prête sur la fiche du média
  const st = await js('fetch(location.hash.split("asset=")[1] ? "/assets/" + location.hash.split("asset=")[1].split("&")[0] : "", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(a => (a.derivatives || []).find(d => d.kind === "thumbnail")?.status)');
  assert(st === 'ready', `vignette après suppression du job : ${st}`);
  await shot('07g-jobs-supprime');
});
await step('Ingest SRT : source créée (erreurs signalées), vrai flux reçu, enregistré puis indexé dans la médiathèque', async () => {
  await go('#/ingest');
  await waitFor('document.querySelector("#new-source")', 'page Ingest');
  await waitFor('document.querySelector("main").innerText.includes("Aucune source")', 'état vide des sources');
  // Timeline des sources (remplace la vue des sources) : vide tant qu'il n'y a aucune source
  assert(await js('document.querySelector(".ingest-timeline .itl-empty")?.textContent === "Aucune source."'), 'timeline vide');
  assert(await countLabel('Nouvelle source') === 1, '« Nouvelle source » en double (en-tête et état vide)');
  // MXL : un seul parcours, la page MXL ; la page Ingest ne propose que SRT.
  assert(!(await js('Boolean(document.querySelector("#h-mxl") || document.querySelector("#new-mxl-source"))')), 'MXL encore présent sur la page Ingest');
  assert(!(await text()).includes('MXL'), 'mention de MXL sur la page Ingest');
  await js('document.querySelector("#new-source").click(); true');
  await waitFor('document.activeElement?.id === "src-name"', 'formulaire de source');
  const PASS = 'phrase-secrete-e2e-42';
  await fill('#src-name', 'Plateau test');
  await js(`(() => { const s = document.querySelector('#src-folder_id'); s.value = [...s.options].find(o => o.textContent.endsWith('Actualités')).value; return true; })()`);
  await fill('#src-port', '19600');
  // Parcours guidé : options SRT techniques repliées par défaut (mode avancé)
  assert(await js('!document.querySelector("details.advanced").open && !document.querySelector("#src-latency_ms").checkVisibility()'), 'options avancées affichées par défaut');
  assert((await text()).includes('MPEG-TS') && (await text()).includes('Format pivot'), 'format d’enregistrement non expliqué');
  await fill('#src-passphrase', 'court');
  await js('document.querySelector("#src-test").click(); true');
  await waitFor('document.querySelector("#src-passphrase")?.getAttribute("aria-invalid") === "true"', 'test : erreur phrase secrète près du champ');
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("#src-passphrase")?.getAttribute("aria-invalid") === "true" && document.activeElement?.id === "src-passphrase"', 'erreur phrase secrète');
  await shot('14a-ingest-erreur');
  await fill('#src-passphrase', PASS);
  await js('document.querySelector("#src-test").click(); true');
  await waitFor('document.querySelector(".checklist")?.innerText.includes("Configuration valide") && document.querySelector(".checklist").innerText.includes("srt://")', 'test de configuration réussi');
  await shot('14a2-ingest-test');
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Source « Plateau test » créée")', 'source créée');
  await waitFor('document.querySelector(".itl-row[data-tl-source] .itl-dot.is-listening")', 'en écoute', 20000);
  // Commandes de la source : menu ⋯ de sa ligne
  const sourceAction = async (label) => {
    await js('document.querySelector(".itl-more").click(); true');
    await click(label, '.context-menu button');
  };
  await sourceAction('Copier l’adresse de l’émetteur');
  await waitFor('document.querySelector("main").innerText.includes("Adresse de « Plateau test »")', 'adresse affichée');
  const addr = await js('/srt:\\/\\/\\S+/.exec(document.querySelector("main").innerText)[0]');
  assert(addr.startsWith('srt://127.0.0.1:19600?mode=caller'), `adresse : ${addr}`);
  assert(!(await js(`document.documentElement.outerHTML.includes(${JSON.stringify(PASS)})`)), 'phrase secrète présente dans la page');
  await shot('14b-ingest-en-ecoute');
  assert(await js('!!document.querySelector(".itl-row[data-tl-source] .itl-dot.is-listening") && document.querySelector(".itl-row[data-tl-source]").innerText.includes("Plateau test")'), 'source en écoute sur la timeline');
  // REC / STOP : sans REC rien n'est enregistré ; REC armé avant l'émetteur → « en attente du flux »
  assert(await js('(r => r.querySelector(".itl-btn-rec:not(:disabled)") && r.querySelector(".itl-btn-stop:disabled"))(document.querySelector(".itl-row[data-tl-source]"))'), 'REC actif, STOP inactif');
  await js('document.querySelector(".itl-btn-rec").click(); true');
  await waitFor('document.querySelector(".itl-row[data-tl-source]").innerText.includes("REC armé · en attente du flux") && document.activeElement?.classList.contains("itl-btn-stop")', 'REC armé, focus sur STOP');
  const sender = spawn('ffmpeg', ['-nostdin', '-v', 'error', '-re', '-f', 'lavfi', '-i', 'testsrc=duration=30:size=320x240:rate=25',
    '-f', 'lavfi', '-i', 'sine=duration=30', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
    '-c:a', 'aac', '-f', 'mpegts', '-passphrase', PASS, '-pbkeylen', '16', 'srt://127.0.0.1:19600?mode=caller'], { stdio: 'ignore' });
  await waitFor('document.querySelector("[data-live-row]")?.innerText.includes("Plateau test")', 'réception visible', 15000);
  await waitFor('document.querySelector("[data-live-row]")?.innerText.includes("Mbit/s") && document.querySelector("[data-live-row]").innerText.includes("AES-128")', 'débit et informations techniques pendant la réception', 10000);
  // Prévenir avant d'interrompre un flux : redémarrer l'écoute pendant la réception demande confirmation
  await sourceAction('Redémarrer l’écoute');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Un flux est en cours de réception")', 'confirmation avant interruption');
  await click('Annuler', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]") && document.querySelector("[data-live-row]")', 'réception non interrompue');
  await shot('14c-ingest-reception');
  // Timeline : bloc « En enregistrement » qui finit sur la ligne « maintenant » ; clic → détail de l'enregistrement
  await waitFor('document.querySelector(".itl-block.itl-receiving")', 'enregistrement en cours sur la timeline', 15000);
  assert(await js('(b => { const n = document.querySelector(".itl-now").getBoundingClientRect(), r = b.getBoundingClientRect(); return Math.abs(r.right - n.left) < 12; })(document.querySelector(".itl-block.itl-receiving"))'), 'bloc en cours aligné sur « maintenant »');
  await js('document.querySelector(".itl-block.itl-receiving").click(); true');
  await waitFor('document.querySelector("[data-tl-detail] h3")?.textContent.startsWith("Plateau test") && document.querySelector(".itl-block.itl-receiving[aria-pressed=true]")', 'détail de l’enregistrement sélectionné');
  // Zoom et navigation : « Suivre le direct » se désactive en reculant, se réactive au clic
  await js('document.querySelector("[data-key=tl-zoom-120]").click(); true');
  await waitFor('document.querySelector("[data-key=tl-zoom-120]").getAttribute("aria-pressed") === "true" && document.querySelectorAll(".itl-head .itl-tick").length === 8', 'zoom 2 h (graduations de 15 min)');
  await js('document.querySelector("[data-key=tl-prev]").click(); true');
  await waitFor('document.querySelector("[data-key=itl-follow]").getAttribute("aria-pressed") === "false"', 'suivi du direct désactivé en reculant');
  await js('document.querySelector("[data-key=itl-follow]").click(); true');
  await waitFor('document.querySelector("[data-key=itl-follow]").getAttribute("aria-pressed") === "true" && document.querySelector(".itl-now")', 'retour au direct');
  await shot('14c1-ingest-timeline');
  // Proxy en cours de création : lisible dans le navigateur pendant la réception (HLS fMP4 H.264, lecteur MSE)
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Regarder en direct")', 'proxy en direct disponible', 20000);
  // Survol du bloc en cours d'enregistrement : aperçu du direct (proxy en cours de création) qui avance
  await js('document.querySelector(".ingest-timeline").scrollIntoView({block: "start"}); true');
  await realHover('.itl-block.itl-receiving', 0.5);
  await waitFor('(v => v && v.readyState >= 2 && v.videoWidth > 0)(document.querySelector(".itl-preview.is-live video"))', 'aperçu en direct au survol du bloc en cours', 20000);
  const lt0 = await js('document.querySelector(".itl-preview.is-live video").currentTime');
  await waitFor(`document.querySelector(".itl-preview.is-live video")?.currentTime > ${lt0} + 1`, 'aperçu en direct qui avance', 10000);
  await shot('14c1b-ingest-apercu-direct');
  await realHover('.itl-legend', 0.95);
  await waitFor('!document.querySelector(".itl-preview")', 'aperçu en direct fermé (lecteur arrêté)');
  // Zoom : boutons − / + (texte de la plage) et Ctrl + molette sur la grille
  const z0 = await js('document.querySelector(".itl-zoom-label").textContent');
  await js('document.querySelector("[data-key=tl-zoom-in]").click(); true');
  await waitFor(`document.querySelector(".itl-zoom-label").textContent !== ${JSON.stringify(z0)}`, 'zoom avant (bouton +)');
  const z1 = await js('document.querySelector(".itl-zoom-label").textContent');
  await js(`(() => { const t = document.querySelector('.itl-row[data-tl-source] .itl-track'), r = t.getBoundingClientRect();
    for (let i = 0; i < 4; i += 1) t.dispatchEvent(new WheelEvent('wheel', { deltaY: 100, ctrlKey: true, bubbles: true, cancelable: true, clientX: r.left + r.width / 2, clientY: r.top + 10 })); return true; })()`);
  await waitFor(`document.querySelector(".itl-zoom-label").textContent !== ${JSON.stringify(z1)}`, 'dézoom à la molette (Ctrl)');
  await js('document.querySelector("[data-key=tl-zoom-240]").click(); true');
  await waitFor('document.querySelector(".itl-zoom-label").textContent === "4 h"', 'retour au zoom 4 h');
  await js('[...document.querySelectorAll("button")].find(b => b.textContent === "Regarder en direct").click(); true');
  await waitFor('document.querySelector(".ingest-viewer video")', 'lecteur du direct');
  assert(await js('!!document.querySelector(".ingest-viewer .player[data-source=live] .player-bar")'), 'proxy en direct : barre du lecteur commun (timecode, raccourcis)');
  await waitFor('(v => v && v.videoWidth > 0 && v.readyState >= 2 && !v.error)(document.querySelector(".ingest-viewer video"))', 'images du direct décodées', 20000);
  const t0 = await js('document.querySelector(".ingest-viewer video").currentTime');
  await waitFor(`document.querySelector(".ingest-viewer video").currentTime > ${t0} + 1`, 'lecture qui avance', 15000);
  const st0 = await js('(e => e ? e.dataset.state + " : " + e.innerText : "absent")(document.querySelector(".ingest-viewer .live-status"))');
  await waitFor('document.querySelector(".ingest-viewer .live-status")?.dataset.state === "live"', `état « en direct » (actuel : ${st0})`, 10000);
  const liveState = await js('[document.querySelector(".ingest-viewer .live-status").innerText, Boolean(document.querySelector("[data-live-row]"))].join("|")');
  assert(/^En direct/.test(liveState) && liveState.endsWith('|true'), `lecture pendant la réception : ${liveState}`);
  await shot('14c2-ingest-proxy-en-direct');
  await new Promise((r) => sender.on('exit', r));
  // Émetteur parti : REC reste armé (prochaine connexion enregistrée) ; STOP avec confirmation le désarme
  await waitFor('document.querySelector(".itl-row[data-tl-source]").innerText.includes("REC armé · en attente du flux")', 'REC toujours armé après la fin du flux', 20000);
  await js('document.querySelector(".itl-btn-stop").click(); true');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("L’enregistrement ne démarrera pas")', 'confirmation de STOP');
  await click('Arrêter (STOP)', 'dialog button');
  await waitFor('document.querySelector(".itl-btn-rec:not(:disabled)") && document.querySelector(".itl-btn-stop:disabled") && document.querySelector("main").innerText.includes("STOP sur « Plateau test »")', 'STOP : REC désarmé');
  await waitFor('[...document.querySelectorAll("tr[data-recording] .badge")].some(b => b.textContent === "Terminé") && [...document.querySelectorAll("tr[data-recording] a")].some(a => a.textContent === "Ouvrir le média")', 'enregistrement terminé', 40000);
  assert((await text()).includes('Fin du flux (émetteur déconnecté)'), 'raison de fin absente');
  await waitFor('["ended", "replaced"].includes(document.querySelector(".ingest-viewer .live-status")?.dataset.state)', 'fin du direct signalée', 30000);
  await js('[...document.querySelectorAll(".ingest-viewer button")].find(b => b.textContent === "Fermer le lecteur")?.click(); true');
  await waitFor('document.querySelector(".itl-block.itl-completed[aria-pressed=true]") && [...document.querySelectorAll("[data-tl-detail] a")].some(a => a.textContent === "Ouvrir le média")', 'bloc terminé sur la timeline, média accessible depuis le détail', 20000);
  await shot('14d-ingest-termine');
  // Média créé : « Lire » ouvre le lecteur de la fiche (proxy définitif dès qu'il est prêt), sans quitter la page Ingest
  await waitFor('[...document.querySelectorAll("tr[data-recording] button")].some(b => b.textContent === "Lire")', 'action « Lire » de l’enregistrement terminé');
  await js('[...document.querySelectorAll("tr[data-recording] button")].find(b => b.textContent === "Lire").click(); true');
  await waitFor('document.querySelector(".ingest-viewer h2")?.textContent.startsWith("Plateau test")', 'lecteur du média ouvert');
  await waitFor('(v => v && v.videoWidth > 0 && v.readyState >= 2 && !v.error)(document.querySelector(".ingest-viewer .player[data-source=proxy] video"))', 'proxy définitif lu avec le lecteur de Theia', 60000);
  assert(await js('!!document.querySelector(".ingest-viewer .player .player-bar")'), 'barre du lecteur de Theia (timecode, raccourcis)');
  const recAsset = await js('fetch("/ingest/recordings", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(d => d.items.find(x => x.asset_id).asset_id)');
  const proxyMode = await js(`fetch('/assets/${recAsset}', {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.json()).then(a => a.derivatives.find(d => d.kind === 'proxy')?.encoder?.mode)`);
  assert(proxyMode === 'live', `proxy définitif réutilisé depuis le proxy en direct (sans réencodage) : ${proxyMode}`);
  await shot('14d2-ingest-lecture-media');
  // Vignette dans le bloc terminé ; survol : aperçu vidéo (proxy) en boucle
  await js('document.querySelector(".ingest-timeline").scrollIntoView({block: "start"}); true');
  // (bloc de 29 s : trop étroit pour une vignette à l'échelle 2 h ; vérifiée sur un bloc élargi par le zoom du navigateur)
  await js('document.querySelector(".itl-grid").style.minWidth = "40000px"; document.querySelector("[data-key=tl-zoom-120]").click(); true');
  await waitFor('(i => i && i.complete && i.naturalWidth > 0)(document.querySelector(".itl-block.itl-completed .itl-thumb"))', 'vignette dans le bloc de la timeline', 30000);
  await js('document.querySelector(".itl-grid").style.minWidth = ""; document.querySelector(".itl-scroll").scrollLeft = 0; document.querySelector("[data-key=tl-zoom-120]").click(); document.querySelector(".itl-block.itl-completed").scrollIntoView({block: "center"}); true');
  await realHover('.itl-block.itl-completed', 0.5);
  await waitFor('(v => v && v.readyState >= 2 && v.videoWidth > 0)(document.querySelector(".itl-preview video"))', 'aperçu vidéo du proxy au survol', 15000);
  await shot('14d3-ingest-apercu-bloc');
  // Pendant l'aperçu, la timeline ne se redessine pas (bloc et vidéo stables), puis rattrape le défilement à la fermeture
  await js('document.querySelector(".itl-block.itl-completed").dataset.probe = "1"; window.__pv = document.querySelector(".itl-preview video"); true');
  const pv0 = await js('window.__pv.currentTime');
  await new Promise((r) => setTimeout(r, 6500));
  assert(await js(`document.querySelector(".itl-block.itl-completed")?.dataset.probe === "1" && document.querySelector(".itl-preview video") === window.__pv && window.__pv.currentTime > ${pv0} + 2`), 'aperçu stable pendant le défilement (bloc non remplacé, vidéo non relancée)');
  await realHover('.itl-legend', 0.95);
  await waitFor('!document.querySelector(".itl-preview")', 'aperçu fermé en quittant le bloc');
  await waitFor('!document.querySelector(".itl-block.itl-completed")?.dataset.probe', 'timeline redessinée après la fermeture de l’aperçu');
  // Clic sur le bloc (focus) puis nouveau survol après redessin : un seul aperçu, placé contre le bloc (jamais en haut à gauche)
  await realClick('.itl-block.itl-completed');
  await realHover('.itl-legend', 0.95);
  await new Promise((r) => setTimeout(r, 5500));            // au moins un redessin de la grille
  for (let i = 0; i < 2; i += 1) {
    await realHover('.itl-block.itl-completed', 0.5);
    await waitFor('document.querySelector(".itl-preview")', 'aperçu rouvert');
    const place = JSON.parse(await js(`(() => { const p = document.querySelectorAll(".itl-preview"), b = document.querySelector(".itl-block.itl-completed").getBoundingClientRect(), r = p[0].getBoundingClientRect();
      return JSON.stringify({ n: p.length, dy: Math.min(Math.abs(r.bottom - b.top), Math.abs(r.top - b.bottom)), dx: Math.abs((r.left + r.right) / 2 - (b.left + b.right) / 2), top: r.top }); })()`));
    assert(place.n === 1 && place.dy < 20 && (place.dx < 20 || place.top > 50), `aperçu mal placé : ${JSON.stringify(place)}`);
    await realHover('.itl-legend', 0.95);
    await waitFor('!document.querySelector(".itl-preview")', 'aperçu fermé');
  }
  await js('[...document.querySelectorAll(".ingest-viewer button")].find(b => b.textContent === "Fermer le lecteur").click(); true');
  await waitFor('!document.querySelector(".ingest-viewer video") && document.activeElement?.dataset.key?.startsWith("play-")', 'lecteur fermé, focus rendu');
  // Arrêter puis démarrer l'écoute (sans réception : pas de confirmation), redémarrer
  await sourceAction('Arrêter l’écoute');
  await waitFor('document.querySelector(".itl-row[data-tl-source] .itl-dot.is-stopped")', 'écoute arrêtée', 20000);
  await sourceAction('Démarrer l’écoute');
  await waitFor('document.querySelector(".itl-row[data-tl-source] .itl-dot.is-listening")', 'écoute redémarrée', 20000);
  await sourceAction('Redémarrer l’écoute');
  await waitFor('document.querySelector("main").innerText.includes("Écoute de « Plateau test » redémarrée")', 'redémarrage demandé');
  await waitFor('document.querySelector(".itl-row[data-tl-source] .itl-dot.is-listening")', 'de nouveau en écoute', 20000);
  // Planification : glisser sur la ligne de la source (après « maintenant ») → formulaire prérempli → créneau planifié ;
  // clic sur le créneau → modification / suppression avec confirmation.
  const drag = JSON.parse(await js(`(() => { const t = document.querySelector('.itl-row[data-tl-source] .itl-track'); t.scrollIntoView({block: 'center'});
    const r = t.getBoundingClientRect(); return JSON.stringify({ y: Math.round(r.top + r.height / 2), x0: Math.round(r.left + r.width * 0.78), x1: Math.round(r.left + r.width * 0.9) }); })()`));
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' }, actions: [
    { type: 'pointerMove', x: drag.x0, y: drag.y }, { type: 'pointerDown', button: 0 },
    { type: 'pointerMove', x: Math.round((drag.x0 + drag.x1) / 2), y: drag.y, duration: 150 }, { type: 'pointerMove', x: drag.x1, y: drag.y, duration: 150 },
    { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Planifier un enregistrement") && document.activeElement?.id === "sch-title"', 'formulaire de planification ouvert par glisser');
  assert(await js('(d => d.querySelector("#sch-source_id").value && /^\\d\\d:\\d[05]$/.test(d.querySelector("#sch-start").value) && d.querySelector("#sch-start").value !== d.querySelector("#sch-end").value)(document.querySelector("dialog[open]"))'), 'source et heures préremplies (arrondies à 5 min)');
  assert(await js('(d => d.scrollHeight <= d.clientHeight + 1 && d.scrollWidth <= d.clientWidth + 1)(document.querySelector("dialog[open]"))'), 'formulaire de planification entier, sans barre de défilement');
  await shot('14c3a-ingest-formulaire-planification');
  await click('Planifier', 'dialog button');
  await waitFor('document.querySelector("#sch-title")?.getAttribute("aria-invalid") === "true"', 'titre obligatoire signalé');
  await js('(i => { i.value = "Journal du soir"; i.dispatchEvent(new Event("input")); })(document.querySelector("#sch-title")); document.querySelector("#sch-pre_roll").value = "1"; true');
  await click('Planifier', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]") && [...document.querySelectorAll(".itl-slot.itl-slot-planned")].some(b => b.innerText.includes("Journal du soir"))', 'créneau planifié affiché sur la timeline', 15000);
  assert((await text()).includes('Enregistrement planifié : « Journal du soir »'), 'message de planification');
  await js('document.querySelector(".ingest-timeline").scrollIntoView({block: "start"}); true');
  await shot('14c3-ingest-planifie');
  // Ligne « maintenant » unique, sur toute la hauteur des sources
  assert(await js('(n => { const g = document.querySelector(".itl-grid").getBoundingClientRect(), r = n.getBoundingClientRect(); return document.querySelectorAll(".itl-now").length === 1 && r.top <= g.top + 1 && r.bottom >= g.bottom - 1; })(document.querySelector(".itl-now"))'), 'ligne « maintenant » sur toute la hauteur');
  // Bord droit du créneau : glisser vers la droite rallonge (enregistré par l'API)
  const edge = JSON.parse(await js(`(() => { const hd = [...document.querySelectorAll('.itl-slot')].find(b => b.innerText.includes('Journal du soir')).querySelector('.itl-handle.is-end'); hd.closest('.itl-row').scrollIntoView({block: 'center'});
    const r = hd.getBoundingClientRect(), t = hd.closest('.itl-track').getBoundingClientRect(); return JSON.stringify({ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), w: t.width }); })()`));
  const before = await js(`fetch('/ingest/schedules?since=' + new Date(Date.now() - 864e5).toISOString() + '&until=' + new Date(Date.now() + 864e5).toISOString(), {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.json()).then(d => d.items[0].ends_at)`);
  const px = Math.round(edge.w * 20 / 240);                // ~20 min à l'échelle 4 h
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' }, actions: [
    { type: 'pointerMove', x: edge.x, y: edge.y }, { type: 'pointerDown', button: 0 },
    { type: 'pointerMove', x: edge.x + Math.round(px / 2), y: edge.y, duration: 120 }, { type: 'pointerMove', x: edge.x + px, y: edge.y, duration: 120 },
    { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
  await waitFor('document.querySelector("main").innerText.includes("« Journal du soir » :") && !document.querySelector("dialog[open]")', 'créneau rallongé par son bord', 15000);
  const after = await js(`fetch('/ingest/schedules?since=' + new Date(Date.now() - 864e5).toISOString() + '&until=' + new Date(Date.now() + 864e5).toISOString(), {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.json()).then(d => d.items[0].ends_at)`);
  const grown = (Date.parse(after) - Date.parse(before)) / 60000;
  assert(grown >= 10 && grown <= 30 && grown % 5 === 0, `fin rallongée de ${grown} min (attendu ~20, multiple de 5)`);
  // Attraper le créneau (clic gauche maintenu) et le déplacer de ~15 min vers la droite
  const body0 = JSON.parse(await js(`(() => { const sl = [...document.querySelectorAll('.itl-slot')].find(b => b.innerText.includes('Journal du soir')); sl.closest('.itl-row').scrollIntoView({block: 'center'});
    const r = sl.getBoundingClientRect(), t = sl.closest('.itl-track').getBoundingClientRect(); return JSON.stringify({ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), w: t.width }); })()`));
  const startBefore = await js(`fetch('/ingest/schedules?since=' + new Date(Date.now() - 864e5).toISOString() + '&until=' + new Date(Date.now() + 864e5).toISOString(), {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.json()).then(d => d.items[0].starts_at)`);
  const mv = Math.round(body0.w * 15 / 240);
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' }, actions: [
    { type: 'pointerMove', x: body0.x, y: body0.y }, { type: 'pointerDown', button: 0 },
    { type: 'pointerMove', x: body0.x + Math.round(mv / 2), y: body0.y, duration: 120 }, { type: 'pointerMove', x: body0.x + mv, y: body0.y, duration: 120 },
    { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
  try {
    await waitFor('document.querySelector("main").innerText.includes("« Journal du soir » déplacé :") && !document.querySelector("dialog[open]")', 'créneau déplacé dans le temps', 15000);
  } catch (err) {
    const why = await js('[document.querySelector("main [aria-live] .form-msg")?.textContent, document.querySelector(".itl-slot")?.className, JSON.stringify(document.querySelector(".itl-slot")?.getBoundingClientRect()), document.querySelector("dialog[open]")?.innerText?.slice(0, 80)].join(" | ")');
    throw new Error(`${err.message} — ${why} — pointeur ${JSON.stringify(body0)} + ${mv}`);
  }
  const startAfter = await js(`fetch('/ingest/schedules?since=' + new Date(Date.now() - 864e5).toISOString() + '&until=' + new Date(Date.now() + 864e5).toISOString(), {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.json()).then(d => d.items[0].starts_at)`);
  const moved = (Date.parse(startAfter) - Date.parse(startBefore)) / 60000;
  assert(moved >= 10 && moved <= 20 && moved % 5 === 0, `créneau décalé de ${moved} min (attendu ~15)`);
  // Clic droit sur le créneau : menu Modifier / Supprimer
  await js(`(() => { const sl = [...document.querySelectorAll('.itl-slot')].find(b => b.innerText.includes('Journal du soir')); const b = sl.getBoundingClientRect();
    sl.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 20, clientY: b.top + 10 })); return true; })()`);
  await waitFor('(m => m && m.innerText.includes("Modifier la planification") && m.innerText.includes("Supprimer la planification") && document.activeElement?.closest(".context-menu"))(document.querySelector(".context-menu"))', 'menu contextuel du créneau');
  await shot('14c3b-ingest-menu-creneau');
  await realKey('\uE00C');                 // Échap
  await waitFor('!document.querySelector(".context-menu")', 'menu fermé');
  // Barre de défilement : glisser le curseur vers la gauche recule dans le temps (suivi du direct désactivé)
  const th = JSON.parse(await js(`(() => { document.querySelector('.itl-hthumb').scrollIntoView({block: 'center'}); const r = document.querySelector('.itl-hthumb').getBoundingClientRect(); return JSON.stringify({ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }); })()`));
  const day0 = await js('document.querySelector(".itl-day").textContent');
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' }, actions: [
    { type: 'pointerMove', x: th.x, y: th.y }, { type: 'pointerDown', button: 0 }, { type: 'pointerMove', x: th.x - 150, y: th.y, duration: 200 }, { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
  await waitFor(`document.querySelector("[data-key=itl-follow]").getAttribute("aria-pressed") === "false" && document.querySelector(".itl-day").textContent !== ${JSON.stringify(day0)}`, 'défilement dans le temps par la barre');
  await shot('14c4-ingest-defilement');
  await js('document.querySelector(".itl-hthumb").focus(); true');
  await realKey('\uE011');               // Début (Home)
  await waitFor('document.querySelector("[data-key=itl-follow]").getAttribute("aria-pressed") === "true"', 'retour au direct au clavier (Début)');
  await waitFor('[...document.querySelectorAll(".itl-slot")].some(b => b.innerText.includes("Journal du soir"))', 'créneau de nouveau affiché après le retour au direct (données relues)');
  await js('[...document.querySelectorAll(".itl-slot")].find(b => b.innerText.includes("Journal du soir")).click(); true');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Modifier la planification") && document.querySelector("#sch-pre_roll").value === "1"', 'planification rouverte');
  await click('Supprimer…', 'dialog button');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Supprimer la planification « Journal du soir »")', 'confirmation de suppression');
  await click('Supprimer la planification', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]") && !document.querySelector(".itl-slot") && document.querySelector("main").innerText.includes("Planification supprimée")', 'planification supprimée', 15000);
  await js('[...document.querySelectorAll("tr[data-recording] a")].find(a => a.textContent === "Ouvrir le média").click(); true');
  await waitFor('document.querySelector("h1")?.textContent.startsWith("Plateau test — ")', 'fiche du média reçu');
  await waitFor('document.querySelector(".page-header .badge")?.textContent === "Indexé"', 'média indexé', 40000);
  await waitFor('(v => v && v.videoWidth > 0 && v.readyState >= 2 && !v.error)(document.querySelector(".player[data-source=proxy] video"))', 'lecture sur la fiche du média SRT', 30000);
  assert(await js('!!document.querySelector(".player[data-source=proxy] .player-bar") && !document.querySelector(".live-panel")'), 'fiche du média SRT : lecteur commun, pas de lecteur spécifique');
  assert(await js(`(v => { const b = v.closest(".preview").getBoundingClientRect(), r = v.getBoundingClientRect(); return r.bottom <= b.bottom + 1 && r.top >= b.top - 1 && r.height > 50; })(document.querySelector('.player[data-source=proxy] video'))`), 'fiche : vidéo SRT 4:3 coupée par son cadre (contrôles masqués)');
  // Menu Média : le même lecteur commun dans le panneau d'aperçu du média SRT
  const srtId = await js('location.hash.split("/assets/")[1].split("?")[0]');
  await go('#/library?view=list');
  await waitFor(`document.querySelector('tr[data-asset="${srtId}"]')`, 'média SRT dans la liste');
  await js(`document.querySelector('tr[data-asset="${srtId}"] td:nth-child(2)').click(); true`);
  await waitFor('(v => v && v.readyState >= 1 && !v.error)(document.querySelector(".preview-pane .player[data-source=proxy] video")) && document.querySelector(".preview-pane .player-bar")', 'panneau Média : lecteur commun du média SRT', 20000);
  // Vidéo 4:3 (320×240) : entièrement dans son cadre, donc contrôles du navigateur (pause, barre de temps) visibles
  assert(await js(`(v => { const b = v.closest(".preview").getBoundingClientRect(), r = v.getBoundingClientRect(); return r.bottom <= b.bottom + 1 && r.top >= b.top - 1 && r.height > 50; })(document.querySelector('.preview-pane .player video'))`), 'panneau Média : vidéo SRT coupée par son cadre (contrôles masqués)');
  await shot('14f-media-srt-lecteur-commun');
  await shot('14e-ingest-media');
  // API : la source est listée, sa phrase secrète n'est jamais renvoyée (seulement « définie »)
  const auth = 'sessionStorage.getItem("mam.session")';
  const sources = JSON.parse(await js(`fetch('/ingest/sources', {headers: {Authorization: 'Bearer ' + ${auth}}}).then(r => r.text())`));
  assert(sources.items.length === 1 && sources.items[0].secret_set === true, 'liste des sources');
});
await step('Stockage SMB : connexion (erreurs signalées), parcours, indexation en place, média lu depuis le stockage', async () => {
  await go('#/storages');
  await waitFor('document.querySelector("#new-storage")', 'page Stockage');
  await waitFor('document.querySelector("main").innerText.includes("Aucun stockage connecté")', 'état vide des stockages');
  assert(await countLabel('Ajouter un stockage') === 1, '« Ajouter un stockage » en double (en-tête et état vide)');
  await js('document.querySelector("#new-storage").click(); true');
  await waitFor('document.activeElement?.name === "sto-protocol" && document.activeElement.value === "smb"', 'parcours guidé : type de stockage');
  const PASS = 'mot-de-passe-nas-e2e';
  assert(await js('document.querySelector("#sto-username").offsetParent === null'), 'champs du compte affichés en accès invité');
  await js('document.querySelector("#sto-access-account").click(); true');
  await fill('#sto-name', 'NAS rédaction');
  await fill('#sto-host', 'nas,uid=0');
  await fill('#sto-share', 'videos');
  await fill('#sto-username', 'mam');
  await fill('#sto-password', PASS);
  // Tester la connexion avant d'enregistrer : saisie refusée près du champ, serveur injoignable, puis réussite
  await js('document.querySelector("#sto-test").click(); true');
  await waitFor('document.querySelector("#sto-host")?.getAttribute("aria-invalid") === "true"', 'test : adresse invalide signalée');
  await fill('#sto-host', 'autre.local');
  await js('document.querySelector("#sto-test").click(); true');
  await waitFor('document.querySelector(".test-result")?.innerText.includes("Connexion impossible : serveur injoignable") && document.querySelector("#sto-host").getAttribute("aria-invalid") === "true"', 'test : serveur injoignable');
  await fill('#sto-host', 'nas.local');
  await js('document.querySelector("#sto-test").click(); true');
  await waitFor('document.querySelector(".test-result")?.innerText.startsWith("Connexion réussie")', 'test : connexion réussie');
  assert((await text()).includes('//nas.local/videos'), 'aperçu de l’adresse');
  await shot('15a0-stockage-test');
  await fill('#sto-host', 'nas,uid=0');
  await fill('#sto-scan_interval_minutes', '0');   // indexation manuelle : le fichier reste « pas encore indexé »
  await js(`(() => { const s = document.querySelector('#sto-folder_id'); s.value = [...s.options].find(o => o.textContent.endsWith('Actualités')).value; return true; })()`);
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("#sto-host")?.getAttribute("aria-invalid") === "true" && document.activeElement?.id === "sto-host"', 'erreur adresse');
  await shot('15a-stockage-erreur');
  await fill('#sto-host', 'nas.local');
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Stockage « NAS rédaction » créé")', 'stockage créé');
  await waitFor('[...document.querySelectorAll(".storage-card .badge")].some(b => b.textContent === "Connecté")', 'connecté', 20000);
  assert(!(await js(`document.documentElement.outerHTML.includes(${JSON.stringify(PASS)})`)), 'mot de passe présent dans la page');
  assert((await text()).includes('mot de passe enregistré (masqué)') && (await text()).includes('//nas.local/videos'), 'état des identifiants et emplacement');
  await click('Tester la connexion');
  await waitFor('document.querySelector("main").innerText.includes("« NAS rédaction » : Connexion réussie")', 'test d’un stockage existant');
  await click('Parcourir');
  await waitFor('document.querySelector(".dir-link")?.textContent.includes("Reportages")', 'dossier racine');
  await js('document.querySelector(".dir-link").click(); true');
  await waitFor('document.querySelector("main").innerText.includes("demo_plateau.mp4") && document.querySelector("main").innerText.includes("Pas encore indexé")', 'fichier non indexé');
  await shot('15b-stockage-parcours');
  await click('Fermer');
  await click('Indexer maintenant');
  // 1re observation, puis indexation une fois la taille et la date stables (STORAGE_STABLE_SECONDS=5 en démonstration)
  await waitFor('document.querySelector("main").innerText.includes("1 média indexé") && document.querySelector("main").innerText.includes("manuelle")', 'indexation terminée', 30000);
  await shot('15c-stockage-indexe');
  // Modifier : mot de passe jamais réaffiché ; indexation automatique, puis pause et reprise sans ambiguïté
  await click('Modifier');
  await waitFor('document.querySelector("#sto-replace-password") && !document.querySelector("#sto-password")?.isConnected', 'mot de passe masqué en modification');
  await js(`(() => { const s = document.querySelector('#sto-scan_interval_minutes'); s.value = '60'; return true; })()`);
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Stockage « NAS rédaction » enregistré")', 'stockage modifié');
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Mettre en pause l’indexation automatique")', 'pause proposée (indexation automatique)', 15000);
  await click('Mettre en pause l’indexation automatique');
  await waitFor('[...document.querySelectorAll(".index-part .badge")].some(b => b.textContent === "En pause") && [...document.querySelectorAll("button")].some(b => b.textContent === "Reprendre l’indexation")', 'indexation en pause', 15000);
  await shot('15c2-stockage-pause');
  await click('Reprendre l’indexation');
  await waitFor('[...document.querySelectorAll(".index-part .badge")].some(b => b.textContent === "Terminée") && document.querySelector("main").innerText.includes("automatique toutes les 60 min")', 'indexation reprise', 30000);
  // Surveillance (watch folder) : activation (scan initial), état affiché, puis désactivation
  assert(await js('[...document.querySelectorAll(".watch-block .badge")].some(b => b.textContent === "Désactivée")'), 'surveillance désactivée par défaut');
  await click('Activer la surveillance');
  await waitFor('document.querySelector("main").innerText.includes("Surveillance de « NAS rédaction » activée")', 'surveillance activée');
  await waitFor('document.querySelector(".watch-block [role=switch]")?.getAttribute("aria-checked") === "true" && document.querySelector(".watch-block").innerText.includes("Scan toutes les 2 min") && [...document.querySelectorAll(".watch-block .badge")].some(b => ["Active", "Scan en cours"].includes(b.textContent))', 'état de la surveillance', 20000);
  await waitFor('[...document.querySelectorAll(".watch-block .badge")].some(b => b.textContent === "Active") && document.querySelector(".watch-block").innerText.includes("prochain scan vers")', 'surveillance active', 30000);
  await shot('15c3-stockage-surveillance');
  await click('Désactiver la surveillance');
  await waitFor('[...document.querySelectorAll(".watch-block .badge")].some(b => b.textContent === "Désactivée")', 'surveillance désactivée', 15000);
  await click('Parcourir');
  await waitFor('document.querySelector(".dir-link")', 'racine');
  await js('document.querySelector(".dir-link").click(); true');
  await waitFor('[...document.querySelectorAll("a")].some(a => a.textContent === "Ouvrir le média")', 'lien vers le média');
  await js('[...document.querySelectorAll("a")].find(a => a.textContent === "Ouvrir le média").click(); true');
  await waitFor('document.querySelector("h1")?.textContent === "demo plateau"', 'fiche du média indexé en place');
  await waitFor('document.querySelector("#panel-files")?.textContent.includes("Reportages/demo_plateau.mp4") && [...document.querySelectorAll(".steps li")].filter(li => /^(Vignette|Proxy vidéo)/.test(li.innerText) && li.querySelector(".badge-ready")).length === 2', 'emplacement et dérivés', 60000);
  // mode d'encodage du proxy visible : NVENC (NVIDIA) si le GPU est réellement utilisable, sinon mode actuel
  await waitFor('[...document.querySelectorAll(".steps li")].some(li => li.innerText.startsWith("Proxy vidéo") && /Encodage : (NVENC \\(NVIDIA\\)|mode actuel \\(sans NVIDIA\\))/.test(li.innerText))', 'mode d\'encodage du proxy');
  await shot('15d-stockage-media');
  // suppression du stockage refusée tant qu'un média y est indexé (contrôle serveur)
  const sid = await js('fetch("/storages", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(d => d.items[0].id)');
  // suppression : mot de confirmation exigé, puis refusée tant que le stockage est connecté (contrôles serveur)
  const del = (q) => js(`fetch('/storages/${sid}${q}', {method: 'DELETE', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  assert(await del('') === 422, 'suppression sans le mot de confirmation');
  assert(await del('?confirm=Supprimer') === 409, 'suppression d’un stockage connecté');
});
await step('Format pivot : MXF par défaut, pivot produit et téléchargeable, changement de format puis régénération', async () => {
  await go('#/admin/settings');
  await waitFor('document.querySelector("#pv-mxf_xdcam_hd422")?.checked === true', 'MXF coché par défaut');
  assert((await text()).includes('Par défaut') && (await text()).includes('375 Mo par minute'), 'profil par défaut et estimation');
  await shot('16a-parametres-pivot');
  // média indexé en place à l'étape « Stockage » : pivot MXF généré automatiquement
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}';
  const aid = await js(`fetch('/assets?q=demo%20plateau', ${auth}).then(r => r.json()).then(d => d.items[0].id)`);
  await go(`#/assets/${aid}`);
  await waitFor('[...document.querySelectorAll(".steps li")].some(li => li.innerText.includes("Format pivot") && li.innerText.includes("Prêt") && li.innerText.includes("MXF OP1a"))', 'pivot MXF prêt', 90000);
  const head = await js(`(async () => { const a = [...document.querySelectorAll(".steps a")].find(x => x.textContent === "Télécharger");
    const r = await fetch(a.href); const b = new Uint8Array(await r.arrayBuffer()); return r.status + ":" + [...b.slice(0, 4)].map(x => x.toString(16).padStart(2, "0")).join(""); })()`);
  assert(head === '200:060e2b34', `fichier pivot : ${head}`);            // clé d'en-tête SMPTE d'un fichier MXF
  // décision visible : source MP4 H.264 → conversion nécessaire, critères en cause dépliables
  await waitFor('[...document.querySelectorAll("details.decision")].some(d => d.querySelector("summary").textContent.includes("Conversion nécessaire") && d.querySelector("summary").textContent.includes("codec vidéo"))', 'décision du pivot affichée');
  await js('document.querySelector("details.decision").open = true; true');
  assert(await js('document.querySelector("details.decision .decision-table").innerText.includes("MXF OP1a")'), 'critères de la décision');
  await go('#/jobs?kind=pivot');
  await waitFor('[...document.querySelectorAll("tr.job-row")].some(r => r.innerText.includes("Conversion nécessaire"))', 'décision dans la page Jobs');
  // pivot MPEG-2 : jamais NVENC (codec non pris en charge), raison dépliable
  assert(await js('[...document.querySelectorAll("tr.job-row")].some(r => r.innerText.includes("Encodage : mode actuel (sans NVIDIA)"))'), 'mode d\'encodage du pivot');
  await go(`#/assets/${aid}`);
  await waitFor('document.querySelector(".steps")', 'fiche');
  await shot('16b-pivot-pret');
  // changement de profil : l'ancien pivot est signalé, régénération à la demande
  await go('#/admin/settings');
  await waitFor('document.querySelector("#pv-mov_prores_422")', 'profils');
  await js('document.querySelector("#pv-mov_prores_422").click(); document.querySelector("#pv-auto").checked = false; document.querySelector("main form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Paramètres enregistrés") && document.querySelector("main").innerText.includes("à la demande")', 'paramètres enregistrés');
  await go(`#/assets/${aid}`);
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Régénérer au format actuel")', 'proposition de régénération');
  await click('Régénérer au format actuel');
  await waitFor('[...document.querySelectorAll(".steps li")].some(li => li.innerText.includes("Format pivot") && li.innerText.includes("Prêt") && li.innerText.includes("ProRes"))', 'pivot ProRes prêt', 90000);
  await shot('16c-pivot-regenere');
  // le proxy reste un MP4 H.264 lisible par le navigateur, quel que soit le format pivot
  await js('document.querySelector("video")?.load(); true');
  await waitFor('(v => v && v.readyState >= 1 && v.videoWidth > 0 && !v.error)(document.querySelector("video"))', 'proxy lu par le navigateur', 30000);
  const proxy = await js(`(async () => { const v = document.querySelector("video"); const r = await fetch(v.currentSrc, {headers: {Range: "bytes=0-63"}});
    const b = new Uint8Array(await r.arrayBuffer()); return r.status + ":" + r.headers.get("content-type") + ":" + String.fromCharCode(...b.slice(4, 8))
      + ":" + document.createElement("video").canPlayType('video/mp4; codecs="avc1.640028"'); })()`);
  assert(/^206:video\/mp4:ftyp:(probably|maybe)$/.test(proxy), `proxy : ${proxy}`);
  await go('#/admin/settings');
  await waitFor('document.querySelector("#pv-mxf_xdcam_hd422")', 'profils 2');
  assert((await text()).includes('toujours en H.264'), 'note : proxys indépendants du format pivot');
  await js('document.querySelector("#pv-mxf_xdcam_hd422").click(); document.querySelector("#pv-auto").checked = true; document.querySelector("main form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("génération automatique")', 'retour au profil par défaut');
});
await step('Send to PAD : stockage ply jamais indexé, non-conformité EBU R 103 refusée, transcodage direct conforme (AS-10), conflit de nom', async () => {
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}';
  // 1. Stockage de playout : mode « Playout (étiquette ply) », indexation et surveillance masquées
  await go('#/storages');
  await waitFor('document.querySelector("#new-storage")', 'page Stockage');
  await js('document.querySelector("#new-storage").click(); true');
  await waitFor('document.querySelector("#sto-mode-ply")', 'mode playout proposé');
  await js('document.querySelector("#sto-proto-nfs, input[name=sto-protocol][value=nfs]").click(); true');
  await fill('#sto-name', 'Playout A');
  await fill('#sto-host', 'playout.local');
  await fill('#sto-share', '/air');
  await js(`(() => { const s = document.querySelector('#sto-folder_id'); s.value = [...s.options].find(o => o.textContent.endsWith('Actualités')).value; return true; })()`);
  await js('document.querySelector("#sto-mode-ply").click(); true');
  await waitFor('document.querySelector("#sto-watch_enabled").offsetParent === null && document.querySelector("#sto-scan_interval_minutes").offsetParent === null && !document.querySelector("#sto-ply-help").hidden', 'indexation et surveillance masquées');
  assert((await text()).includes('Dossier des droits d’envoi'), 'libellé du dossier en mode playout');
  await shot('18a-stockage-playout-formulaire');
  await js('document.querySelector(".ingest-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Stockage « Playout A » créé")', 'stockage de playout créé');
  const card = '[...document.querySelectorAll(".storage-card")].find(c => c.querySelector("h2").textContent === "Playout A")';
  await waitFor(`(c => c && c.innerText.includes("Playout · ply") && c.innerText.includes("Destination « Send to »") && [...c.querySelectorAll(".badge")].some(b => b.textContent === "Connecté"))(${card})`, 'carte du stockage de playout', 20000);
  assert(await js(`(c => !c.querySelector(".watch-block") && ![...c.querySelectorAll("button")].some(b => /Indexer|surveillance/.test(b.textContent)))(${card})`), 'ni indexation ni surveillance proposées');
  await shot('18b-stockage-playout');
  // le montage de démonstration y dépose une vidéo : elle n'est jamais indexée (planificateur et scans ignorés)
  await new Promise((r) => setTimeout(r, 8000));
  const indexed = await js(`fetch('/assets?q=demo%20plateau', ${auth}).then(r => r.json()).then(d => d.total)`);
  assert(indexed === 1, `vidéo du stockage de playout indexée : ${indexed} média(s) « demo plateau »`);
  const plyId = await js(`fetch('/storages', ${auth}).then(r => r.json()).then(d => d.items.find(s => s.name === 'Playout A').id)`);
  const scanStatus = await js(`fetch('/storages/${plyId}/scan', {method: 'POST', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  assert(scanStatus === 409, `scan d'un stockage de playout : ${scanStatus}`);
  // 1 bis. Ingest SRT : ni le stockage ply ni le NAS en lecture seule ne sont proposés ; plus de « (recommandé) »
  await go('#/ingest');
  await waitFor('document.querySelector("#new-source")', 'page Ingest');
  await js('document.querySelector("#new-source").click(); true');
  await waitFor('document.querySelector("#src-storage_id")', 'choix du stockage de l’ingest');
  const ingestOpts = await js('[...document.querySelector("#src-storage_id").options].map(o => o.textContent).join("|")');
  assert(ingestOpts === 'Stockage objet de Theia', `stockages proposés à l'ingest : ${ingestOpts}`);
  const direct = await js(`(async () => { const H = {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'};
    const ply = (await (await fetch('/storages', {headers: H})).json()).items.find(x => x.name === 'Playout A');
    const r = await fetch('/ingest/sources', {method: 'POST', headers: H, body: JSON.stringify({name: 'Direct ply', protocol: 'srt',
      folder_id: ply.folder_id, storage_id: ply.id, config: {port: 19603, passphrase: 'phrase-secrete-42'}})});
    const d = await r.json(); return r.status + ':' + d.detail[0].loc.at(-1) + ':' + d.detail[0].msg; })()`);
  assert(/^422:storage_id:.*playout/.test(direct), `requête directe vers un stockage ply : ${direct}`);
  // 2. Send to d'un média NON conforme (mire testsrc : couleurs hors gamut EBU R 103) : refus, rapport, rien de publié
  const aid = await js(`fetch('/assets?q=demo%20plateau', ${auth}).then(r => r.json()).then(d => d.items[0].id)`);
  await go(`#/assets/${aid}`);
  await waitFor('document.querySelector("#send-to-open")', 'bouton Send to');
  await js('document.querySelector("#send-to-open").click(); true');
  await waitFor('document.querySelector("dialog #send-target") && document.activeElement?.id === "send-target"', 'dialogue Send to');
  const targets = await js('[...document.querySelector("#send-target").options].map(o => o.textContent).join("|")');
  assert(targets.startsWith('Playout A — NFS') && !targets.includes('NAS rédaction'), `destinations proposées : ${targets}`);
  assert(await js('document.querySelector("dialog .notice").innerText.startsWith("Livraison au profil PAD HD CST-RT-040")'), 'profil PAD annoncé');
  const name = await js('document.querySelector("#send-filename").value');
  assert(name === 'demo plateau.mxf', `nom proposé : ${name}`);
  await fill('#send-subdir', 'Antenne');
  await shot('18c-send-to-dialogue');
  await js('[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Envoyer").click(); true');
  await waitFor('!document.querySelector("dialog") && document.querySelector("main").innerText.includes("demo plateau.mxf")', 'envoi demandé');
  await waitFor('[...document.querySelectorAll(".send-item")].some(i => i.innerText.includes("Antenne/demo plateau.mxf") && i.querySelector(".badge-failed") && i.querySelector("details.send-qc[open]"))', 'non-conformité détectée', 120000);
  assert(await js('[...document.querySelectorAll(".send-qc tr.is-ko th")].some(t => t.textContent.startsWith("Niveaux vidéo (EBU R 103)"))'), 'niveaux vidéo signalés');
  await js('document.querySelector(".send-qc").scrollIntoView(); true');
  await shot('18d-send-to-non-conforme');
  const none = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.status === 404 ? '' : r.json().then(d => d.entries.map(e => e.name).join('|')))`);
  assert(none === '', `fichier non conforme publié : ${none}`);
  // 3. Média conforme après transcodage direct vers le stockage ply (mire légale 720p50, sonie corrigée par gain)
  await go('#/upload');
  await waitFor('document.querySelector("input[type=file]")', 'formulaire dépôt');
  await js(`(async () => { const b = await (await fetch('/e2e/bars.mp4')).blob(); const dt = new DataTransfer();
    dt.items.add(new File([b], 'mire_pad.mp4', {type: 'video/mp4'})); document.querySelector('input[type=file]').files = dt.files; return true; })()`);
  await fill('input[name=title]', 'Mire PAD');
  // rangée dans « Actualités » comme les autres médias de démonstration (droits du lecteur testés ensuite)
  await js(`(() => { const s = document.querySelector('select[name=folder]'); s.value = [...s.options].find(o => o.textContent.trim().endsWith('Actualités')).value; return true; })()`);
  await js('document.querySelector("main form").requestSubmit(); true');
  await waitFor('document.querySelector(".upload-list")?.innerText.includes("Traitement terminé")', 'mire indexée', 60000);
  const pid = await js('[...document.querySelectorAll(".upload-list a")].find(a => a.textContent === "Ouvrir la fiche").hash.split("/").pop()');
  await go(`#/assets/${pid}`);
  await waitFor('document.querySelector("#send-to-open")', 'bouton Send to (mire)');
  await js('document.querySelector("#send-to-open").click(); true');
  await waitFor('document.activeElement?.id === "send-target"', 'dialogue Send to (mire)');
  await fill('#send-subdir', 'Antenne');
  await js('[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Envoyer").click(); true');
  await waitFor('[...document.querySelectorAll(".send-item")].some(i => i.innerText.includes("Antenne/Mire PAD.mxf") && i.querySelector(".badge-ready") && i.innerText.includes("transcodage direct"))', 'envoi conforme terminé', 180000);
  assert(await js('document.querySelector(".send-qc summary").innerText.includes("Conforme") && [...document.querySelectorAll(".send-qc li")].some(l => l.textContent.includes("gain linéaire"))'), 'rapport conforme et correction de sonie');
  await js('document.querySelector(".send-qc").open = true; document.querySelector(".send-qc").scrollIntoView(); true');
  await shot('18d2-send-to-conforme');
  const files = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.json()).then(d => d.entries.map(e => e.name + ':' + (e.size > 0)).join('|'))`);
  assert(files === 'Mire PAD.mxf:true', `fichiers sur le stockage de playout (aucun temporaire) : ${files}`);
  // Même nom : conflit signalé, fichier existant intact, nom libre proposé
  await js('document.querySelector("#send-to-open").click(); true');
  await waitFor('document.activeElement?.id === "send-target"', 'dialogue Send to (2)');
  await fill('#send-subdir', 'Antenne');
  await js('[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Envoyer").click(); true');
  await waitFor('document.querySelector("dialog .send-conflict")?.innerText.includes("existe déjà")', 'conflit de nom signalé');
  assert(await js('[...document.querySelectorAll("dialog .send-conflict button")].map(b => b.textContent).join("|") === "Utiliser « Mire PAD (2).mxf »|Remplacer le fichier existant"'), 'choix proposés');
  await shot('18e-send-to-conflit');
  await js('document.querySelector("dialog .send-conflict .btn-primary").click(); true');
  await waitFor('[...document.querySelectorAll(".send-item")].some(i => i.innerText.includes("Antenne/Mire PAD (2).mxf") && i.querySelector(".badge-ready"))', 'second envoi sous le nom libre', 180000);
  const files2 = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.json()).then(d => d.entries.map(e => e.name).sort().join('|'))`);
  assert(files2 === 'Mire PAD (2).mxf|Mire PAD.mxf', `fichiers après le second envoi : ${files2}`);
  // Subclip virtuel : points posés au lecteur (touches I / O), puis « Send to » du subclip (même dialogue, même route) :
  // seul le segment est livré, en fichier physique, sur le stockage de playout.
  await waitFor('document.querySelector("#subclip-in") && document.querySelector(".player video")?.readyState >= 1', 'section Subclips et lecteur');
  const seek = (t) => js(`new Promise((ok) => { const v = document.querySelector('.player video'); v.pause();
    v.addEventListener('seeked', () => ok(true), {once: true}); v.currentTime = ${t}; })`);
  await js('document.activeElement?.blur(); true');
  assert(await js('!!document.querySelector(".player .timeline .tl-track") && document.querySelector(".tl-flag-in").hidden'), 'timeline à marqueurs, sans point au départ');
  // Un seul lecteur : pas de contrôles natifs, la barre intégrée porte la timeline (barre de lecture)
  assert(await js(`(() => { const v = document.querySelector('.player video'); const bars = document.querySelectorAll('.player .player-controls');
    return !v.controls && bars.length === 1 && !!bars[0].querySelector('.timeline') && !!bars[0].querySelector('.pc-volume'); })()`), 'lecteur unique avec barre intégrée');
  // Forme d'onde (crêtes audio du proxy, FFmpeg réel) au-dessus de la barre de lecture : sinus 1 kHz à -8 dB → pics
  // dessinés ; clic à 75 % → lecture déplacée aux trois quarts.
  await waitFor('document.querySelector(".player .wf.has-data .wf-canvas")?.clientWidth > 100', 'forme d’onde affichée sous la vidéo', 90000);
  const wfPeak = await js(`(() => { const c = document.querySelector('.wf-canvas'), x = c.getContext('2d'), d = x.getImageData(0, 0, c.width, c.height).data;
    let n = 0; for (let i = 3; i < d.length; i += 4) if (d[i] > 0) n += 1; return n / (c.width * c.height); })()`);
  assert(wfPeak > 0.3, `forme d'onde trop plate (${wfPeak})`);
  await js('document.querySelector(".wf-canvas").scrollIntoView({block: "center"}); true');
  await realHover('.wf-canvas', 0.75);
  await send('input.performActions', { context, actions: [{ type: 'pointer', id: 'souris', parameters: { pointerType: 'mouse' },
    actions: [{ type: 'pointerDown', button: 0 }, { type: 'pointerUp', button: 0 }] }] });
  await send('input.releaseActions', { context });
  await waitFor(`(() => { const v = document.querySelector('.player video'); return !v.seeking && Math.abs(v.currentTime / v.duration - 0.75) < 0.05
    && document.querySelector('.pc-time').textContent.startsWith('00:00:03'); })()`, 'clic sur la forme d’onde : lecture déplacée');
  // Partie lue (avant la tête de lecture) en couleur, reste en gris
  await waitFor(`(() => { const c = document.querySelector('.wf-canvas'), x = c.getContext('2d'), y = Math.round(c.height / 2) - 3;
    const [r1, g1, b1] = x.getImageData(Math.round(c.width * 0.5), y, 1, 1).data, [r2, g2, b2] = x.getImageData(Math.round(c.width * 0.9), y, 1, 1).data;
    return r1 > g1 + 40 && Math.abs(r2 - g2) < 30; })()`, 'partie lue de la forme d’onde en couleur');
  await shot('lecteur-forme-onde');
  await realClick('.player-controls .pc-btn');
  await waitFor('!document.querySelector(".player video").paused && document.querySelector(".player-controls .pc-btn").getAttribute("aria-label").startsWith("Pause")', 'bouton lecture de la barre intégrée');
  await realClick('.player-controls .pc-btn');
  await waitFor('document.querySelector(".player video").paused', 'bouton pause de la barre intégrée');
  // Barre de lecture : survol → barre épaissie, pastille agrandie, bulle du timecode visé (milieu de la barre)
  await realHover('.player .tl-track', 0.5);
  await waitFor(`(() => { const tip = document.querySelector('.tl-tip'); const d = document.querySelector('.player video').duration;
    return tip && !tip.hidden && /^\\d\\d:\\d\\d:\\d\\d:\\d\\d$/.test(tip.textContent) && !document.querySelector('.tl-hoverfill').hidden
      && document.querySelector('.tl-track').getBoundingClientRect().height > 5 && Number.isFinite(d); })()`, 'bulle du timecode au survol de la barre');
  await shot('lecteur-barre-survol');
  // Son : curseur déplié au survol, niveau affiché ; ↓ (pointeur sur le lecteur) baisse le volume de 5 %
  await realHover('.player-controls .pc-sound .pc-btn', 0.5);
  await waitFor('document.querySelector(".pc-volume-wrap").getBoundingClientRect().width > 40 && /%$/.test(document.querySelector(".pc-level").textContent)', 'curseur de volume déplié au survol');
  const vol0 = await js('document.querySelector(".player video").volume');
  await realKey('\uE015');                                       // flèche bas
  await waitFor(`Math.abs(document.querySelector(".player video").volume - ${Number(vol0)} + 0.05) < 0.001`, 'flèche bas : volume −5 %');
  assert(await js('document.querySelector(".pc-volume").style.getPropertyValue("--fill") === Math.round(document.querySelector(".player video").volume * 100) + "%"'), 'remplissage du curseur = volume');
  await shot('lecteur-son');
  await realKey('\uE013');                                       // flèche haut : volume rétabli
  // Plein écran demandé pour le lecteur entier (vidéo + barre à marqueurs). Firefox sans affichage refuse le vrai plein
  // écran : on vérifie l'élément visé par la demande (le rendu plein écran se vérifie dans un navigateur affiché).
  await js(`(() => { window.__fsTarget = null; const orig = Element.prototype.requestFullscreen;
    Element.prototype.requestFullscreen = function () { window.__fsTarget = this; Element.prototype.requestFullscreen = orig; return Promise.resolve(); };
    return true; })()`);
  await realClick('.player-controls .pc-btn[aria-label^="Plein écran"]');
  await waitFor('window.__fsTarget?.classList.contains("player") && !!window.__fsTarget.querySelector("video") && !!window.__fsTarget.querySelector(".timeline")', 'plein écran demandé pour le lecteur et sa timeline');
  // À l'arrêt (vidéo en pause) : I pose le point d'entrée
  await seek(1);
  await realKey('i');
  // Focus dans le champ OUT (cas d'un clic dans le champ) : O pose quand même le point, sans taper de lettre
  await seek(3);
  await js('document.querySelector("#subclip-out").focus(); true');
  await realKey('o');
  const marks = await js('document.querySelector("#subclip-in").value + "|" + document.querySelector("#subclip-out").value + "|" + document.querySelector("#subclip-dur").textContent');
  assert(marks === '00:00:01:00|00:00:03:00|00:00:02:00', `points posés au lecteur : ${marks}`);
  // Drapeaux IN et OUT sur la timeline, plage surlignée entre les deux (proportions : 1 s et 3 s sur 4 s)
  const flags = await js(`(() => { const t = document.querySelector('.tl-track').getBoundingClientRect();
    const x = (s) => { const r = document.querySelector(s).getBoundingClientRect(); return s.endsWith('in') ? r.left : r.right; };
    const f = (s) => Math.round(((x(s) - t.left) / t.width) * 100);
    return [!document.querySelector('.tl-flag-in').hidden, !document.querySelector('.tl-flag-out').hidden, !document.querySelector('.tl-range').hidden,
      f('.tl-flag-in'), f('.tl-flag-out')].join('|'); })()`);
  assert(/^true\|true\|true\|(24|25|26)\|(74|75|76)$/.test(flags), `drapeaux IN/OUT sur la timeline : ${flags}`);
  // Maj + I : retour au point d'entrée
  await js('document.activeElement?.blur(); true');
  await realKey('I', ['shift']);
  await waitFor('Math.abs(document.querySelector(".player video").currentTime - 1) < 0.05', 'Maj + I : retour au point d’entrée');
  await js('document.querySelector(".player").scrollIntoView({block: "start"}); window.scrollBy(0, -60); true');
  await shot('18e1-subclip-marqueurs');
  // Lecture IN → OUT : arrêt sur la dernière image du segment
  await js('[...document.querySelectorAll(".subclip-editor button")].find(b => b.textContent.includes("Lire IN → OUT")).click(); true');
  await waitFor('(v => v.paused && v.currentTime > 2.9 && v.currentTime < 3.0)(document.querySelector(".player video"))', 'lecture IN → OUT arrêtée à OUT', 15000);
  await fill('#subclip-title', 'Mire extrait');
  await js('document.querySelector(".subclip-editor").requestSubmit(); true');
  await waitFor('[...document.querySelectorAll(".subclip-card")].some(i => i.innerText.includes("Mire extrait") && /00:00:01:00\\s*→\\s*00:00:03:00/.test(i.innerText))', 'subclip créé');
  assert(await js('document.querySelectorAll(".tl-clips .tl-clip").length === 1'), 'subclip tracé sur la timeline');
  const clipsBefore = await js(`fetch('/assets?q=Mire', ${auth}).then(r => r.json()).then(d => d.total)`);
  assert(clipsBefore === 1, `le subclip ne crée aucun média : ${clipsBefore}`);
  await js('document.querySelector("#tab-subclips").click(); document.querySelector(".subclip-editor").scrollIntoView(); true');
  await shot('18e2-subclip-cree');
  await js('[...document.querySelectorAll(".subclip-card button")].find(b => b.textContent === "Send to").click(); true');
  await waitFor('document.activeElement?.id === "send-target"', 'dialogue Send to (subclip)');
  assert(await js('document.querySelector("dialog .notice").innerText.startsWith("Seul le segment 00:00:01:00 → 00:00:03:00")'), 'segment annoncé dans le dialogue');
  const clipName = await js('document.querySelector("#send-filename").value');
  assert(clipName === 'Mire extrait.mxf', `nom proposé (subclip) : ${clipName}`);
  await fill('#send-subdir', 'Antenne');
  await shot('18e3-subclip-send-to');
  await js('[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Envoyer").click(); true');
  await waitFor('[...document.querySelectorAll(".send-item")].some(i => i.innerText.includes("Antenne/Mire extrait.mxf") && i.querySelector(".badge-ready") && i.innerText.includes("subclip « Mire extrait » : 00:00:01:00 → 00:00:03:00"))', 'envoi du subclip terminé', 180000);
  const sizes = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.json()).then(d => JSON.stringify(Object.fromEntries(d.entries.map(e => [e.name, e.size]))))`);
  const sz = JSON.parse(sizes);
  assert(sz['Mire extrait.mxf'] > 0 && sz['Mire extrait.mxf'] < sz['Mire PAD.mxf'] * 0.7, `segment de 2 s livré (plus petit que le média de 4 s) : ${sizes}`);
  // Page Jobs : « Send to » est un type de job distinct, avec étapes, conformité, destination exacte et erreurs
  await go('#/jobs?kind=send');
  await waitFor('document.querySelector("#h-sends-jobs") && document.querySelectorAll("tr.send-row").length >= 3', 'envois dans la page Jobs');
  const rows = await js('[...document.querySelectorAll("tr.send-row")].map(r => r.innerText.replace(/\\s+/g, " ")).join(" || ")');
  assert(/Playout A › Antenne\/demo plateau\.mxf En échec.*Non conforme : Niveaux vidéo/.test(rows), `envoi refusé dans Jobs : ${rows}`);
  assert(/Antenne\/Mire PAD\.mxf Terminé fichier vérifié à destination \([0-9,]+ Mo\)/.test(rows), `destination vérifiée : ${rows}`);
  assert(rows.includes('Playout A › Antenne/Mire PAD.mxf') && rows.includes('Terminé') && rows.includes('transcodage direct'), `envoi terminé dans Jobs : ${rows}`);
  assert(await js('!document.querySelector("#h-jobs-list")'), 'filtre « Send to » : seuls les envois sont listés');
  await shot('18g-jobs-send-to');
  // Erreur présentée une seule fois (le détail de non-conformité n'est pas répété dans « Dernière erreur »)
  const failedText = await js('[...document.querySelectorAll("tr.send-row")].find(r => r.querySelector(".badge-failed")).innerText');
  assert((failedText.match(/Niveaux vidéo \(EBU R 103\)/g) || []).length === 1, `erreur répétée : ${failedText}`);
  // Rapport de conformité d'un envoi conforme : bouton dans la ligne, téléchargement avec la session
  const okRow = '[...document.querySelectorAll("tr.send-row")].find(r => r.innerText.includes("Antenne/Mire PAD.mxf") && r.querySelector(".badge-ready"))';
  assert(await js(`(${okRow}).innerText.includes("Conforme : 12 contrôles réussis") && !!(${okRow}).querySelector(".report-btn")`), 'bouton Rapport sur l’envoi conforme');
  await js(`(${okRow}).querySelector(".report-btn").click(); true`);
  await waitFor('!document.querySelector(".report-btn[aria-busy]")', 'téléchargement du rapport');
  assert(!(await text()).includes('Rapport indisponible'), 'erreur au téléchargement du rapport');
  const report = await js(`(async () => { const id = (${okRow}).querySelector(".report-btn").dataset.report;
    const r = await fetch('/sends/' + id + '/report', {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}});
    return r.status + '|' + r.headers.get('content-disposition') + '|' + (await r.text()); })()`);
  assert(/^200\|attachment; filename\*=UTF-8''rapport-conformite-Mire%20PAD\.txt\|/.test(report) && report.includes('Résultat : CONFORME (12/12 contrôles réussis)')
    && report.includes('Playout A › Antenne/Mire PAD.mxf'), `rapport téléchargé : ${report.slice(0, 300)}`);
  // Deux actions distinctes sur l'envoi en échec
  const failedRow = '[...document.querySelectorAll("tr.send-row")].find(r => r.innerText.includes("Antenne/demo plateau.mxf") && r.querySelector(".badge-failed"))';
  assert(await js(`(r => [...r.querySelectorAll(".send-actions button")].map(b => b.textContent.trim()).join("|"))(${failedRow})`) === 'Relancer|Envoyer quand même (format pivot)', 'deux actions distinctes sur l’envoi en échec');
  assert(await js(`!!(${failedRow}).querySelector(".report-btn")`), 'rapport téléchargeable aussi pour un envoi refusé');
  // « Relancer » : même envoi, livraison PAD normale (de nouveau refusée pour ce média hors gamut, état visible)
  await js(`[...(${failedRow}).querySelectorAll("button")].find(b => b.textContent.trim() === "Relancer").click(); true`);
  await waitFor('document.querySelector("main").innerText.includes("Envoi de « demo plateau.mxf » vers « Playout A » relancé")', 'relance demandée');
  await waitFor(`(r => r && !r.querySelector(".badge-failed"))([...document.querySelectorAll("tr.send-row")].find(r => r.innerText.includes("Antenne/demo plateau.mxf")))`, 'envoi relancé (en attente ou en cours)', 20000);
  await waitFor(`(${failedRow}) && (${failedRow}).innerText.includes("Fichier non publié")`, 'relance terminée : de nouveau refusée, erreur visible', 120000);
  // « Envoyer quand même (format pivot) » : sans avertissement ; nouvelle tâche qui produit le pivot si nécessaire et livre
  await js(`[...(${failedRow}).querySelectorAll("button")].find(b => b.textContent.includes("Envoyer quand même")).click(); true`);
  await waitFor('document.querySelector("main").innerText.includes("Envoi au format pivot de « demo plateau » lancé")', 'envoi au format pivot lancé');
  assert(!(await js('!!document.querySelector("dialog")')) && !(await text()).includes('peut être refusé'), 'aucun avertissement au clic');
  await waitFor('[...document.querySelectorAll("tr.send-row")].some(r => r.innerText.includes("Send to · format pivot") && r.querySelector(".badge-ready") && r.innerText.includes("fichier vérifié à destination"))', 'envoi au format pivot terminé', 120000);
  assert(await js(`!!(${failedRow})`), 'envoi en échec conservé');
  const files3 = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.json()).then(d => d.entries.map(e => e.name).sort().join('|'))`);
  assert(files3.includes('demo plateau.mxf'), `format pivot livré : ${files3}`);
  await shot('18h-jobs-envoyer-quand-meme');
  // Page Jobs : filtre d'état des traitements sans retour en haut ; sections nettement séparées ; plusieurs tailles d'écran
  await go('#/jobs');
  await waitFor('document.querySelector("#h-sends-jobs") && document.querySelector("#h-jobs-list") && document.querySelector("#h-jobs-list").offsetParent', 'deux sections de Jobs');
  const gap = await js('Math.round(document.querySelector("#h-jobs-list").getBoundingClientRect().top - document.querySelector(".sends-jobs").getBoundingClientRect().bottom + parseFloat(getComputedStyle(document.querySelector(".sends-jobs")).marginBottom) * 0 )');
  const sep = await js('(s => [parseFloat(getComputedStyle(s).marginBottom), getComputedStyle(s).borderBottomStyle])(document.querySelector(".sends-jobs")).join("|")');
  assert(gap >= 40 && sep.endsWith('|solid'), `séparation des sections : ${gap} px, ${sep}`);
  await js('window.scrollTo(0, 0); document.querySelector("#h-jobs-list").scrollIntoView({block: "start"}); true');
  await new Promise((r) => setTimeout(r, 300));
  const before = await js('Math.round(window.scrollY)');
  assert(before > 100, `page défilée avant le filtre : ${before}`);
  await js('document.querySelector(\'#h-jobs-list ~ .chips a[data-status="ready"]\').click(); true');
  await waitFor('document.querySelector(\'.chips a[data-status="ready"]\')?.getAttribute("aria-current") === "page" && location.hash === "#/jobs?status=ready"', 'filtre « Terminés » appliqué sur place');
  const after = await js('Math.round(window.scrollY)');
  assert(Math.abs(after - before) <= 40, `position de défilement perdue : ${before} → ${after}`);
  assert(await js('document.activeElement?.dataset.status === "ready"'), 'focus conservé sur le filtre');
  assert(await js('[...document.querySelectorAll("tr.job-row:not(.send-row)")].every(r => r.querySelector(".badge-ready"))'), 'jobs filtrés (terminés seulement)');
  await js('document.querySelector(\'.chips a[data-status="all"]\').click(); true');
  await waitFor('location.hash === "#/jobs" && document.querySelector(\'.chips a[data-status="all"]\')?.getAttribute("aria-current") === "page"', 'retour à « Tous »');
  for (const [w, hgt, name] of [[390, 844, '18i-jobs-390'], [1024, 768, '18i-jobs-1024'], [1920, 1080, '18i-jobs-1920']]) {
    await send('browsingContext.setViewport', { context, viewport: { width: w, height: hgt } });
    await new Promise((r) => setTimeout(r, 400));
    await js('window.scrollTo(0, 0); document.querySelector(".sends-jobs").scrollIntoView({block: "end"}); window.scrollBy(0, 120); true');
    await new Promise((r) => setTimeout(r, 200));
    const overflow = await js('document.documentElement.scrollWidth - document.documentElement.clientWidth');
    const culprits = overflow > 1 ? await js(`[...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth + 1 && !(e.parentElement && e.parentElement.getBoundingClientRect().right > document.documentElement.clientWidth + 1)).slice(0, 6).map(e => e.tagName + '.' + [...e.classList].join('.') + ':' + Math.round(e.getBoundingClientRect().right)).join(', ')`) : '';
    assert(overflow <= 1, `${w} px : débordement horizontal de la page (${overflow} px) : ${culprits}`);
    await shot(name);
  }
  await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
  // 3 bis. « Supprimer l'envoi » par clic droit (comme les jobs de vignette, proxy, pivot) : confirmation, puis retrait ;
  // l'envoi en échec disparaît, le fichier déjà livré par l'autre envoi reste sur le stockage de playout
  await go('#/jobs');
  await waitFor(`${failedRow}`, 'envoi en échec listé');
  const sendMenu = () => js(`(() => { const r = ${failedRow}; const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 60, clientY: b.top + 10 })); return true; })()`);
  await sendMenu();
  await waitFor('[...document.querySelectorAll(".context-menu button")].some(b => b.textContent === "Supprimer l’envoi" && b.classList.contains("is-danger") && b.getAttribute("aria-disabled") !== "true")', 'action « Supprimer l’envoi » proposée');
  assert(await js('[...document.querySelectorAll(".context-menu button")].map(b => b.textContent).join("|").startsWith("Relancer l’envoi|Envoyer quand même (format pivot)")'), 'actions de l’envoi dans le menu');
  await click('Supprimer l’envoi', '.context-menu button');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("demo plateau") && document.querySelector("dialog[open]").innerText.includes("journal d’audit")', 'confirmation nommant l’envoi et ses conséquences');
  await shot('18j-jobs-supprimer-envoi');
  await click('Supprimer l’envoi', 'dialog button');
  await waitFor(`document.querySelector("main").innerText.includes("Envoi supprimé") && !(${failedRow})`, 'envoi retiré de la liste, succès affiché');
  const kept = await js(`fetch('/storages/${plyId}/browse?path=Antenne', ${auth}).then(r => r.json()).then(d => d.entries.map(e => e.name).join('|'))`);
  assert(kept.includes('demo plateau.mxf'), `fichier livré conservé sur le playout : ${kept}`);
  // 4. Suppression du stockage de playout : bouton seulement une fois déconnecté, mot « Supprimer » à saisir
  await go('#/storages');
  await waitFor('[...document.querySelectorAll(".sto-item")].some(b => b.innerText.includes("Playout A"))', 'Playout A dans la liste');
  await js('[...document.querySelectorAll(".sto-item")].find(b => b.innerText.includes("Playout A")).click(); true');
  await waitFor(`${card}`, 'détail de Playout A');
  assert(await js(`!(${card}).querySelector('[data-key^="delete-"]')`), 'suppression proposée sur un stockage connecté');
  await js(`(${card}).querySelector('[data-key^="menu-"]').click(); true`);
  await waitFor('[...document.querySelectorAll("[role=menuitem]")].some(b => b.textContent.includes("Déconnecter…"))', 'menu du stockage');
  await js('[...document.querySelectorAll("[role=menuitem]")].find(b => b.textContent.includes("Déconnecter…")).click(); true');
  await waitFor('document.querySelector("dialog")?.innerText.includes("pourra être supprimé")', 'confirmation de déconnexion');
  await js('[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Déconnecter").click(); true');
  await waitFor(`(${card})?.querySelector('[data-key^="delete-"]')`, 'bouton Supprimer après déconnexion', 15000);
  await js(`(${card}).querySelector('[data-key^="delete-"]').click(); true`);
  await waitFor('document.querySelector("dialog .typed-confirm input") && document.activeElement === document.querySelector("dialog .typed-confirm input")', 'saisie du mot de confirmation');
  const delBtn = '[...document.querySelectorAll("dialog button")].find(b => b.textContent === "Supprimer le stockage")';
  assert(await js(`${delBtn}.disabled`), 'bouton actif sans le mot');
  await fill('dialog .typed-confirm input', 'supprimer');
  assert(await js(`${delBtn}.disabled`), 'mot inexact accepté');
  await fill('dialog .typed-confirm input', 'Supprimer');
  assert(!(await js(`${delBtn}.disabled`)), 'bouton inactif avec le mot exact');
  await shot('18f-stockage-suppression-confirmee');
  await js(`${delBtn}.click(); true`);
  await waitFor('document.querySelector("main").innerText.includes("Stockage « Playout A » supprimé") && ![...document.querySelectorAll(".sto-item strong")].some(h => h.textContent === "Playout A")', 'stockage supprimé', 15000);
  // 5. Destination inconnue (ou non ply) : refusée par le serveur
  const denied = await js(`fetch('/assets/${aid}/sends', {method: 'POST', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: JSON.stringify({storage_id: '00000000-0000-0000-0000-000000000000'})}).then(r => r.status)`);
  assert(denied === 422, `destination inconnue : ${denied}`);
});
await step('Métadonnées descriptives : champ ajouté dans Paramètres, champ standard rendu obligatoire, saisie sur la fiche, filtres de la bibliothèque', async () => {
  await go('#/admin/settings');
  await waitFor('[...document.querySelectorAll(".fields-table tbody th")].some(t => t.textContent.startsWith("Émission") && t.textContent.includes("Standard"))', 'champs TV standards');
  // champ ajouté : liste de choix (clé proposée depuis le libellé)
  await click('Ajouter un champ');
  await waitFor('document.activeElement?.id === "fa-label"', 'formulaire de champ');
  await fill('#fa-label', 'Statut des droits');
  assert(await js('document.querySelector("#fa-key").value === "statut_des_droits"'), 'clé proposée');
  await js('(() => { const t = document.querySelector("#fa-type"); t.value = "choice"; t.dispatchEvent(new Event("change")); return true; })()');
  await js('document.querySelector(".fields-admin-form").requestSubmit(); true');
  await waitFor('document.querySelector("#fa-choices")?.getAttribute("aria-invalid") === "true"', 'choix obligatoires signalés');
  await fill('#fa-choices', 'Libre\nRestreint\nInterdit');
  await js('document.querySelector(".fields-admin-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Champ « Statut des droits » ajouté")', 'champ ajouté');
  // champ standard rendu obligatoire
  await js('[...document.querySelectorAll(".fields-table tbody tr")].find(r => r.querySelector("th").textContent.startsWith("Description")).querySelector("[data-edit]").click(); true');
  await waitFor('document.querySelector("#fa-type")?.disabled === true && document.querySelector("#fa-key").disabled', 'clé et type d’un champ standard verrouillés');
  await js('document.querySelector("#fa-required").click(); document.querySelector(".fields-admin-form").requestSubmit(); true');
  await waitFor('[...document.querySelectorAll(".fields-table tbody th")].some(t => t.textContent.startsWith("Description") && t.textContent.includes("Obligatoire"))', 'description obligatoire');
  await shot('16d-parametres-champs');
  // saisie sur la fiche
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}';
  const aid = await js(`fetch('/assets?q=demo%20plateau', ${auth}).then(r => r.json()).then(d => d.items[0].id)`);
  await go(`#/assets/${aid}`);
  await waitFor('document.querySelector(".production-meta")?.innerText.includes("obligatoire à renseigner : Description")', 'champ obligatoire signalé sur la fiche');
  await js('document.querySelector("#fields-edit").click(); true');
  await waitFor('document.querySelector("#fld-statut_des_droits")', 'formulaire des informations');
  await fill('#fld-programme', 'JT 20h');
  await fill('#fld-tags', 'Plateau, Démo, plateau');
  await fill('#fld-shot_date', '2026-09-01');
  await js('document.querySelector("#fld-statut_des_droits").value = "Libre"; true');
  await js('document.querySelector(".fields-form").requestSubmit(); true');
  await waitFor('document.querySelector("#fld-description")?.getAttribute("aria-invalid") === "true" && document.activeElement?.id === "fld-description"', 'description manquante signalée');
  await fill('#fld-description', 'Plateau de démonstration\navec invité');
  await js('document.querySelector(".fields-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Informations de production enregistrées")', 'informations enregistrées');
  await waitFor('[...document.querySelectorAll(".production-meta .tag")].map(t => t.textContent).join("|") === "Plateau|Démo" && document.querySelector(".production-meta").innerText.includes("1 septembre 2026") && document.querySelector(".production-meta").innerText.includes("Libre")', 'valeurs affichées (mots-clés, date, choix)');
  await shot('16e-fiche-informations-production');
  // recherche : texte de la description, filtres émission et autre champ
  await go(`#/library?q=${encodeURIComponent('avec invit')}`);   // démo : repli SQL sur SQLite (accents non repliés)
  await waitFor('document.querySelector("main").innerText.includes("demo plateau")', 'recherche dans la description');
  await go(`#/library?programme=${encodeURIComponent('jt 20H')}`);
  await waitFor('document.querySelector("details.meta-filters")?.open && [...document.querySelectorAll(".filter-chip")].some(c => c.textContent.includes("Émission : jt 20H")) && document.querySelector("main").innerText.includes("demo plateau")', 'filtre émission');
  await go(`#/library?field=${encodeURIComponent('statut_des_droits=Restreint')}`);
  await waitFor('document.querySelector("main").innerText.includes("Aucun média") || document.querySelector("main").innerText.includes("0 média")', 'filtre autre champ sans résultat');
  await go(`#/library?field=${encodeURIComponent('statut_des_droits=libre')}`);
  await waitFor('document.querySelector("main").innerText.includes("demo plateau") && [...document.querySelectorAll(".filter-chip")].some(c => c.textContent.includes("Statut des droits : libre"))', 'filtre autre champ');
  await shot('16f-bibliotheque-filtres-metadonnees');
  // remise en état : description facultative pour la suite
  await js(`fetch('/metadata-fields', ${auth}).then(r => r.json()).then(l => fetch('/metadata-fields/' + l.find(f => f.key === 'description').id, {method: 'PATCH', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: JSON.stringify({required: false})})).then(r => r.status)`);
});
await step('Niveaux d’accès : l’admin interdit « Actualités » au lecteur, qui ne voit plus ni le dossier ni ses médias', async () => {
  const actu = await js('fetch("/folders", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.json()).then(f => f.find(x => x.name === "Actualités").id)');
  await go(`#/admin/folders?id=${actu}`);
  await waitFor('document.querySelector("main").innerText.includes("Attribuer un accès")', 'écran des accès');
  const t = await text();
  assert(t.includes('Interdit') && t.includes('Lecture seule') && t.includes('Modification') && t.includes('Votre accès ici'), 'niveaux non présentés');
  const groups = await js('[...document.querySelectorAll("main form select optgroup")].map(g => g.label).join("|")');
  assert(groups.includes('Niveaux d’accès') && groups.includes('Rôles avancés'), `groupes : ${groups}`);
  await js(`(() => { const [who, level] = document.querySelectorAll('main form.inline-form select');
    who.value = [...who.options].find(o => o.textContent === 'lecteur@demo.local').value; level.value = 'none';
    who.closest('form').querySelector('button[type=submit]').click(); return true; })()`);
  await waitFor('[...document.querySelectorAll("tbody tr")].some(r => r.innerText.includes("lecteur@demo.local") && r.querySelector("select").value === "none")', 'Interdit attribué');
  await shot('11b-niveaux-acces');
  await click('Se déconnecter');
  await login('lecteur@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'lecteur connecté');
  await go('#/library?view=list');
  await waitFor('document.querySelector("main").innerText.includes("Aucun média")', 'médias d’Actualités invisibles');
  assert(!(await text()).includes('Actualités'), 'dossier interdit visible dans l’arborescence');
  const status = await js(`fetch('/folders/${actu}', {headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  assert(status === 404, `dossier interdit accessible par l’API (${status})`);
  await click('Se déconnecter');
  await login('admin@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'retour admin');
});
await step('Groupes : création, membre, accès hérité ; Interdit direct prioritaire, puis droits hérités visibles (admin et utilisateur), suppression confirmée', async () => {
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}';
  const actu = await js(`fetch("/folders", ${auth}).then(r => r.json()).then(f => f.find(x => x.name === "Actualités").id)`);
  await go('#/admin/groups');
  // Même présentation que la page Utilisateurs : état vide avec action, « Nouveau groupe » en boîte de dialogue
  await waitFor('document.querySelector("#grp-new") && document.querySelector("main").innerText.includes("Aucun groupe") && document.querySelector("#group-search")', 'page Groupes (état vide)');
  await shot('11b-groupes-vide');
  await js('document.querySelector("#grp-new").click(); true');
  await waitFor('document.querySelector("dialog[open] #grp-name") && document.activeElement?.id === "grp-name"', 'boîte « Nouveau groupe », focus sur le nom');
  await js('document.querySelector("#grp-form").requestSubmit(); true');
  await waitFor('document.querySelector("#grp-name")?.getAttribute("aria-invalid") === "true"', 'nom obligatoire signalé');
  await fill('#grp-name', 'Rédaction');
  await fill('#grp-desc', 'Journalistes');
  await js('document.querySelector("#grp-form").requestSubmit(); true');
  await waitFor('!document.querySelector("dialog[open]") && document.querySelector("main").innerText.includes("Groupe « Rédaction » créé")', 'groupe créé');
  await waitFor('document.querySelector("[data-group]") && document.querySelector("#grp-add-member")', 'groupe listé et ouvert');
  await js(`(() => { const s = document.querySelector('#grp-add-member'); s.value = [...s.options].find(o => o.textContent.startsWith('lecteur@demo.local')).value; s.closest('form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("main").innerText.includes("lecteur@demo.local ajouté au groupe")', 'membre ajouté');
  await waitFor('document.querySelector("#grp-grant-folder")', 'formulaire d’accès');
  await js(`(() => { const f = document.querySelector('#grp-grant-folder'); f.value = ${JSON.stringify(actu)}; document.querySelector('#grp-grant-role').value = 'editor'; f.closest('form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("main").innerText.includes("Modification sur « Actualités » et ses sous-dossiers")', 'accès attribué au groupe');
  await shot('11c-groupe');
  // Le lecteur a un Interdit direct sur Actualités (étape précédente) : il prime sur le groupe.
  await go('#/admin/users');
  await waitFor('[...document.querySelectorAll("tbody tr")].some(r => r.innerText.includes("lecteur@demo.local") && r.innerText.includes("Rédaction"))', 'groupe affiché dans la liste des comptes');
  const uid = await js(`fetch('/users', ${auth}).then(r => r.json()).then(l => l.find(u => u.email === 'lecteur@demo.local').id)`);
  await waitFor(`document.querySelector('[data-actions="${uid}"]')`, `bouton « Actions » (${uid})`);
  await js(`document.querySelector('[data-actions="${uid}"]').click(); true`);
  await waitFor('document.querySelector(".context-menu[role=menu]")', 'menu des actions');
  await click('Droits…', '[role=menuitem]');
  await waitFor('document.querySelector("dialog[open] .access-table")?.innerText.includes("Interdit attribué à la personne : prime sur ses groupes")', 'Interdit direct prioritaire expliqué');
  assert(await js('document.querySelector("dialog[open]").innerText.includes("Groupe Rédaction : Modification")'), 'origine groupe affichée');
  await shot('11d-droits-effectifs');
  await click('Fermer', 'dialog button');
  // Retrait de l'Interdit direct : le lecteur hérite de la Modification du groupe
  await js(`fetch('/folders/${actu}/grants/${uid}', {method: 'DELETE', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}).then(r => r.status)`);
  await click('Se déconnecter');
  await login('lecteur@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'lecteur connecté');
  await go('#/account');
  await waitFor('document.querySelector("#h-access") && document.querySelector(".access-table")?.innerText.includes("Groupe Rédaction : Modification")', 'droits hérités visibles par l’utilisateur');
  assert((await text()).includes('Rédaction') && (await text()).includes('Actualités'), 'groupes et dossier affichés');
  const st = await js(`fetch('/folders/${actu}', ${auth}).then(r => r.json()).then(f => [...f.rights].sort().join(','))`);
  assert(st === 'edit,read,upload', `droits hérités du groupe : ${st}`);
  assert(await js(`fetch('/groups', ${auth}).then(r => r.status)`) === 403, 'gestion des groupes accessible à un utilisateur');
  await shot('11e-mes-droits');
  await click('Se déconnecter');
  await login('admin@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'retour admin');
  // Suppression confirmée : les droits du groupe disparaissent
  await go('#/admin/groups');
  await waitFor('document.querySelector("[data-group]")', 'liste des groupes');
  // Recherche, filtres et sélection multiple : deux groupes de plus, sans membre
  for (const n of ['Régie A', 'Régie B']) await js(`fetch('/groups', {method: 'POST', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session'), 'Content-Type': 'application/json'}, body: JSON.stringify({name: ${JSON.stringify(n)}})}).then(r => r.status)`);
  await go('#/admin/users');
  await go('#/admin/groups');
  await waitFor('document.querySelectorAll("#groups-table tbody tr").length === 3', 'trois groupes listés');
  assert(await js('document.querySelector("#groups-table caption").textContent === "3 groupes" && document.querySelector("[data-filter=empty] strong").textContent === "2"'), 'compteurs des filtres');
  await fill('#group-search', 'regie');
  await waitFor('document.querySelectorAll("#groups-table tbody tr").length === 2 && document.querySelector("#groups-table caption").textContent === "2 groupes sur 3"', 'recherche sans accents');
  await fill('#group-search', 'zzz');
  await waitFor('document.querySelector("main").innerText.includes("Aucun groupe ne correspond")', 'aucun résultat expliqué');
  await click('Tout afficher');
  await waitFor('document.querySelectorAll("#groups-table tbody tr").length === 3', 'liste complète');
  // Menu « Actions » (clic droit) : mêmes conventions que les comptes
  await js(`(() => { const r = [...document.querySelectorAll("#groups-table tbody tr")].find(t => t.innerText.includes("Régie A")); const b = r.getBoundingClientRect();
    r.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: b.left + 80, clientY: b.top + 10 })); return true; })()`);
  await waitFor('[...document.querySelectorAll(".context-menu [role=menuitem]")].map(b => b.textContent).join("|") === "Gérer les membres et les accès|Renommer…|Supprimer le groupe…"', 'menu des actions du groupe');
  await click('Renommer…', '[role=menuitem]');
  await waitFor('document.querySelector("dialog[open] #grp-name")?.value === "Régie A"', 'renommage prérempli');
  await fill('#grp-name', 'Régie 1');
  await js('document.querySelector("#grp-form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Groupe « Régie 1 » enregistré")', 'groupe renommé');
  // Sélection des deux régies → suppression groupée, mot de confirmation exigé
  await js(`[...document.querySelectorAll("#groups-table tbody tr")].filter(t => t.innerText.includes("Régie")).forEach(t => t.querySelector(".row-check").click()); true`);
  await waitFor('document.querySelector("#groups-bulk-delete")?.textContent === "Supprimer (2)…"', 'barre d’actions groupées');
  await shot('11f-groupes-selection');
  await js('document.querySelector("#groups-bulk-delete").click(); true');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("« Régie 1 », « Régie B »") && document.querySelector("dialog[open]").innerText.includes("Aucun membre : personne ne perd d’accès")', 'confirmation nommant les groupes et les conséquences');
  assert(await js('[...document.querySelectorAll("dialog[open] button")].find(b => b.textContent === "Supprimer 2 groupes").disabled'), 'suppression possible sans saisie');
  await fill('dialog[open] input[type=text]', 'SUPPRIMER');
  await click('Supprimer 2 groupes', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("2 groupes supprimés") && document.querySelectorAll("#groups-table tbody tr").length === 1', 'suppression groupée');
  // Affichage sur différentes tailles d'écran : aucun débordement horizontal de la page
  await js('document.querySelector("[data-group]").click(); true');
  await waitFor('document.querySelector("#grp-add-member")', 'fiche du groupe ouverte');
  for (const [w, hgt, name] of [[390, 844, '11g-groupes-390'], [1024, 768, '11g-groupes-1024'], [1920, 1080, '11g-groupes-1920']]) {
    await send('browsingContext.setViewport', { context, viewport: { width: w, height: hgt } });
    await new Promise((r) => setTimeout(r, 400));
    const overflow = await js('document.documentElement.scrollWidth - document.documentElement.clientWidth');
    assert(overflow <= 1, `${w} px : débordement horizontal de la page Groupes (${overflow} px)`);
    const wrap = await js('(t => t.scrollWidth - t.clientWidth)(document.querySelector("#groups-table").closest(".table-wrap"))');
    assert(wrap <= 1, `${w} px : tableau des groupes plus large que l'écran (${wrap} px à faire défiler)`);
    await shot(name);
  }
  await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
  // Suppression d'un groupe depuis sa fiche : les droits du groupe disparaissent
  await waitFor('[...document.querySelectorAll("button")].some(b => b.textContent === "Supprimer le groupe")', 'bouton de suppression');
  await click('Supprimer le groupe');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("1 appartenance supprimée : les membres perdent aussitôt les accès que ce groupe leur donnait (1 accès par dossier)")', 'conséquences annoncées');
  await click('Supprimer le groupe', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("Groupe « Rédaction » supprimé") && document.querySelector("main").innerText.includes("Aucun groupe")', 'groupe supprimé');
});
await step('Compte créé par un admin → changement de mot de passe imposé, configuration initiale fermée', async () => {
  await go('#/admin/users');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'utilisateurs');
  await click('Nouveau compte');
  await waitFor('document.querySelector("dialog[open] #new-user-username")', 'boîte de création');
  await fill('#new-user-username', 'nouveau');                 // identifiant sans « @ »
  await fill('#new-user-email', 'pas-un-email');                // e-mail facultatif, mais vérifié s'il est saisi
  await click('Créer le compte', 'dialog button');
  await waitFor('document.querySelector("#new-user-email[aria-invalid=true]")', 'e-mail invalide signalé');
  await fill('#new-user-email', '');
  await fill('#new-user-pw', 'mot de passe initial 1');
  await shot('15a-creation-compte');
  await click('Créer le compte', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]") && document.querySelectorAll("tbody tr").length === 4 && document.querySelector("main").innerText.includes("Mot de passe à changer")', 'compte créé, changement attendu');
  await js('document.querySelector("[data-filter=password]").click(); true');
  await waitFor('document.querySelectorAll("tbody tr").length === 1', 'filtre « mot de passe à changer »');
  await fill('#user-search', 'introuvable-xyz');
  await waitFor('document.querySelector("main").innerText.includes("Aucun compte ne correspond")', 'état vide de la recherche');
  await click('Tout afficher');
  await waitFor('document.querySelectorAll("tbody tr").length === 4', 'liste complète');
  await click('Se déconnecter');
  await go('#/setup');
  await waitFor('location.hash.startsWith("#/login")', 'configuration initiale fermée (un admin existe)');
  await login('nouveau', 'mot de passe initial 1');   // connexion avec un identifiant sans « @ »
  await waitFor('location.hash === "#/change-password" && document.querySelector("h1")?.textContent === "Changez votre mot de passe"', 'écran de changement imposé');
  assert((await navLabels()) === '', 'navigation visible avant le changement');
  assert(!(await js('Boolean(document.querySelector("#global-search"))')), 'recherche visible avant le changement');
  await shot('15b-changement-mot-de-passe-impose');
  await go('#/library');
  await waitFor('location.hash === "#/change-password"', 'contournement par URL refusé');
  const before = await js('fetch("/assets", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.status)');
  assert(before === 403, `API accessible avant le changement (${before})`);
  await js(`(() => { const [c, n, k] = document.querySelectorAll('main form input[type=password]');
    for (const [el, v] of [[c, 'mot de passe initial 1'], [n, 'mon mot de passe perso'], [k, 'mon mot de passe perso']]) { el.value = v; el.dispatchEvent(new Event('input', {bubbles: true})); }
    document.querySelector('main form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'accès après changement');
  const after = await js('fetch("/assets", {headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session")}}).then(r => r.status)');
  assert(after === 200, `API refusée après le changement (${after})`);
  await click('Se déconnecter');  // étapes suivantes : session administrateur, comme avant
  await login('admin@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'retour admin');
});
await step('Utilisateurs : suppression d’un compte avec confirmation saisie, impossible sur soi-même', async () => {
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session"), "Content-Type": "application/json"}}';
  const created = await js(`fetch('/users', {method: 'POST', ...${auth}, body: JSON.stringify({email: 'a-supprimer@demo.local', password: 'mot de passe initial 2'})}).then(r => r.json()).then(u => u.id)`);
  const me = await js(`fetch('/auth/me', ${auth}).then(r => r.json()).then(u => u.id)`);
  await go('#/admin/users');
  await waitFor(`document.querySelector('[data-actions="${created}"]')`, 'compte à supprimer listé');
  // Son propre compte : suppression proposée mais désactivée, avec la raison.
  await js(`document.querySelector('[data-actions="${me}"]').click(); true`);
  await waitFor('[...document.querySelectorAll("[role=menuitem]")].some(b => b.textContent === "Supprimer le compte…" && b.getAttribute("aria-disabled") === "true")', 'suppression de soi désactivée');
  await js('document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape"})); document.querySelector(".context-menu")?.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true})); true');
  await waitFor('!document.querySelector(".context-menu")', 'menu fermé');
  await js(`document.querySelector('[data-actions="${created}"]').click(); true`);
  await click('Supprimer le compte…', '[role=menuitem]');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("irréversible")', 'confirmation de suppression');
  assert(await js('[...document.querySelectorAll("dialog[open] button")].find(b => b.textContent === "Supprimer le compte").disabled'), 'suppression possible sans saisie');
  await shot('15c-suppression-compte');
  await fill('dialog[open] input[type=text]', 'SUPPRIMER');
  await click('Supprimer le compte', 'dialog button');
  await waitFor(`!document.querySelector('[data-actions="${created}"]') && document.querySelector("main").innerText.includes("Compte a-supprimer@demo.local supprimé")`, 'compte supprimé');
  const left = await js(`fetch('/users', ${auth}).then(r => r.json()).then(l => l.some(u => u.email === 'a-supprimer@demo.local'))`);
  assert(!left, 'compte toujours présent côté API');
});
await step('Dépôt d’un .MOV au type générique (application/octet-stream) → reconnu comme vidéo, vignette et proxy (FFmpeg réel)', async () => {
  await go('#/upload');
  await waitFor('document.querySelector("input[type=file]")', 'formulaire dépôt');
  // Comme un navigateur qui ne connaît pas l'extension : type générique, nom en majuscules de caméra.
  await js(`(async () => { const b = await (await fetch('/e2e/sample.mp4')).arrayBuffer(); const dt = new DataTransfer();
    dt.items.add(new File([b], 'P1010261.MOV', {type: 'application/octet-stream'})); document.querySelector('input[type=file]').files = dt.files;
    document.querySelector('main form').requestSubmit(); return true; })()`);
  await waitFor('document.querySelector(".upload-list")?.innerText.includes("Traitement terminé")', 'traitement du .MOV', 60000);
  const id = await js('[...document.querySelectorAll(".upload-list a")].find(a => a.textContent === "Ouvrir la fiche").hash.split("/").pop()');
  const auth = "{headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}";
  await waitFor(`fetch('/assets/${id}', ${auth}).then(r => r.json()).then(a => a.derivatives.filter(d => ['thumbnail', 'proxy'].includes(d.kind) && d.status === 'ready').length === 2)`,
    'vignette et proxy du .MOV prêts', 60000);
  const a = JSON.parse(await js(`fetch('/assets/${id}', ${auth}).then(r => r.text())`));
  assert(a.mime_type === 'video/quicktime' && a.media_metadata.detected_kind === 'video', `type : ${a.mime_type} / ${a.media_metadata.detected_kind}`);
  await go(`#/assets/${id}`);
  await waitFor('document.querySelector("main video")', 'lecture du proxy du .MOV sur la fiche');
  await shot('03c-depot-mov');
});
await step('Fiche : renommer le média, nouvelle version par l’API (versions, historique des actions, téléchargement, retraitement FFmpeg réel)', async () => {
  const id = await js('location.hash.split("/").pop()');            // fiche du .MOV de l'étape précédente
  const auth = "{headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}}";
  await waitFor('document.querySelector("#rename-open") && document.querySelector(".versions table")', 'renommer et historique affichés');
  assert(!(await text()).includes('non disponible'), 'ancien message « non disponible » encore affiché');
  // 1. renommer : titre vide refusé, puis enregistré (en-tête et API)
  await js('document.querySelector("#rename-open").click(); true');
  await waitFor('document.activeElement?.id === "rename-title"', 'champ titre');
  await fill('#rename-title', '   ');
  await js('document.querySelector(".rename-form").requestSubmit(); true');
  await waitFor('document.querySelector("#rename-title")?.getAttribute("aria-invalid") === "true"', 'titre vide refusé');
  await fill('#rename-title', 'Rushes  caméra  P1010261');
  await js('document.querySelector(".rename-form").requestSubmit(); true');
  await waitFor('document.querySelector("h1")?.textContent === "Rushes caméra P1010261" && document.querySelector("main").innerText.includes("Média renommé")', 'titre renommé');
  // 2. nouvelle version déposée par l'API (le formulaire n'est plus sur la fiche), historique v2 / v1
  assert(await js('!document.querySelector("#version-file") && !document.querySelector(".version-form")'), 'formulaire « Nouvelle version » encore affiché');
  assert(await js(`(async () => { const b = await (await fetch('/e2e/sample.mp4')).arrayBuffer(); const f = new FormData();
    f.append('file', new File([b], 'P1010261_v2.mov', {type: ''})); f.append('comment', 'Étalonnage final');
    return (await fetch('/assets/${id}/versions', {method: 'POST', body: f, ...${auth}})).status === 201; })()`), 'nouvelle version refusée par l’API');
  await go(`#/library`);
  await go(`#/assets/${id}`);                                    // fiche relue : suit le retraitement de la v2
  const versions = JSON.parse(await js(`fetch('/assets/${id}/versions', ${auth}).then(r => r.text())`));
  assert(versions.items.map((v) => v.number).join() === '2,1' && versions.items[0].comment === 'Étalonnage final'
    && versions.items[0].filename === 'P1010261_v2.mov' && versions.items[1].filename === 'P1010261.MOV', JSON.stringify(versions.items));
  // 3. retraitement réel de la nouvelle version, aperçu de retour ; les deux originaux restent téléchargeables
  await waitFor(`fetch('/assets/${id}', ${auth}).then(r => r.json()).then(a => a.status === 'indexed' && a.derivatives.filter(d => ['thumbnail', 'proxy'].includes(d.kind) && d.status === 'ready').length === 2)`,
    'v2 indexée, vignette et proxy refaits', 60000);
  await waitFor('document.querySelector("main video") && document.querySelectorAll(".versions tbody tr").length === 2', 'aperçu et historique à jour');
  // version actuelle : bouton « Télécharger l'original » seulement ; version précédente : lien dans l'historique
  assert(await js('document.querySelectorAll(".versions a[download]").length === 1 && document.querySelector(".versions tr.is-current").innerText.includes("Bouton « Télécharger l’original »")'), 'téléchargement de la version actuelle en double');
  const sizes = await js(`Promise.all([...document.querySelectorAll('.versions a[download]'), [...document.querySelectorAll('a')].find(a => a.textContent === 'Télécharger l’original')].map(a => fetch(a.href).then(r => r.ok ? r.arrayBuffer() : null).then(b => b && b.byteLength))).then(x => x.join())`);
  assert(/^\d+,\d+$/.test(sizes) && !sizes.split(',').includes('0'), `téléchargement des versions : ${sizes}`);
  // historique des actions : renommage et nouvelle version, avec l'auteur
  await waitFor('document.querySelector(".asset-history")?.innerText.includes("Renommé en « Rushes caméra P1010261 »") && document.querySelector(".asset-history").innerText.includes("Nouvelle version du fichier déposée (v2)")', 'historique des actions');
  await shot('06e-versions');
});
await step('Documentation de l’API : Swagger UI servie par l’API (sans CDN), jeton via « Authorize », essai d’un appel réel', async () => {
  const origin = BASE.replace(/\/ui\/?$/, '');
  const token = await js('sessionStorage.getItem("mam.session")');
  await send('browsingContext.navigate', { context, url: `${origin}/docs`, wait: 'complete' });
  try {
  await waitFor('document.querySelector(".swagger-ui .info .title")?.textContent.includes("Theia API")', 'Swagger UI affichée', 20000);
  await waitFor('document.querySelectorAll(".opblock-tag-section").length >= 10', 'groupes d’opérations (tags)');
  assert(await js('[...document.scripts].every(s => !s.src || s.src.startsWith(location.origin))'), 'script externe chargé');
  assert(await js('document.querySelector(".scheme-container .authorize") !== null'), 'bouton Authorize');
  // jeton saisi pour cet onglet seulement, puis appel réel GET /auth/me via « Try it out »
  await js(`window.ui.preauthorizeApiKey("bearerAuth", ${JSON.stringify(token)}); true`);
  await js('document.querySelector("#operations-tag-auth").click(); true');            // groupe « auth » déplié
  await waitFor('document.querySelector("#operations-auth-me_auth_me_get")', 'opération GET /auth/me');
  await js('(() => { const op = document.querySelector("#operations-auth-me_auth_me_get"); if (!op.classList.contains("is-open")) op.querySelector(".opblock-summary-control").click(); return true; })()');
  await waitFor('document.querySelector("#operations-auth-me_auth_me_get .try-out__btn")', 'bouton Try it out');
  await js('document.querySelector("#operations-auth-me_auth_me_get .try-out__btn").click(); true');
  await waitFor('document.querySelector("#operations-auth-me_auth_me_get .execute")', 'bouton Execute');
  await js('document.querySelector("#operations-auth-me_auth_me_get .execute").click(); true');
  await waitFor('document.querySelector("#operations-auth-me_auth_me_get .live-responses-table .response-col_status")', 'réponse de GET /auth/me', 15000);
  const live = await js('document.querySelector("#operations-auth-me_auth_me_get .live-responses-table").innerText');
  assert(/^\s*200\b/m.test(live) && live.includes('"email"'), `réponse de GET /auth/me : ${live.slice(0, 300)}`);
  assert(await js('Object.keys(localStorage).every(k => !/auth/i.test(k)) && !JSON.stringify(localStorage).includes(' + JSON.stringify(token) + ')'), 'jeton enregistré dans le navigateur');
  await shot('17-swagger-ui');
  } finally {                                                                            // les étapes suivantes partent de l'interface
    await send('browsingContext.navigate', { context, url: `${BASE}/`, wait: 'complete' });
    await waitFor('document.querySelector("h1")', 'retour à l’interface');
  }
});
await step('Sélection multiple : médias (tout sélectionner, Ctrl/Maj + clic, Ctrl + A, Échap, suppression groupée confirmée), comptes, mobile', async () => {
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session"), "Content-Type": "application/json"}}';
  // Deux médias jetables, importés pour ce test.
  const ids = [];
  for (const t of ['lot-a', 'lot-b', 'lot-c']) {
    ids.push(await js(`(async () => { const fd = new FormData(); fd.append('title', '${t}'); fd.append('file', new Blob(['x'], {type: 'video/mp4'}), '${t}.mp4');
      const r = await fetch('/assets', {method: 'POST', headers: {Authorization: 'Bearer ' + sessionStorage.getItem('mam.session')}, body: fd}); return (await r.json()).id; })()`));
  }
  await go('#/library?q=lot&view=list');
  // Recherche indexée de façon asynchrone : recharger jusqu'à voir les trois médias.
  for (let i = 0; i < 20 && !(await js(`${JSON.stringify(ids)}.every(i => document.querySelector('.row-check[data-id="' + i + '"]'))`)); i++) {
    await sleep(500);
    if (i % 4 === 3) await js('location.reload(); true');
  }
  await waitFor(`${JSON.stringify(ids)}.every(i => document.querySelector('.row-check[data-id="' + i + '"]'))`, 'cases par ligne (trois médias)');
  assert(await js('document.querySelector(".bulk-bar")?.hidden !== false'), 'barre visible sans sélection');
  await js(`document.querySelector('.row-check[data-id="${ids[0]}"]').click(); true`);
  await waitFor('document.querySelector(".bulk-bar:not([hidden])")?.innerText.includes("1 média sélectionné")', 'barre après une case');
  assert(await js('document.querySelector(".row-check[data-all]").indeterminate'), 'tout sélectionner : état intermédiaire');
  await js('document.querySelector(".row-check[data-all]").click(); true');
  const n = await js('document.querySelectorAll(".row-check[data-id]").length');
  await waitFor(`document.querySelector(".bulk-bar").innerText.includes("${n} médias sélectionnés")`, 'tout sélectionné');
  await js('document.querySelector(".row-check[data-all]").click(); true');
  await waitFor('document.querySelector(".bulk-bar").hidden', 'tout désélectionné');
  // Raccourcis, vraies entrées : Ctrl + clic, Maj + clic (plage dans l'ordre affiché), Ctrl + clic pour retirer,
  // Échap, Ctrl + A dans la liste, Ctrl + A dans le champ de recherche (texte seulement).
  const order = JSON.parse(await js(`JSON.stringify([...document.querySelectorAll('tr[data-asset]')].map(t => t.dataset.asset).filter(i => ${JSON.stringify(ids)}.includes(i)))`));
  const span = await js(`(() => { const all = [...document.querySelectorAll('tr[data-asset]')].map(t => t.dataset.asset);
    return all.indexOf(${JSON.stringify(order[2])}) - all.indexOf(${JSON.stringify(order[0])}) + 1; })()`);
  const cell = (id) => `tr[data-asset="${id}"] td:last-child`;
  await realClick(cell(order[0]), ['ctrl']);
  await waitFor('document.querySelector(".bulk-bar:not([hidden])")?.innerText.includes("1 média sélectionné")', 'Ctrl + clic : un média');
  assert(await js('document.querySelector(".pane, .preview-pane")?.hidden !== false'), 'Ctrl + clic a ouvert l’aperçu');
  await realClick(cell(order[2]), ['shift']);
  await waitFor(`document.querySelector(".bulk-bar").innerText.includes("${span} médias sélectionnés")`, 'Maj + clic : plage');
  assert(await js(`document.querySelector('.row-check[data-id="${order[1]}"]').checked`), 'élément du milieu hors de la plage');
  await realClick(cell(order[1]), ['ctrl']);
  await waitFor(`document.querySelector(".bulk-bar").innerText.includes("${span - 1} média")`, 'Ctrl + clic : retiré, les autres restent');
  assert(await js(`document.querySelector('.row-check[data-id="${order[0]}"]').checked && !document.querySelector('.row-check[data-id="${order[1]}"]').checked`), 'Ctrl + clic a vidé la sélection');
  await js(`document.querySelector('tr[data-asset="${order[0]}"]').focus(); true`);
  await realKey('\uE00C');                                      // Échap
  await waitFor('document.querySelector(".bulk-bar").hidden', 'Échap : sélection vidée');
  await realKey('a', ['ctrl']);
  await waitFor(`document.querySelector(".bulk-bar:not([hidden])")?.innerText.includes("${n} médias sélectionnés")`, 'Ctrl + A : tous les médias affichés');
  await realKey('\uE00C');
  await waitFor('document.querySelector(".bulk-bar").hidden', 'Échap après Ctrl + A');
  const search = await js('(() => { const i = document.querySelector("main input[type=search]"); if (!i) return null; i.focus(); return true; })()');
  if (search) {
    await realKey('a', ['ctrl']);
    await sleep(300);
    assert(await js('document.querySelector(".bulk-bar").hidden'), 'Ctrl + A dans le champ de recherche a sélectionné des médias');
  }
  // Espace sur une ligne : cochée ; puis la seconde par sa case.
  await js(`(() => { const tr = document.querySelector('tr[data-asset="${ids[0]}"]'); tr.focus(); tr.dispatchEvent(new KeyboardEvent('keydown', {key: ' ', bubbles: true})); return true; })()`);
  await js(`document.querySelector('.row-check[data-id="${ids[1]}"]').click(); true`);
  await waitFor('document.querySelector(".bulk-bar").innerText.includes("2 médias sélectionnés")', 'deux médias cochés (Espace + case)');
  await shot('16-selection-multiple-medias');
  await click('Supprimer (2)…');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Supprimer 2 médias")', 'confirmation avec le nombre');
  await click('Annuler', 'dialog button');
  await waitFor('!document.querySelector("dialog[open]")', 'annulé');
  assert(await js(`fetch('/assets/${ids[0]}', ${auth}).then(r => r.status)`) === 200, 'supprimé malgré l’annulation');
  await click('Supprimer (2)…');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation 2');
  await click('Supprimer 2 médias', 'dialog button');
  await waitFor('document.querySelector(".results")?.innerText.includes("2 médias supprimés")', 'compte-rendu');
  await waitFor(`!document.querySelector('tr[data-asset="${ids[0]}"]') && document.querySelector(".bulk-bar").hidden`, 'liste actualisée, sélection vidée');
  for (const id of ids.slice(0, 2)) assert(await js(`fetch('/assets/${id}', ${auth}).then(r => r.status)`) === 404, 'média toujours présent');
  await js(`fetch('/assets/${ids[2]}', {method: 'DELETE', ...${auth}}).then(r => r.status)`);
  // Comptes : son propre compte n'est pas sélectionnable ; suppression groupée avec confirmation saisie.
  const made = [];
  for (const u of ['lot-un', 'lot-deux', 'lot-trois']) {
    made.push(await js(`fetch('/users', {method: 'POST', ...${auth}, body: JSON.stringify({username: '${u}', password: 'mot de passe initial 9'})}).then(r => r.json()).then(u => u.id)`));
  }
  const me = await js(`fetch('/auth/me', ${auth}).then(r => r.json()).then(u => u.id)`);
  await go('#/admin/users');
  await waitFor(`document.querySelector('.row-check[data-id="${made[0]}"]')`, 'cases des comptes');
  assert(await js(`document.querySelector('.row-check[data-id="${me}"]').disabled`), 'son propre compte sélectionnable');
  await fill('#user-search', 'lot-');
  await waitFor('document.querySelectorAll("tbody tr").length === 3', 'filtre');
  // Raccourcis sur les comptes : Ctrl + clic, Maj + clic (plage), Échap, Ctrl + A (comptes affichés).
  const urows = JSON.parse(await js('JSON.stringify([...document.querySelectorAll("tbody tr[data-user]")].map(t => t.dataset.user))'));
  await realClick(`tr[data-user="${urows[0]}"] th`, ['ctrl']);
  await waitFor('document.querySelector(".bulk-bar:not([hidden])")?.innerText.includes("1 compte sélectionné")', 'Ctrl + clic : un compte');
  await realClick(`tr[data-user="${urows[2]}"] th`, ['shift']);
  await waitFor('document.querySelector(".bulk-bar").innerText.includes("3 comptes sélectionnés")', 'Maj + clic : plage de comptes');
  await realKey('\uE00C');
  await waitFor('document.querySelector(".bulk-bar").hidden', 'Échap : comptes désélectionnés');
  await js(`document.querySelector('tr[data-user="${urows[1]}"]').focus(); true`);
  await realKey('a', ['ctrl']);
  await waitFor('document.querySelector(".bulk-bar:not([hidden])")?.innerText.includes("3 comptes sélectionnés")', 'Ctrl + A : comptes affichés');
  await shot('17-selection-multiple-comptes');
  await click('Supprimer (3)…');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Supprimer définitivement 3 comptes")', 'confirmation comptes');
  await fill('dialog[open] input[type=text]', 'SUPPRIMER');
  await click('Supprimer 3 comptes', 'dialog button');
  await waitFor('document.querySelector("main").innerText.includes("3 comptes supprimés")', 'comptes supprimés');
  const left = await js(`fetch('/users', ${auth}).then(r => r.json()).then(l => l.filter(u => u.username.startsWith('lot-')).length)`);
  assert(left === 0, 'comptes toujours présents');
  // Mobile : barre d'actions en bas de l'écran, sans défilement horizontal.
  await send('browsingContext.setViewport', { context, viewport: { width: 390, height: 844 } });
  await fill('#user-search', '');
  await waitFor('document.querySelectorAll(".row-check[data-id]:not([disabled])").length >= 1', 'comptes (mobile)');
  await js('document.querySelector(".row-check[data-id]:not([disabled])").click(); true');
  await waitFor('document.querySelector(".bulk-bar:not([hidden])")', 'barre (mobile)');
  assert(await js('(() => { const r = document.querySelector(".bulk-bar").getBoundingClientRect(); return getComputedStyle(document.querySelector(".bulk-bar")).position === "fixed" && Math.abs(r.bottom - window.innerHeight) < 2; })()'), 'barre non fixée en bas sur mobile');
  assert(await js('document.documentElement.scrollWidth <= window.innerWidth'), 'défilement horizontal sur mobile');
  await shot('18-selection-multiple-mobile');
  await click('Tout désélectionner');
  await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
});
await step('MXL (bêta) : domaine par défaut appliqué, domaines et flux (navigateur et fiche), enregistrement depuis tout domaine, changement du domaine par défaut confirmé puis retour arrière', async () => {
  await go('#/mxl');
  await waitFor('document.querySelector("#h-mxl-active") && document.querySelector("#mxl-status")', 'page MXL');
  assert((await text()).includes('Bêta'), 'mention bêta');
  assert(await js('[...document.querySelectorAll("#app-sidebar a")].some(a => a.textContent.includes("MXL"))'), 'entrée de navigation MXL');
  await waitFor('document.querySelector("#mxl-status").textContent === "Appliqué"', 'domaine initial appliqué par l’ingest', 20000);
  await waitFor('document.querySelector("main").innerText.includes("Régie démo 1") && document.querySelector("main").innerText.includes("Régie démo 2")', 'domaines listés');
  // Voir les flux d'un domaine
  await js(`[...document.querySelectorAll("#h-mxl-domains ~ * tr")].find(r => r.innerText.includes("Régie démo 2")).querySelector("button").click(); true`);
  await waitFor('document.querySelector("#h-mxl-flows")?.textContent.includes("Régie démo 2") && document.querySelector("main").innerText.includes("Son 2")', 'flux du domaine');
  // Navigateur des flux : liste groupée, recherche (casse et accents ignorés) ; fiche : état, signal, aucun débit pour
  // un flux sans écrivain, aperçu indisponible expliqué, enregistrement impossible sur un flux sans écrivain.
  assert(await js('document.querySelectorAll("#mxl-flow-list button.mxl-flow").length >= 2'), 'liste des flux');
  await fill('#mxl-flow-q', 'camera 2');
  await waitFor('[...document.querySelectorAll("#mxl-flow-list button.mxl-flow")].every(b => b.innerText.includes("Caméra 2"))', 'recherche de flux');
  await js(`[...document.querySelectorAll("#mxl-flow-list button.mxl-flow")].find(b => b.innerText.includes("Caméra 2")).click(); true`);
  await waitFor('document.querySelector("#h-mxl-flow")?.textContent.includes("Caméra 2") && document.querySelector("#mxl-flow-state")', 'fiche du flux');
  await fill('#mxl-flow-q', '');
  assert((await js('document.querySelector("#mxl-flow-state").textContent')) === 'Arrêté', 'état du flux sans écrivain');
  assert((await js('document.querySelector("#mxl-rate").innerText')).includes('—'), 'aucun débit pour un flux sans écrivain');
  assert(await js('document.querySelector("#h-mxl-signal")?.textContent === "Signal" && document.querySelector("#h-mxl-ident")?.textContent === "Identité"'), 'sections de la fiche');
  // Lecture en direct : pas proposée sans écrivain (rien de simulé) ; plus d'aperçu image.
  assert(await js('!document.querySelector("#mxl-watch") && document.querySelector("main").innerText.includes("rien à regarder")'), 'lecture proposée sur un flux sans écrivain');
  assert(!(await text()).includes('Aperçu image'), 'ancien aperçu image encore présent');
  assert(await js('document.querySelector("#mxl-rec-start")?.disabled === true'), 'enregistrement proposé sur un flux sans écrivain');
  // Destination du fichier : stockage objet par défaut, stockage réseau SMB/NFS proposé comme pour l'ingest SRT
  assert(await js('(s => s && s.value === "" && s.options[0].textContent === "Stockage objet de Theia" && document.querySelector("#mxl-rec-subdir").closest(".field").hidden)(document.querySelector("#mxl-rec-storage"))'), 'choix de la destination (défaut : stockage objet)');
  if (await js('document.querySelector("#mxl-rec-storage").options.length > 1')) {
    await js('(s => { s.value = s.options[1].value; s.dispatchEvent(new Event("change")); })(document.querySelector("#mxl-rec-storage")); true');
    assert(await js('!document.querySelector("#mxl-rec-subdir").closest(".field").hidden'), 'sous-dossier proposé pour un stockage réseau');
  }
  // Domaine autre que le domaine par défaut : enregistrable depuis ce domaine (indiqué), aucun basculement demandé.
  assert((await js('document.querySelector("#mxl-rec-domain")?.innerText || ""')).includes('Flux arrêté') || (await js('document.querySelector("#mxl-rec-domain").innerText')).includes('Régie démo 2'), 'domaine de l’enregistrement');
  assert(await js('!document.querySelector("#mxl-not-used") && !document.querySelector("#mxl-rec-why")'), 'ancien refus d’enregistrer encore présent');
  await shot('24-mxl-fiche-flux');
  // Changement : choix, validation, confirmation, étapes, appliqué
  await js('document.querySelector("#mxl-change").click(); true');
  await waitFor('document.querySelector("#mxl-change-form")', 'formulaire de changement');
  await fill('#mxl-domain-input', '../etc');
  await js('document.querySelector("#mxl-change-form").requestSubmit(); true');
  await waitFor('document.querySelector("#mxl-domain-input[aria-invalid=true]")', 'saisie refusée (hors de la racine)');
  await fill('#mxl-domain-input', '');
  await js('document.querySelector("#mxl-t-regie_2").click(); true');
  await js('document.querySelector("#mxl-change-form").requestSubmit(); true');
  await waitFor('document.querySelector("dialog[open]")?.innerText.includes("Régie démo 2") && document.querySelector("dialog[open]").innerText.includes("enregistrements en cours")', 'confirmation avec les conséquences');
  await shot('22-mxl-confirmation');
  await click('Changer le domaine par défaut', 'dialog button');
  // Étapes affichées pendant le changement ; s'il est appliqué en moins d'un cycle d'actualisation, elles sont déjà
  // remplacées par le message final (vérifié juste après).
  await waitFor('document.querySelector("#mxl-steps") || document.querySelector("main").innerText.includes("appliqué par le service d’ingest")', 'étapes affichées');
  await waitFor('document.querySelector("main").innerText.includes("appliqué par le service d’ingest") && document.querySelector("#mxl-status")?.textContent === "Appliqué"', 'nouveau domaine appliqué', 30000);
  assert((await js('document.querySelector("#mxl-applied").innerText')).includes('Régie démo 2'), 'domaine utilisé affiché');
  await shot('23-mxl-applique');
  await js('document.querySelector("#mxl-revert").click(); true');
  await waitFor('document.querySelector("dialog[open]")', 'confirmation du retour');
  await click('Revenir', 'dialog button');
  await waitFor('document.querySelector("#mxl-status")?.textContent === "Appliqué" && !document.querySelector("#mxl-applied").innerText.includes("Régie démo 2")', 'retour au domaine précédent appliqué', 30000);
});
await step('Annuaire AD/LDAP : page, erreurs de saisie et de connexion expliquées ; avec un vrai OpenLDAP : test, enregistrement, synchronisation manuelle, compte de l’annuaire connecté', async () => {
  const auth = '{headers: {Authorization: "Bearer " + sessionStorage.getItem("mam.session"), "Content-Type": "application/json"}}';
  await go('#/admin/directory');
  await waitFor('document.querySelector("#ldap-host") && document.querySelector("#h-ldap-status")', 'page Annuaire');
  assert((await text()).includes('Désactivée'), 'état initial');
  assert(await js('document.querySelector("#ldap-interval").value === "1440"'), 'fréquence par défaut : une fois par jour');
  assert(await js('document.querySelector("#ldap-missing-flag").checked'), 'règle par défaut : signaler');
  // Nouvelle configuration : rien de prérempli qui pourrait être appliqué par erreur ; type d'annuaire à choisir ;
  // étapes du paramétrage affichées ; champs obligatoires marqués.
  assert(await js('document.querySelector("#ldap-filter").value === "" && document.querySelector("#ldap-attr-id").value === "" && document.querySelector("#ldap-port").value === ""'), 'valeurs préremplies');
  assert(await js('document.querySelector("#ldap-preset").value === ""'), 'type d’annuaire choisi d’avance');
  assert(await js('document.querySelectorAll("#ldap-steps li").length === 5 && !document.querySelector("#ldap-steps li.ok")'), 'étapes du paramétrage');
  assert(await js('document.querySelector("label[for=ldap-host] .req") && document.querySelector("label[for=ldap-base] .req")'), 'champs obligatoires marqués');
  assert(await js('document.querySelector("#ldap-sync-now").disabled'), 'synchronisation proposée alors que désactivée');
  assert(await js('[...document.querySelectorAll("#app-sidebar a")].some(a => a.textContent.includes("Annuaire AD/LDAP"))'), 'entrée de navigation');
  // Saisie invalide : erreurs sur les champs, rien n'est envoyé.
  await fill('#ldap-host', 'ldaps://dc1');
  await fill('#ldap-base', 'pas-un-dn');
  await js('document.querySelector("#ldap-host").closest("form").requestSubmit(); true');
  await waitFor('document.querySelector("#ldap-host[aria-invalid=true]") && document.querySelector("#ldap-base[aria-invalid=true]")', 'erreurs de saisie');
  assert((await text()).includes('sans « ldaps:// » ni port'), 'message du champ adresse');
  // Serveur injoignable : étape « Connexion » en échec, expliquée.
  await fill('#ldap-host', '127.0.0.1');
  await js(`(() => { const p = document.querySelector('#ldap-port'); p.value = '1'; return true; })()`);
  await fill('#ldap-base', 'DC=exemple,DC=local');
  await fill('#ldap-bind', 'svc@exemple.local');
  await fill('#ldap-password', 'mot-de-passe-essai');
  await js('(() => { const s = document.querySelector("#ldap-preset"); s.value = "ad"; s.dispatchEvent(new Event("change", {bubbles: true})); return true; })()');
  assert(await js('document.querySelector("#ldap-attr-id").value === "objectGUID"'), 'type Active Directory : attributs conseillés');
  await js('document.querySelector("#ldap-test").click(); true');
  await waitFor('document.querySelector("#ldap-test-result")?.innerText.includes("La connexion a échoué") && document.querySelector("#ldap-test-result").innerText.includes("refusée")', 'connexion refusée expliquée', 30000);
  assert((await js('document.querySelector("#ldap-test-advice")?.innerText || ""')).includes('pare-feu'), 'conseil après l’échec');
  await shot('19-annuaire-erreur');
  const file = process.env.MAM_E2E_LDAP_JSON;
  if (!file || !existsSync(file)) { console.log('  (annuaire OpenLDAP réel absent : parcours de synchronisation ignoré)'); return; }
  const L = JSON.parse(readFileSync(file, 'utf8'));
  const gid = await js(`fetch('/groups', {method: 'POST', ...${auth}, body: JSON.stringify({name: 'Régie annuaire'})}).then(r => r.json()).then(g => g.id)`);
  await go('#/admin/users');                       // recharge la page Annuaire avec le nouveau groupe
  await go('#/admin/directory');
  await waitFor('document.querySelector("#ldap-preset")', 'page Annuaire (rechargée)');
  await js('(() => { const s = document.querySelector("#ldap-preset"); s.value = "openldap"; s.dispatchEvent(new Event("change", {bubbles: true})); return true; })()');
  await js('document.querySelector("#ldap-enc-starttls").click(); true');
  await fill('#ldap-host', 'localhost');
  await js(`(() => { document.querySelector('#ldap-port').value = '${L.plain}'; const ca = document.querySelector('#ldap-ca'); ca.value = ${JSON.stringify(L.ca)}; return true; })()`);
  await fill('#ldap-base', 'ou=people,dc=example,dc=org');
  await fill('#ldap-bind', 'cn=readonly,dc=example,dc=org');
  await fill('#ldap-password', L.bind_password);
  await js('document.querySelector("#ldap-add-map").click(); true');
  await fill('#map-dn-0', 'cn=regie,ou=groups,dc=example,dc=org');
  await js(`(() => { const s = document.querySelector('#map-group-0'); s.value = ${JSON.stringify(gid)}; s.dispatchEvent(new Event('change')); return true; })()`);
  await js('document.querySelector("#ldap-test").click(); true');
  await waitFor('document.querySelector("#ldap-test-result")?.innerText.includes("Connexion réussie") && document.querySelector("#ldap-test-result").innerText.includes("alice")', 'test réussi (StartTLS, certificat vérifié)', 30000);
  await shot('20-annuaire-test-ok');
  await js('document.querySelector("#ldap-enabled").click(); true');
  await js('document.querySelector("#ldap-host").closest("form").requestSubmit(); true');
  await waitFor('document.querySelector("main").innerText.includes("Configuration enregistrée.") && document.querySelector("#ldap-next")?.innerText.includes("première démarre")', 'configuration enregistrée, suite indiquée');
  assert(await js('document.querySelectorAll("#ldap-steps li.ok").length === 5'), 'toutes les étapes faites (test réussi, activée)');
  assert(await js(`document.querySelector('#ldap-password').value === '' && !document.body.innerText.includes(${JSON.stringify(L.bind_password)})`), 'mot de passe réaffiché');
  await waitFor('!document.querySelector("#ldap-sync-now").disabled || document.querySelector("main").innerText.includes("Réussie") || document.querySelector("main").innerText.includes("Terminée avec des erreurs")', 'synchronisation possible');
  if (!(await js('document.querySelector("#ldap-sync-now").disabled'))) await js('document.querySelector("#ldap-sync-now").click(); true');
  // alice, bob et « admin » (l'administrateur local de cette démonstration s'appelle admin@demo.local : pas de conflit).
  await waitFor('document.querySelector("#ldap-last-summary")?.innerText.includes("3 comptes créés") && document.querySelector("main").innerText.includes("Réussie")', 'synchronisation exécutée : 3 comptes créés', 60000);
  await shot('21-annuaire-synchronise');
  await go('#/admin/users');
  await fill('#user-search', 'alice');
  await waitFor('[...document.querySelectorAll("tbody tr")].some(r => r.innerText.includes("alice") && r.innerText.includes("Annuaire") && r.innerText.includes("Régie annuaire"))', 'compte de l’annuaire et groupe associé');
  await click('Se déconnecter');
  await login('alice', L.alice_password);
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'connexion avec le mot de passe de l’annuaire');
  await click('Se déconnecter');
  await login('admin@demo.local');
  await waitFor('document.querySelector("h1")?.textContent === "Accueil"', 'retour admin');
  // Remise à l'état désactivé (étapes suivantes indépendantes de l'annuaire).
  await js(`(async () => { const st = await fetch('/admin/ldap', ${auth}).then(r => r.json());
    return fetch('/admin/ldap', {method: 'PUT', ...${auth}, body: JSON.stringify({...st.config, enabled: false})}).then(r => r.status); })()`);
});
await step('Langue : anglais choisi dans Mon compte, pages traduites, retour au français', async () => {
  await go('#/account');
  await waitFor('document.querySelector("#ui-language")', 'choix de la langue');
  await js(`(() => { const s = document.querySelector('#ui-language'); s.value = 'en'; s.dispatchEvent(new Event('change')); return true; })()`);
  await sleep(1000);
  await waitFor('document.documentElement.lang === "en" && document.querySelector("h1")?.textContent === "My account"', 'page rechargée en anglais');
  assert(await js('document.querySelector("#ui-language option[value=fr]").textContent === "Français"'), 'nom de langue traduit à tort');
  await shot('17-anglais-mon-compte');
  const nav = await navLabels();
  assert(nav.includes('Media') && nav.includes('Jobs') && !nav.includes('Médias'), `navigation non traduite : ${nav}`);
  // Textes encore en français sur chaque page (hors données de démonstration connues : titres, dossiers, noms).
  const DATA = /“reu”|À trier|Rushes caméra|rédaction|Rédaction|_title :|Réunion|Actualités|Régie|réseau|équipe|Démo|démo|Plateau|Reportage|Caméra|Son 2|Mire|Médias$|clip|Interview|Archives/;
  const residue = {};
  for (const hash of ['#/', '#/library', '#/upload', '#/jobs', '#/ingest', '#/mxl', '#/storages', '#/activity', '#/account',
    '#/folders', '#/admin/folders', '#/admin/users', '#/admin/groups', '#/admin/directory', '#/admin/settings']) {
    await go(hash);
    await sleep(1500);
    const found = JSON.parse(await js(`(() => { const out = new Set(); const fr = /[éèêàùçâîôû«»]|\\b(le|la|les|des|du|une|aucun|aucune|est|pas|et|dans|sur|pour|voir|administrateur|raccourcis|lecture|modifier|supprimer|enregistrer|consulter|recherche|groupe|compte|erreur|aucun)\\b/i;
      const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let n = w.nextNode(); n; n = w.nextNode()) { const t = n.nodeValue.trim(); const el = n.parentElement;
        if (!t || !el || el.closest('[translate="no"],script,style,textarea,code,pre') || (!el.offsetParent && el.tagName !== 'OPTION')) continue;
        if (fr.test(t)) out.add(t.slice(0, 120)); }
      for (const el of document.querySelectorAll('[title],[aria-label],[placeholder]')) for (const a of ['title', 'aria-label', 'placeholder']) {
        const v = el.getAttribute(a); if (v && fr.test(v)) out.add('@' + a + ' ' + v.slice(0, 120)); }
      return JSON.stringify([...out]); })()`)).filter((t) => !DATA.test(t));
    if (found.length) residue[hash] = found;
  }
  writeFileSync(`${OUT}/i18n-residue.json`, JSON.stringify(residue, null, 1));
  const count = Object.values(residue).flat().length;
  console.log(`Textes restés en français (anglais) : ${count}`);
  await js("localStorage.setItem('mam.lang', 'fr'); location.reload(); true");
  await sleep(1000);
  await waitFor('document.documentElement.lang === "fr" && document.querySelector("h1")', 'retour au français');
  assert(count === 0, `${count} texte(s) restés en français : ${JSON.stringify(residue).slice(0, 600)}`);
});
await step('Mobile (390 px) : menu repliable accessible', async () => {
  await send('browsingContext.setViewport', { context, viewport: { width: 390, height: 844 } });
  await go('#/');
  await waitFor('document.querySelector(".nav-toggle")', 'menu');
  assert(await js('getComputedStyle(document.querySelector("#nav-list")).display === "none"'), 'menu non replié');
  await shot('14-mobile-menu-ferme');
  await click('Menu');
  assert(await js('document.querySelector(".nav-toggle").getAttribute("aria-expanded") === "true"'), 'aria-expanded');
  assert(await js('document.documentElement.scrollWidth <= window.innerWidth'), 'défilement horizontal');
  await shot('15-mobile-menu-ouvert');
  await send('browsingContext.setViewport', { context, viewport: { width: 1280, height: 900 } });
});
await step('Serveur injoignable → état « hors ligne » avec action de reprise', async () => {
  process.kill(Number(process.argv[5]));  // arrêt du serveur de démonstration
  await sleep(800);
  await go('#/library?q=reseau');
  await waitFor('document.querySelector("main").innerText.includes("Connexion au serveur impossible")', 'état hors ligne');
  assert(await has('Réessayer'), 'action de reprise');
  await shot('16-serveur-injoignable');
});

const csp = consoleErrors.filter((e) => /Content-Security-Policy|CSP/i.test(e));
results.push([consoleErrors.filter((e) => !/NetworkError|Failed to fetch|fetch/i.test(e)).length ? 'KO' : 'OK',
  `Console sans erreur JavaScript (${consoleErrors.length} message(s) réseau attendus, ${csp.length} violation(s) CSP)`]);
for (const [s, n] of results) console.log(`${s}  ${n}`);
if (consoleErrors.length) console.log('Console :', consoleErrors.slice(0, 8).join('\n  '));
await send('session.end').catch(() => {});
process.exit(results.some(([s]) => s === 'KO') ? 1 : 0);
