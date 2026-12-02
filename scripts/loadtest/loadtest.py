"""Scénario du test de charge (lancé par scripts/loadtest/run.sh contre la pile jetable « mamload », jamais ailleurs).

- Comptes de test : un administrateur (configuration initiale de la base vide) et 10 opérateurs « loadtest-op-NN »
  avec le niveau « Modification » sur un dossier « LOADTEST » ; mots de passe générés par run.sh (variables
  d'environnement), jamais écrits dans les résultats.
- 20 médias de test générés par FFmpeg (mire + son, 30 s, 1280×720, ~7 Mo), titres « LOADTEST … », déposés au fil de
  la montée en charge : indexation, vignette et proxy pendant la charge.
- 2 sources SRT de test (ports 19000+) alimentées par FFmpeg (mire 1280×720 25 i/s, 3 Mbit/s, chiffrées) pendant la
  montée et le palier, puis arrêtées : finalisation, indexation et proxy (réutilisation du proxy en direct) suivies.
- 50 utilisateurs virtuels : connexion, puis actions représentatives avec un temps de réflexion de 1 à 3 s
  (liste, recherche, filtres, fiche, métadonnées, lecture : vignette et premiers Mo du proxy, dossiers, jobs, ingest).
  Démarrage étalé (montée), palier, arrêt étalé. Aucune action destructrice.
Résultats : actions.csv (une ligne par action), media.csv, ingest.csv, summary.json, summary.md."""
import argparse
import csv
import http.client
import json
import os
import random
import secrets
import statistics
import subprocess
import threading
import time
import urllib.parse
import uuid

P = argparse.ArgumentParser()
P.add_argument("--base", required=True)
P.add_argument("--out", required=True)
P.add_argument("--users", type=int, default=50)
P.add_argument("--media", type=int, default=20)
P.add_argument("--ingests", type=int, default=2)
P.add_argument("--ramp", type=int, default=120)
P.add_argument("--steady", type=int, default=360)
P.add_argument("--down", type=int, default=60)
P.add_argument("--ingest-port", type=int, default=19000)
P.add_argument("--ingest-ports", default="", help="ports SRT à utiliser (ex. 9002,9003) ; défaut : ingest-port, +1…")
P.add_argument("--srt-host", default="127.0.0.1", help="adresse des sources SRT (le serveur testé)")
P.add_argument("--preset", default="", help="comptes et dossier déjà préparés (JSON) : pas de configuration initiale")
P.add_argument("--allow-host", default="127.0.0.1", help="seule cible autorisée (refus pour toute autre adresse)")
A = P.parse_args()
assert urllib.parse.urlsplit(A.base).hostname == A.allow_host, f"cible {A.base} non autorisée (seule : {A.allow_host})"
HOST, PORT = urllib.parse.urlsplit(A.base).hostname, urllib.parse.urlsplit(A.base).port
ADMIN_PW, OP_PW = os.environ["LOADTEST_ADMIN_PW"], os.environ["LOADTEST_OP_PW"]
STOP, WORK = os.environ["LOADTEST_STOP"], os.environ["LOADTEST_WORK"]
OPS = 10
WORDS = ["Journal 13h", "Reportage plateau", "Météo régionale", "Interview maire", "Sport résultats"]
SEARCHES = ["jour", "repor", "météo", "inter", "sport rés", "LOADTEST", "plateau"]


def stopped() -> bool:
    return os.path.exists(STOP)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Client:
    """Connexion HTTP persistante (comme un navigateur) ; reconnexion automatique."""

    def __init__(self):
        self.conn = None
        self.token = None

    def request(self, method, path, body=None, headers=None, raw=False, timeout=30):
        h = dict(headers or {})
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        data = body
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        for attempt in (1, 2):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
                self.conn.request(method, path, body=data, headers=h)
                r = self.conn.getresponse()
                payload = r.read()
                return r.status, payload
            except (http.client.HTTPException, OSError):
                self.conn = None
                if attempt == 2:
                    raise

    def json(self, method, path, body=None):
        status, payload = self.request(method, path, body)
        try:
            return status, json.loads(payload) if payload else None
        except ValueError:
            return status, None

    def login(self, username, password):
        st, j = self.json("POST", "/auth/login", {"username": username, "password": password})
        if st != 200:
            raise RuntimeError(f"connexion de {username} refusée : {st}")
        self.token = j["access_token"]
        return j


# --- Comptes et dossier de test ----------------------------------------------------------------------------------
admin = Client()
CREATED = {"assets": [], "sources": [], "recordings": [], "recording_assets": []}   # pour le nettoyage (prod.sh)


def save_created():
    with open(os.path.join(A.out, "created.json"), "w") as fh:
        json.dump(CREATED, fh)


if A.preset:                                     # serveur en service : comptes et dossier préparés par prod.sh
    PRE = json.load(open(A.preset))
    FOLDER = PRE["folder_id"]
    admin.login("loadtest-admin", ADMIN_PW)
    log(f"comptes de test préparés : loadtest-admin, loadtest-op-01..{OPS:02d} ; dossier « LOADTEST »")
st, _ = (201, None) if A.preset else admin.json("POST", "/setup", {"username": "loadtest-admin", "password": ADMIN_PW})
assert st == 201, f"configuration initiale refusée ({st}) : la base n'est pas vierge, ce n'est pas la pile de test"
if not A.preset:
    admin.login("loadtest-admin", ADMIN_PW)
    st, folder = admin.json("POST", "/folders", {"name": "LOADTEST"})
    assert st == 201, st
    FOLDER = folder["id"]
initial = secrets.token_urlsafe(18)
for n in ([] if A.preset else range(1, OPS + 1)):
    name = f"loadtest-op-{n:02d}"
    st, u = admin.json("POST", "/users", {"username": name, "password": initial})
    assert st == 201, (st, u)
    assert admin.json("PUT", f"/folders/{FOLDER}/grants/{u['id']}", {"level": "modify"})[0] == 200
    c = Client()
    c.login(name, initial)
    st, _ = c.json("POST", "/auth/password", {"current_password": initial, "new_password": OP_PW})
    assert st == 204, f"changement du mot de passe initial de {name} : {st}"
if not A.preset:
    log(f"comptes de test : loadtest-admin, loadtest-op-01..{OPS:02d} (Modification sur « LOADTEST »)")


# --- Médias de test --------------------------------------------------------------------------------------------
def make_media(i: int) -> str:
    path = os.path.join(WORK, "media", f"loadtest-{i:02d}.mp4")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=25:duration=30",
                    "-f", "lavfi", "-i", f"sine=frequency={300 + 20 * i}:duration=30", "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", "1800k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-shortest", path], check=True)
    return path


threads = [threading.Thread(target=make_media, args=(i,)) for i in range(1, A.media + 1)]
for t in threads:
    t.start()
for t in threads:
    t.join()
media_files = sorted(os.path.join(WORK, "media", f) for f in os.listdir(os.path.join(WORK, "media")))
log(f"{len(media_files)} médias de test générés ({sum(os.path.getsize(f) for f in media_files) // 1024 ** 2} Mio)")

T0 = time.monotonic()
WALL0 = time.time()
END_STEADY = T0 + A.ramp + A.steady
END = END_STEADY + A.down


def phase(t: float) -> str:
    return "montée" if t < T0 + A.ramp else "palier" if t < END_STEADY else "arrêt" if t < END else "après"


media_rows, media_lock = [], threading.Lock()


def multipart(fields: dict, file_field: str, path: str):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    with open(path, "rb") as f:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{os.path.basename(path)}"\r\n'
                     f'Content-Type: video/mp4\r\n\r\n'.encode() + f.read() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def uploader():
    """Dépose les médias au fil de la montée (un toutes les RAMP/MEDIA s) avec un compte opérateur."""
    c = Client()
    c.login("loadtest-op-01", OP_PW)
    gap = max(1.0, A.ramp / max(1, len(media_files)))
    for i, path in enumerate(media_files, 1):
        if stopped():
            break
        title = f"LOADTEST {WORDS[i % len(WORDS)]} sujet {i:02d}"
        body, ctype = multipart({"title": title, "folder_id": FOLDER}, "file", path)
        t = time.monotonic()
        try:
            st, payload = c.request("POST", "/assets", body=body, headers={"Content-Type": ctype}, timeout=120)
        except OSError as exc:
            st, payload = 0, str(exc).encode()
        ms = (time.monotonic() - t) * 1000
        aid = json.loads(payload)["id"] if st == 201 else None
        if aid:
            CREATED["assets"].append(aid)
            save_created()
        with media_lock:
            media_rows.append({"n": i, "asset_id": aid, "upload_status": st, "upload_ms": round(ms, 1),
                               "uploaded_at": round(t - T0, 1), "size": os.path.getsize(path)})
        time.sleep(gap)


def media_tracker():
    """Suit l'indexation, la vignette et le proxy de chaque média déposé (compte administrateur)."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    while True:
        with media_lock:
            pending = [m for m in media_rows if m["asset_id"] and "proxy" not in m]
            done = len(media_rows) == len(media_files) and not pending
        if done or time.monotonic() > END + 600 or stopped():         # arrêt demandé (limite de stockage) : immédiat
            break
        for m in pending:
            st, a = c.json("GET", f"/assets/{m['asset_id']}")
            if st != 200:
                continue
            now = round(time.monotonic() - T0, 1)
            if a["status"] in ("indexed", "failed") and "indexed" not in m:
                m["indexed"], m["index_status"] = now, a["status"]
            for d in a.get("derivatives", []):
                if d["kind"] in ("thumbnail", "proxy") and d["status"] in ("ready", "failed") and d["kind"] not in m:
                    m[d["kind"]], m[d["kind"] + "_status"] = now, d["status"]
                    if d["kind"] == "proxy":
                        m["proxy_encoder"] = (d.get("encoder") or {}).get("mode")
            if a["status"] == "failed":
                m["proxy"], m["proxy_status"] = now, "index_failed"
        time.sleep(3)


# --- Ingest SRT --------------------------------------------------------------------------------------------------
ingest_rows, senders, sources = [], [], []


def start_ingests():
    ports = [int(x) for x in A.ingest_ports.split(",") if x] or [A.ingest_port + n for n in range(A.ingests)]
    for n in range(A.ingests):
        port = ports[n]
        phrase = secrets.token_urlsafe(18)
        st, s = admin.json("POST", "/ingest/sources", {
            "name": f"LOADTEST SRT {n + 1}", "protocol": "srt", "folder_id": FOLDER, "max_duration_seconds": 1800,
            "max_bytes": 1024 ** 3, "config": {"port": port, "latency_ms": 200, "key_length": 16, "passphrase": phrase}})
        assert st == 201, (st, s)
        sources.append({"id": s["id"], "port": port, "phrase": phrase})
        CREATED["sources"].append(s["id"])
        save_created()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        st, lst = admin.json("GET", "/ingest/sources")
        states = {x["id"]: x.get("state") for x in (lst or {}).get("items", [])}
        if all(states.get(s["id"]) == "listening" for s in sources):
            break
        time.sleep(2)
    log(f"sources SRT de test : {[ (s['port'], states.get(s['id'])) for s in sources ]}")
    duration = int(A.ramp + A.steady)
    for s in sources:
        url = f"srt://{A.srt_host}:{s['port']}?mode=caller&passphrase={s['phrase']}&pbkeylen=16&latency=200000"
        p = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
                              "-f", "lavfi", "-i", "sine=frequency=1000", "-t", str(duration), "-c:v", "libx264", "-preset", "veryfast",
                              "-b:v", "3M", "-maxrate", "3M", "-bufsize", "6M", "-g", "50", "-pix_fmt", "yuv420p",
                              "-c:a", "aac", "-b:a", "128k", "-f", "mpegts", url],
                             stdout=subprocess.DEVNULL, stderr=open(os.path.join(A.out, f"srt-sender-{s['port']}.log"), "w"))
        senders.append(p)


def ingest_monitor():
    """Relevé des enregistrements toutes les 5 s, puis attente de la finalisation (média indexé, proxy prêt)."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    final_deadline = None
    while True:
        now = time.monotonic()
        st, lst = c.json("GET", "/ingest/recordings?limit=25")
        recs = [r for r in (lst or {}).get("items", []) if r.get("source_name", "").startswith("LOADTEST")
                and (r.get("source_id") in CREATED["sources"] or not A.preset)]
        for r in recs:                                            # enregistrements et médias créés par ce test
            if r["id"] not in CREATED["recordings"]:
                CREATED["recordings"].append(r["id"])
            if r.get("asset_id") and r["asset_id"] not in CREATED["recording_assets"]:
                CREATED["recording_assets"].append(r["asset_id"])
        save_created()
        for r in recs:
            row = {"t": round(now - T0, 1), "phase": phase(now), "recording": r["id"][:8], "source": r["source_name"],
                   "status": r["status"], "bytes": r.get("bytes_received"), "duration": r.get("duration_seconds"),
                   "live_status": r.get("live_status"), "live_segments": r.get("live_segments"), "error": r.get("error"),
                   "asset_id": r.get("asset_id"), "proxy": None, "encoder": None}
            if r.get("asset_id"):
                st2, a = c.json("GET", f"/assets/{r['asset_id']}")
                if st2 == 200:
                    p = next((d for d in a.get("derivatives", []) if d["kind"] == "proxy"), None)
                    row["proxy"] = p and p["status"]
                    row["encoder"] = p and (p.get("encoder") or {}).get("mode")
                    row["asset_status"] = a["status"]
            ingest_rows.append(row)
        senders_done = all(p.poll() is not None for p in senders) and senders
        if senders_done and final_deadline is None:
            final_deadline = now + 600
        finished = recs and all(r["status"] in ("completed", "failed") for r in recs) and all(
            x.get("proxy") in ("ready", "failed") for x in ingest_rows[-len(recs):] if x["status"] == "completed")
        if (final_deadline and (finished or now > final_deadline)) or stopped():
            break
        time.sleep(5)
    for s in sources:                                            # écoute arrêtée (sources de test)
        c.json("PATCH", f"/ingest/sources/{s['id']}", {"enabled": False})


# --- Utilisateurs virtuels ---------------------------------------------------------------------------------------
actions, act_lock = [], threading.Lock()
active = [0]
ACTIONS = [("liste", 22), ("recherche", 18), ("filtre", 10), ("fiche", 18), ("métadonnées", 4), ("versions", 2), ("lecture", 12),
           ("dossiers", 5), ("jobs", 5), ("ingest", 4)]
NAMES, WEIGHTS = zip(*ACTIONS)


def vu(i: int, start_at: float, stop_at: float):
    while time.monotonic() < start_at:
        if stopped():
            return
        time.sleep(0.2)
    c = Client()
    rnd = random.Random(i)
    t = time.monotonic()
    try:
        c.login(f"loadtest-op-{i % OPS + 1:02d}", OP_PW)
        rec(i, "connexion", 200, t, 0)
    except Exception as exc:
        rec(i, "connexion", 0, t, 0, str(exc)[:120])
        return
    with act_lock:
        active[0] += 1
    ids, media_token = [], None

    def get(name, path, headers=None):
        t0 = time.monotonic()
        try:
            st, payload = c.request("GET", path, headers=headers)
        except OSError as exc:
            rec(i, name, 0, t0, 0, type(exc).__name__)
            return 0, None
        rec(i, name, st, t0, len(payload), None if st < 400 else payload[:120].decode(errors="replace"))
        return st, payload

    try:
        while time.monotonic() < stop_at and not stopped():
            name = rnd.choices(NAMES, WEIGHTS)[0]
            if name == "liste":
                st, p = get(name, f"/assets?folder_id={FOLDER}&sort=newest&limit=24")
                if st == 200:
                    ids = [a["id"] for a in json.loads(p)["items"]] or ids
            elif name == "recherche":
                get(name, "/assets?" + urllib.parse.urlencode({"q": rnd.choice(SEARCHES), "limit": 24}))
            elif name == "filtre":
                get(name, "/assets?" + urllib.parse.urlencode({"type": "video", "status": rnd.choice(["indexed", "processing"]),
                                                                 "sort": rnd.choice(["title", "newest"]), "limit": 24}))
            elif name == "fiche" and ids:                        # détail : métadonnées techniques et personnalisées
                get(name, f"/assets/{rnd.choice(ids)}")
            elif name == "métadonnées":                          # schéma des métadonnées descriptives (fiche)
                get(name, "/metadata-fields")
            elif name == "versions" and ids:
                get(name, f"/assets/{rnd.choice(ids)}/versions")
            elif name == "lecture" and ids:
                if media_token is None:
                    t0 = time.monotonic()
                    st, p = c.json("POST", "/auth/media-token")
                    rec(i, "jeton média", st, t0, 0)
                    media_token = p["token"] if st == 200 else None
                if media_token:
                    aid = rnd.choice(ids)
                    q = "?access=" + urllib.parse.quote(media_token)
                    get("lecture : vignette", f"/assets/{aid}/thumbnail{q}")
                    st, _ = get("lecture : proxy (1er Mo)", f"/assets/{aid}/proxy{q}", {"Range": "bytes=0-1048575"})
                    if st == 401:
                        media_token = None
                    elif st == 206:
                        get("lecture : proxy (saut)", f"/assets/{aid}/proxy{q}", {"Range": "bytes=2097152-3145727"})
            elif name == "dossiers":
                get(name, "/folders")
            elif name == "jobs":
                get(name, "/jobs?limit=50")
            elif name == "ingest":
                get(name, "/ingest/recordings?limit=25")
            time.sleep(rnd.uniform(1.0, 3.0))                        # temps de réflexion
    finally:
        with act_lock:
            active[0] -= 1


def rec(i, name, status, t0, size, err=None):
    now = time.monotonic()
    with act_lock:
        actions.append((round(t0 - T0, 3), i, name, status, round((now - t0) * 1000, 1), size, phase(t0), err))


timeline = []


def sampler():
    while time.monotonic() < END + 5 and not stopped():
        timeline.append((round(time.monotonic() - T0, 1), active[0]))
        time.sleep(2)


log(f"départ : montée {A.ramp} s, palier {A.steady} s, arrêt {A.down} s")
bg = [threading.Thread(target=uploader), threading.Thread(target=media_tracker), threading.Thread(target=sampler)]
start_ingests()
bg.append(threading.Thread(target=ingest_monitor))
for t in bg:
    t.start()
vus = [threading.Thread(target=vu, args=(i, T0 + A.ramp * i / A.users, END_STEADY + A.down * i / A.users)) for i in range(A.users)]
for t in vus:
    t.start()
for t in vus:
    t.join()
log("utilisateurs virtuels arrêtés ; arrêt des sources SRT et attente des finalisations")
for p in senders:
    if p.poll() is None:
        p.terminate()
for t in bg:
    t.join()
stop_reason = "limite de stockage" if stopped() else None

# --- Résultats ---------------------------------------------------------------------------------------------------
with open(os.path.join(A.out, "actions.csv"), "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["t", "vu", "action", "status", "ms", "bytes", "phase", "error"])
    w.writerows(actions)
for name, rows in (("media.csv", media_rows), ("ingest.csv", ingest_rows)):
    keys = sorted({k for r in rows for k in r})
    with open(os.path.join(A.out, name), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def pct(values, p):
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 1)


def stats(rows, seconds):
    lat = [r[4] for r in rows]
    err = [r for r in rows if r[3] == 0 or r[3] >= 400]
    return {"n": len(rows), "per_s": round(len(rows) / seconds, 2) if seconds else None, "errors": len(err),
            "error_pct": round(100 * len(err) / len(rows), 2) if rows else 0, "p50": pct(lat, 50), "p95": pct(lat, 95),
            "p99": pct(lat, 99), "max": max(lat) if lat else None, "mean": round(statistics.fmean(lat), 1) if lat else None}


steady = [r for r in actions if r[6] == "palier"]
summary = {"params": vars(A) | {"ops_accounts": OPS}, "start_wall": WALL0, "stop_reason": stop_reason,
           "overall": stats(actions, max(1, END - T0)), "steady": stats(steady, A.steady),
           "steady_by_action": {k: stats([r for r in steady if r[2] == k], A.steady) for k in sorted({r[2] for r in steady})},
           "all_by_action": {k: stats([r for r in actions if r[2] == k], max(1, END - T0)) for k in sorted({r[2] for r in actions})},
           "errors_sample": sorted({f"{r[2]} → {r[3]} {r[7] or ''}"[:200] for r in actions if r[3] == 0 or r[3] >= 400})[:30],
           "timeline": [], "max_active": max((a for _, a in timeline), default=0), "media": media_rows,
           "ingest_final": {}}
for s in range(0, int(END - T0) + 10, 10):
    win = [r for r in actions if s <= r[0] < s + 10]
    act = [a for t, a in timeline if s <= t < s + 10]
    summary["timeline"].append({"t": s, "active": max(act) if act else 0, "per_s": round(len(win) / 10, 2),
                                "p95": pct([r[4] for r in win], 95), "errors": sum(1 for r in win if r[3] == 0 or r[3] >= 400)})
for r in ingest_rows:
    summary["ingest_final"][r["recording"]] = r
with open(os.path.join(A.out, "summary.json"), "w") as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)
log(f"palier : {summary['steady']}")
