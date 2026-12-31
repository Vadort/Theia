"use strict";
const $ = (id) => document.getElementById(id);
const ACTIVE = ["queued", "running", "pending", "waiting"];
let state = null, source = null, askedSettings = false;

function el(tag, text, cls) {                  // toujours textContent : un nom de carte ne peut pas injecter de HTML
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

function size(n) {
  const units = ["o", "Ko", "Mo", "Go", "To"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return n.toLocaleString("fr", { maximumFractionDigits: i > 2 ? 1 : 0 }) + " " + units[i];
}
const count = (n, one, many) => `${n} ${n > 1 ? many : one}`;

async function api(path, body) {
  const options = body === undefined ? {} : { method: "POST", body: JSON.stringify(body),
    headers: { "Content-Type": "application/json", "X-Theia-Ingest": "1" } };
  const answer = await fetch(path, options);
  const data = await answer.json();
  if (!answer.ok) throw Object.assign(new Error(data.error || "erreur"), data);
  return data;
}

function button(text, action) {
  const b = el("button", text);
  b.type = "button";
  b.onclick = action;
  return b;
}

function replaceIfChanged(list, items, key) {  // la liste n'est refaite que si elle change : le focus clavier est gardé
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(...items());
}

function drawVolumes() {
  replaceIfChanged($("volumes"), () => state.volumes.length ? state.volumes.map((v) => {
    const li = el("li"), text = el("div");
    text.append(el("strong", v.name), el("div", `${v.kind || "Type non reconnu"} · ${v.path}`, "soft path"));
    li.append(text, button("Décharger…", () => choose(v.path, v.name)));
    return li;
  }) : [el("li", "Aucune carte branchée. Insérez une carte : elle apparaîtra ici.", "soft")], JSON.stringify(state.volumes));
}

function step(label, done, total, text, cls) {
  const row = el("div", null, "step"), bar = el("progress");
  bar.max = total || 1;
  bar.value = total ? done : 1;
  bar.setAttribute("aria-label", label);
  row.append(el("span", label), bar, el("span", text, cls));
  return row;
}

function copyText(j) {
  if (j.copy_state === "done") return ["Vérifiée, carte libérée", "good"];
  if (j.copy_state === "queued") return ["En attente"];
  if (j.copy_state === "cancelled") return ["Annulée"];
  if (j.copy_state === "failed") return ["Arrêtée", "error"];
  return [`${j.live && j.live.phase === "verify" ? "Vérification" : "Copie"} ${j.files_copied + 1 > j.files ? j.files : j.files_copied + 1}/${j.files}`];
}

function uploadText(j) {
  if (j.upload_state === "done") return [`${count(j.medias_sent, "média", "médias")} dans Theia`, "good"];
  if (j.upload_state === "waiting") return [`Nouvel essai dans ${Math.max(0, Math.ceil(j.next_try - Date.now() / 1000))} s`];
  if (j.upload_state === "pending") return [j.copy_state === "done" ? "En attente" : "Après la copie"];
  if (j.upload_state === "cancelled") return ["Annulé"];
  if (j.upload_state === "failed") return [`Arrêté, ${j.medias_sent}/${j.medias}`, "error"];
  return [`${j.medias_sent}/${j.medias} · ${size(j.sent)} sur ${size(j.upload_size)}`];
}

async function act(id, action, box) {
  try { await api(`/api/jobs/${id}/${action}`, {}); await refresh(); } catch (e) { box.textContent = e.message; }
}

async function details(j, box) {
  if (box.childNodes.length) return box.replaceChildren();
  try {
    const job = await api(`/api/jobs/${j.id}`);
    const bad = job.files.filter((f) => f.error);
    box.append(...job.targets.map((t) => el("div", `Copie : ${t} / ${job.folder}`, "soft path")));
    box.append(...bad.map((f) => el("div", `${f.path} : ${f.error}`, "error")));
    box.append(...job.files.filter((f) => f.asset_code).map((f) => el("div", `${f.asset_code} · ${f.path}`, "path")));
  } catch (e) { box.append(el("div", e.message, "error")); }
}

const jobNodes = new Map();
function drawJobs() {
  const list = $("jobs");
  if (!state.jobs.length) return replaceIfChanged(list, () => [el("li", "Aucun déchargement pour l'instant.", "soft")], "none");
  if (list.dataset.key === "none") { list.replaceChildren(); list.dataset.key = ""; }
  for (const [i, j] of state.jobs.entries()) {
    let node = jobNodes.get(j.id);
    if (!node) {
      node = { li: el("li"), top: el("div", null, "job-top"), steps: el("div"), error: el("p", "", "error"), actions: el("div", null, "row"), more: el("div") };
      node.top.append(el("strong", j.name), el("span", `${j.kind || "Dossier"} · ${count(j.files, "fichier", "fichiers")} · ${size(j.size)}`, "soft"));
      node.li.append(node.top, node.steps, node.error, node.actions, node.more);
      jobNodes.set(j.id, node);
    }
    const copies = j.targets.length + 1, live = j.live ? j.live.bytes : 0;
    node.steps.replaceChildren(step("Copie", j.copied * copies + live, j.size * copies, ...copyText(j)));
    if (j.upload_state !== "none") node.steps.append(step("Theia", j.sent, j.upload_size, ...uploadText(j)));
    if (node.error.textContent !== (j.error || "")) node.error.textContent = j.error || "";
    const running = ["queued", "running"].includes(j.copy_state) || (j.copy_state === "done" && ACTIVE.includes(j.upload_state));
    const stopped = ["failed", "cancelled"].includes(j.copy_state) || (j.copy_state === "done" && ["failed", "cancelled", "waiting"].includes(j.upload_state));
    const more = state.theia && j.copy_state === "done" && j.sendable > j.medias;
    replaceIfChanged(node.actions, () => [
      ...(stopped ? [button("Reprendre", () => act(j.id, "retry", node.error))] : []),
      ...(running ? [button("Annuler", () => act(j.id, "cancel", node.error))] : []),
      ...(more ? [button("Envoyer des clips…", () => sendMore(j, node.error))] : []),
      button("Détails", () => details(j, node.more))], `${running}${stopped}${more}`);
    if (list.children[i] !== node.li) list.insertBefore(node.li, list.children[i] || null);
  }
}

let clips = null, sendTo = null;              // carte affichée ; sendTo : déchargement déjà copié auquel on ajoute des clips

const picked = () => clips ? clips.clips.filter((_, i) => $(`clip-${i}`).checked) : [];

function drawChoice() {
  const list = picked(), total = list.reduce((n, c) => n + c.size, 0), what = `${count(list.length, "clip", "clips")} (${size(total)})`;
  $("theia-fields").hidden = !list.length || sendTo !== null;
  $("job-submit").textContent = sendTo !== null ? `Envoyer ${list.length ? what : "…"}` : list.length ? `Copier et envoyer ${what}` : "Copier sans envoyer";
  $("job-submit").disabled = sendTo !== null && !list.length;
}

function stopPlayer() {
  $("video").removeAttribute("src");
  $("video").load();
  $("player").hidden = true;
}

function play(i) {
  const clip = clips.clips[i], video = $("video"), url = (mode) => `/media/${clips.id}/${i}/${mode}`;
  // Du plus léger au plus lourd : proxy de la caméra ou fichier lisible, puis conversion si FFmpeg est là.
  const ways = [...(clip.direct ? ["direct"] : []), ...(clip.proxy && /\.(mp4|mov|m4v)$/i.test(clip.path) ? ["original"] : []), ...(clips.convert ? ["convert"] : [])];
  for (const li of $("clips").children) li.classList.toggle("current", li === $("clips").children[i]);
  $("player").hidden = false;
  $("player-error").textContent = "";
  const next = () => {
    const mode = ways.shift();
    if (!mode) {
      video.removeAttribute("src");
      $("player-error").textContent = "Ce navigateur ne lit pas ce format. Avec FFmpeg installé sur ce poste, l'aperçu fonctionnera.";
      return;
    }
    $("playing").textContent = clip.path + (mode === "direct" && clip.proxy ? " (proxy de la caméra)" : mode === "convert" ? " (aperçu converti)" : "");
    video.onerror = next;
    // HEVC et autres : certains navigateurs jouent le son sans image, et sans erreur.
    video.onloadeddata = () => { if (!video.videoWidth && !/\.(wav|bwf|aiff?)$/i.test(clip.path)) next(); };
    video.src = url(mode);
    video.play().catch(() => {});
  };
  next();
}

function drawPicker(data) {
  clips = data;
  stopPlayer();
  $("picker").hidden = !state.theia || !data.clips.length;
  $("clips").replaceChildren(...data.clips.map((c, i) => {
    const li = el("li"), box = el("input"), label = el("label", c.path.split("/").pop()), view = button("Voir", () => play(i));
    box.type = "checkbox";
    box.id = label.htmlFor = `clip-${i}`;
    box.onchange = drawChoice;
    label.title = c.path;
    view.setAttribute("aria-label", `Voir ${c.path}`);
    li.append(box, label, el("span", size(c.size), "soft"), view);
    return li;
  }));
}

function openPanel(title, summary, name) {
  $("job").reset();
  $("job-error").textContent = $("scan-error").textContent = "";
  $("force-line").hidden = true;
  $("new-title").textContent = title;
  $("card").textContent = summary;
  $("name-line").hidden = sendTo !== null;
  $("name").required = sendTo === null;
  $("name").value = name || "";
  drawChoice();
  $("new").hidden = false;
  $("new").scrollIntoView({ block: "start" });
}

async function choose(path, name) {
  $("scan-error").textContent = "";
  try {
    const card = await api(`/api/scan?path=${encodeURIComponent(path)}`);
    source = path;
    sendTo = null;
    drawPicker(card);
    openPanel("Nouveau déchargement", `${card.kind || "Dossier"} · ${count(card.files, "fichier", "fichiers")}, ${size(card.size)}, dont ${count(card.clips.length, "clip", "clips")}` +
      (card.skipped.length ? `. Non copiés (liens ou fichiers spéciaux) : ${card.skipped.join(", ")}` : ""), name);
    if (state.theia) folders();
  } catch (e) { $("scan-error").textContent = e.message; }
}

async function sendMore(j, box) {
  try {
    const data = await api(`/api/jobs/${j.id}/clips`);
    sendTo = j.id;
    drawPicker(data);
    openPanel(`Envoyer des clips : ${j.name}`, "Depuis les copies vérifiées, la carte n'est pas nécessaire.");
  } catch (e) { box.textContent = e.message; }
}

function closePanel() {
  stopPlayer();
  $("new").hidden = true;
}

function canDescribe() {                       // champs désactivés plutôt qu'un refus après l'envoi
  const option = $("folder").selectedOptions[0], refused = Boolean(option && option.dataset.describe === "");
  $("fiche").disabled = refused;
  $("no-describe").hidden = !refused;
}
$("folder").onchange = canDescribe;

async function folders() {
  const select = $("folder"), before = localStorage.getItem("folder"), first = new Option("INGEST (par défaut)", "");
  $("folder-error").textContent = "";
  select.replaceChildren(first);
  canDescribe();
  try {
    const list = await api("/api/folders");
    // INGEST hérite des droits de « Médias » tant qu'il n'existe pas.
    const home = list.find((f) => /^(médias \/ )?ingest$/i.test(f.path)) || list.find((f) => f.path === "Médias");
    if (home) first.dataset.describe = home.describe ? "1" : "";
    for (const f of list) {
      const option = new Option(f.path, f.id, false, f.id === before);
      option.dataset.describe = f.describe ? "1" : "";
      select.add(option);
    }
    canDescribe();
  } catch (e) { $("folder-error").textContent = `${e.message}. L'envoi partira dans INGEST dès que Theia répondra.`; }
}

$("manual").onsubmit = (e) => { e.preventDefault(); const p = $("path").value.trim(); choose(p, p.split(/[\\/]/).filter(Boolean).pop()); };
$("job-close").onclick = closePanel;
$("job").onsubmit = async (e) => {
  e.preventDefault();
  const submit = e.submitter;
  if (submit) submit.disabled = true;
  $("job-error").textContent = "";
  try {
    const chosen = picked().map((c) => c.path);
    if (sendTo !== null) {
      await api(`/api/jobs/${sendTo}/send`, { clips: chosen });
      closePanel();
      return await refresh();
    }
    const folder = $("folder").value;
    await api("/api/jobs", { source, name: $("name").value, theia_folder: folder || null, clips: chosen, force: $("force").checked,
      metadata: $("fiche").disabled ? {} : { "Journaliste": $("reporter").value, "Caméra": $("camera").value, "Description": $("note").value } });
    if (chosen.length) localStorage.setItem("folder", folder);
    closePanel();
    await refresh();
  } catch (err) {
    $("job-error").textContent = err.message;
    $("force-line").hidden = !err.duplicate;
  } finally { if (submit) submit.disabled = false; }
};

let connectedTo = "", changing = false;
function showSignIn(change) {
  if (change !== undefined) changing = change;
  const url = $("url").value.trim().replace(/\/+$/, ""), connected = Boolean(url) && url === connectedTo && !changing;
  $("account").hidden = !connected;
  $("sign-in").hidden = !url || connected;
  $("clear-text").hidden = !/^http:\/\/(?!localhost\b|127\.0\.0\.1\b)./i.test(url) || connected;
  if (change) $("user").focus();
}
$("url").oninput = () => showSignIn();

async function openSettings() {
  const s = await api("/api/settings");
  $("dests").value = s.destinations.join("\n");
  $("url").value = s.theia_url;
  for (const id of ["user", "password", "code", "token"]) $(id).value = "";
  $("code-line").hidden = true;
  $("with-token").open = false;
  $("account").replaceChildren(`Connecté à Theia : ${s.account || "compte inconnu"} `, button("Changer de compte", () => showSignIn(true)));
  connectedTo = s.theia_url;
  showSignIn(false);
  $("settings-error").textContent = "";
  $("settings-close").hidden = Boolean(state.setup);
  $("settings").hidden = false;
  $("dests").focus();
}
$("open-settings").onclick = openSettings;
$("settings-close").onclick = () => { $("settings").hidden = true; };
$("settings-form").onsubmit = async (e) => {
  e.preventDefault();
  const submit = e.submitter;
  if (submit) submit.disabled = true;
  $("settings-error").textContent = "";
  try {
    const signIn = !$("sign-in").hidden, withToken = $("with-token").open;
    await api("/api/settings", { destinations: $("dests").value.split("\n"), theia_url: $("url").value,
      ...(signIn && withToken ? { theia_token: $("token").value } : {}),
      ...(signIn && !withToken ? { username: $("user").value, password: $("password").value, code: $("code").value } : {}) });
    $("password").value = $("token").value = $("code").value = "";
    $("settings").hidden = true;
    await refresh();
  } catch (err) {
    $("settings-error").textContent = err.message;
    if (err.code_needed) { $("code-line").hidden = false; $("code").focus(); }
  } finally { if (submit) submit.disabled = false; }
};

async function refresh() {
  state = await api("/api/state");
  $("offline").hidden = true;
  $("refused").hidden = !state.refused;
  $("work").hidden = $("open-settings").hidden = Boolean(state.setup);
  if (state.setup) {
    $("where").textContent = "Premier réglage";
    if (!askedSettings) { askedSettings = true; await openSettings(); }
    return;
  }
  $("where").textContent = `Copie vers ${state.destinations.join(" et ")}`;
  drawVolumes();
  drawJobs();
}

async function loop() {
  try { await refresh(); } catch (e) { $("offline").hidden = false; }
  setTimeout(loop, 1000);
}
loop();
