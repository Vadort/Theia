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
  Démarrage étalé (montée), palier, arrêt étalé.
- --workers N : N utilisateurs de plus, qui travaillent (écritures, toujours dans le dossier de test et sur les médias
  de test) : créent des sous-dossiers (jusqu'à 3 niveaux sous « LOADTEST »), créent et suppriment des subclips,
  écrivent des métadonnées personnalisées, cherchent, ouvrent des fiches et rechargent l'arborescence. Chaque création
  de dossier fait changer la version des droits : le cache des droits de tous les comptes est recalculé.
  Éléments créés listés dans created.json, supprimés par le nettoyage (prod.sh, swarm.sh).
  Aucune autre action destructrice.
- --folders N : N dossiers de test (« LOADTEST » et N-1 rubriques dessous) ; médias répartis entre eux, listes
  sur un dossier tiré au hasard. Chaque média reçoit des métadonnées descriptives (émission, journaliste, lieu,
  mots-clés, date de tournage, description) tirées de vocabulaires fixes, pour que les recherches par
  métadonnées (q, tag, programme, author, location, field, shot_from/shot_to) trouvent des résultats ; les
  utilisateurs qui travaillent les réécrivent pendant le test.
- --workflows N : moteur de workflows sous charge. Trois workflows de test « LOADTEST … » créés au départ (compte
  administrateur), qui utilisent presque toutes les briques sans configuration propre à l'installation : variables,
  Regex, Analyse, métadonnées, mots-clés, créneau, branches et jonction, Transcoder (nouvelles tentatives), rewrap,
  timecode, conversion, incrustation, contrôle qualité, défauts, PSE, slate, transcription Whisper (--wf-whisper
  off pour l'écarter), sous-workflow (création d'un asset, transcodage qui le met à jour, déplacement, dérivés,
  suppression), Pour chaque, attente, journal, fin. Écartées : notification, stockages, Send to, API, script,
  validation, attente d'un événement (rien n'est envoyé hors de Theia, rien n'attend une personne).
  Pendant la charge, N jobs tournent en même temps sur les médias de test (un nouveau dès qu'un se termine) ; à la
  fin, ceux encore en cours ont --wf-drain secondes pour finir, puis sont annulés. Workflows supprimés à la fin
  (et par le nettoyage : created.json). Résultats : workflows.csv, rubrique « workflows » de summary.json.
Résultats : actions.csv (une ligne par action), media.csv, ingest.csv, workflows.csv, summary.json, summary.md."""
import argparse
import csv
import http.client
import json
import os
import random
import re
import secrets
import statistics
import subprocess
import threading
import time
import urllib.parse
import uuid
import zipfile

P = argparse.ArgumentParser()
P.add_argument("--base", required=True)
P.add_argument("--out", required=True)
P.add_argument("--users", type=int, default=50)
P.add_argument("--folders", type=int, default=1, help="dossiers de test (LOADTEST et N-1 rubriques dessous)")
P.add_argument("--workers", type=int, default=0, help="utilisateurs supplémentaires qui écrivent (sous-dossiers, subclips, métadonnées)")
P.add_argument("--media", type=int, default=20)
P.add_argument("--media-seconds", type=int, default=30, help="durée des médias de test ; au-delà de 60 s : un seul job de workflow par média")
P.add_argument("--long-media", type=int, default=0, help="médias longs (LOADTEST long, durée des fichiers fournis) parmi --media : un seul job de workflow chacun")
P.add_argument("--media-mix", default="", help="durées (s) données tour à tour aux médias courts, fournis par swarm.sh ; notées dans media.csv")
P.add_argument("--upload-span", type=int, default=0, help="dépôts étalés sur N secondes (0 : pendant la montée)")
P.add_argument("--workflows", type=int, default=0, help="jobs de workflow simultanés (0 : scénario workflows désactivé)")
P.add_argument("--wf-whisper", choices=["on", "off"], default="on", help="brique Transcription (Whisper) dans le scénario")
P.add_argument("--wf-subclips", type=float, default=0.33, help="part des jobs de workflow lancés sur un subclip (0 à 1)")
P.add_argument("--wf-drain", type=int, default=900, help="secondes laissées aux jobs de workflow en cours après la charge")
P.add_argument("--wf-masters", action="store_true", help="fichiers maîtres, Assembler, EDL et sous-titres broadcast, un job à la fois, à côté des autres")
P.add_argument("--wf-cases", default="", help="--wf-masters : seulement les cas dont le nom correspond à cette expression, un seul tour")
P.add_argument("--wf-sftp", default="", help="HÔTE:PORT d'un serveur SFTP de test (posé par swarm.sh) : livraison des paquets et watch folder distant")
P.add_argument("--wf-teletext", default="", help="FICHIER[,PAGE] : MPEG-TS avec sous-titres Teletext, pour leur extraction")
P.add_argument("--features", type=int, default=0, help="tour des fonctions (features.py) : un tour toutes les N secondes, 0 : aucun")
P.add_argument("--feature-cases", default="", help="--features : seulement les contrôles dont le nom correspond à cette expression, un seul tour")
P.add_argument("--feature-show", type=int, default=0, help="archivage par un workflow : laisser N secondes pour regarder le média archivé, puis le résultat")
P.add_argument("--ingests", type=int, default=2)
P.add_argument("--ramp", type=int, default=120)
P.add_argument("--steady", type=int, default=360)
P.add_argument("--down", type=int, default=60)
P.add_argument("--streams", default="", help="flux continus de plus, préparés par swarm.sh : rtmp:PORT,rtmps:PORT,rendezvous:PORT")
P.add_argument("--stream-peer", default="", help="adresse de ce poste, pour le SRT en rendez-vous")
P.add_argument("--ingest-port", type=int, default=19000)
P.add_argument("--ingest-ports", default="", help="ports SRT à utiliser (ex. 9002,9003) ; défaut : ingest-port, +1…")
P.add_argument("--srt-host", default="127.0.0.1", help="adresse des sources SRT (le serveur testé)")
P.add_argument("--preset", default="", help="comptes et dossier déjà préparés (JSON) : pas de configuration initiale")
P.add_argument("--allow-host", default="127.0.0.1", help="seule cible autorisée (refus pour toute autre adresse)")
P.add_argument("--cacert", default="", help="HTTPS : autorité de confiance (certificat auto-signé de Traefik)")
# Profils (voir docs : scripts/loadtest/RESULTS-campagne.md)
#   load   : montée --ramp jusqu'à --users, palier --steady, arrêt --down (test de charge historique)
#   stress : paliers de --step-users utilisateurs toutes les --step-seconds, de --start-users à --max-users ; arrêt au
#            point de rupture (erreurs > --abort-error-pct ou p95 > --abort-p95-ms sur deux fenêtres de suite)
#   spike  : --spike-base utilisateurs, puis --spike-peak d'un coup pendant --spike-seconds (+ --spike-uploads dépôts
#            simultanés), puis retour à la base : temps de récupération mesuré
#   soak   : montée --ramp jusqu'à --users puis charge maintenue --soak-seconds (fuites mémoire, blocages)
P.add_argument("--profile", choices=["load", "stress", "spike", "soak"], default="load")
P.add_argument("--think", default="1,3", help="temps de réflexion min,max (s) entre deux actions d'un utilisateur")
P.add_argument("--start-users", type=int, default=25)
P.add_argument("--step-users", type=int, default=25)
P.add_argument("--step-seconds", type=int, default=90)
P.add_argument("--max-users", type=int, default=1000)
P.add_argument("--spike-base", type=int, default=20)
P.add_argument("--spike-peak", type=int, default=300)
P.add_argument("--spike-seconds", type=int, default=90)
P.add_argument("--spike-uploads", type=int, default=0)
P.add_argument("--soak-seconds", type=int, default=1800)
P.add_argument("--abort-error-pct", type=float, default=5.0)
P.add_argument("--abort-p95-ms", type=float, default=2000.0)
P.add_argument("--health-fails", type=int, default=5, help="arrêt d'urgence après N sondes /health en échec d'affilée")
A = P.parse_args()
READERS = A.users
A.users += A.workers                    # la montée, le palier et l'arrêt portent sur tous les utilisateurs
assert urllib.parse.urlsplit(A.base).hostname == A.allow_host, f"cible {A.base} non autorisée (seule : {A.allow_host})"
HOST, PORT = urllib.parse.urlsplit(A.base).hostname, urllib.parse.urlsplit(A.base).port
HTTPS = urllib.parse.urlsplit(A.base).scheme == "https"
if HTTPS:                                       # production : par Traefik, certificat vérifié (jamais désactivé)
    import ssl
    TLS = ssl.create_default_context(cafile=A.cacert or None)


def connect(timeout):
    if HTTPS:
        return http.client.HTTPSConnection(HOST, PORT, timeout=timeout, context=TLS)
    return http.client.HTTPConnection(HOST, PORT, timeout=timeout)
ADMIN_PW, OP_PW = os.environ["LOADTEST_ADMIN_PW"], os.environ["LOADTEST_OP_PW"]
STOP, WORK = os.environ["LOADTEST_STOP"], os.environ["LOADTEST_WORK"]
OPS = 10
WORDS = ["Journal 13h", "Reportage plateau", "Météo régionale", "Interview maire", "Sport résultats"]
SEARCHES = ["jour", "repor", "météo", "inter", "sport rés", "LOADTEST", "plateau"]
RUBRIQUES = ["Actualités", "Sport", "Météo", "Culture", "Politique", "Économie", "International", "Société",
             "Régions", "Archives", "Magazines", "Documentaires", "Interviews", "Plateaux", "Rushes", "Santé",
             "Sciences", "Environnement", "Faits divers", "Musique"]
PROGRAMMES = ["JT 13h", "JT 20h", "Magazine sport", "Météo régionale", "Le grand débat", "Reportages"]
AUTHORS = ["Claire Martin", "Hugo Bernard", "Léa Petit", "Karim Benali", "Sophie Moreau", "Paul Lefèvre"]
LOCATIONS = ["Paris", "Lyon", "Marseille", "Bordeaux", "Lille", "Nantes", "Strasbourg"]
TAGS = ["élection", "football", "orage", "festival", "grève", "inondation", "concert", "économie", "santé", "école"]
DESC_WORDS = ["interview du maire", "conférence de presse", "match de championnat", "plateau en direct",
              "images aériennes", "témoignages d'habitants", "répétition générale", "manifestation"]


def random_fields(rnd) -> dict:
    """Métadonnées descriptives d'un média de test (champs intégrés du schéma)."""
    return {"description": f"LOADTEST {rnd.choice(DESC_WORDS)}, {rnd.choice(DESC_WORDS)}",
            "tags": rnd.sample(TAGS, 3), "programme": rnd.choice(PROGRAMMES), "author": rnd.choice(AUTHORS),
            "location": rnd.choice(LOCATIONS), "shot_date": f"2026-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"}


def metadata_search(rnd) -> str:
    """Une recherche par métadonnées, comme l'interface (bibliothèque : recherche et filtres de métadonnées)."""
    kind = rnd.choice(["q", "tag", "programme", "author", "location", "field", "date", "combine"])
    params = {"limit": 24}
    if kind == "q":                                      # mots de la description / des champs, en texte libre
        params["q"] = rnd.choice(["interview maire", "conférence", "championnat", "témoignages", "manifestation",
                                  rnd.choice(TAGS), rnd.choice(LOCATIONS)])
    elif kind in ("tag", "programme", "author", "location"):
        params[kind] = rnd.choice({"tag": TAGS, "programme": PROGRAMMES, "author": AUTHORS, "location": LOCATIONS}[kind])
    elif kind == "field":
        params["field"] = f"programme={rnd.choice(PROGRAMMES)}"
    elif kind == "date":
        m = rnd.randint(1, 11)
        params.update(shot_from=f"2026-{m:02d}-01", shot_to=f"2026-{m + 1:02d}-28")
    else:                                                # filtre combiné + mot
        params.update(programme=rnd.choice(PROGRAMMES), location=rnd.choice(LOCATIONS), q="LOADTEST")
    return "/assets?" + urllib.parse.urlencode(params)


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
                    self.conn = connect(timeout)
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
CREATED = {"assets": [], "sources": [], "recordings": [], "recording_assets": [], "folders": [], "workflows": []}   # pour le nettoyage (prod.sh)


_save_lock = threading.Lock()


def save_created():
    """created.json réécrit à chaque création (nettoyage complet même après Ctrl+C), de façon atomique."""
    path = os.path.join(A.out, "created.json")
    with _save_lock:
        with open(path + ".tmp", "w") as fh:
            json.dump(CREATED, fh)
        os.replace(path + ".tmp", path)


if A.preset:                                     # serveur en service : comptes et dossier préparés par prod.sh
    PRE = json.load(open(A.preset))
    FOLDER = PRE["folder_id"]
    admin.login("loadtest-admin", ADMIN_PW)
    log(f"comptes de test préparés : loadtest-admin, loadtest-op-01..{OPS:02d} ; dossier « LOADTEST »")
st, _ = (201, None) if A.preset else admin.json("POST", "/setup", {"username": "loadtest-admin", "password": ADMIN_PW,
                                                                "setup_code": os.environ.get("LOADTEST_SETUP_CODE", "")})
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
FOLDERS = [FOLDER]
for n in range(max(0, A.folders - 1)):                  # rubriques sous LOADTEST : droits hérités du dossier de test
    st, f = admin.json("POST", "/folders", {"name": f"{RUBRIQUES[n % len(RUBRIQUES)]}{'' if n < len(RUBRIQUES) else f' {n}'}",
                                            "parent_id": FOLDER})
    assert st == 201, (st, f)
    FOLDERS.append(f["id"])
    CREATED["folders"].append(f["id"])
if len(FOLDERS) > 1:
    save_created()
    log(f"{len(FOLDERS)} dossiers de test : LOADTEST et {len(FOLDERS) - 1} rubriques")


# --- Workflows de test (--workflows) -----------------------------------------------------------------------------
def _n(i, brick, x, y, alias=None, retry=None, **params):
    d = {"id": i, "brick": brick, "params": params, "x": x, "y": y}
    if alias:
        d["alias"] = alias
    if retry:
        d["retry"] = retry
    return d


def _e(a, b, port="out"):
    return {"from": a, "port": port, "to": b}


def create_test_workflows() -> dict:
    """Trois workflows : enfant léger (Pour chaque), enfant lourd (cycle de vie d'un asset créé), principal."""
    tag = secrets.token_hex(3)                              # noms uniques : un reste d'un test précédent ne gêne pas

    def post(name, desc, nodes, edges):
        name = f"{name} {tag}"
        st, wf = admin.json("POST", "/workflows", {"name": name, "description": desc, "enabled": True,
                                                   "graph": {"nodes": nodes, "edges": edges}})
        assert st == 201, f"workflow de test « {name} » refusé ({st}) : {wf}"
        CREATED["workflows"].append(wf["id"])
        save_created()
        return wf["id"]
    st, sub = admin.json("POST", "/folders", {"name": "LOADTEST workflows", "parent_id": FOLDER})
    assert st == 201, (st, sub)
    CREATED["folders"].append(sub["id"])
    light = post("LOADTEST enfant léger", "Pour chaque : un élément de la liste", [
        _n("t", "workflow.call", 0, 0), _n("l", "log", 200, 0, message="élément {var.item} {var.index}/{var.total}"),
        _n("v", "var.set", 400, 0, name="ok", value="{var.item}"), _n("e", "end", 600, 0, outcome="success")],
        [_e("t", "l"), _e("l", "v"), _e("v", "e")])
    heavy = post("LOADTEST enfant asset", "Créer un asset, le transcoder (mis à jour), le déplacer, ses dérivés, le supprimer", [
        _n("t", "workflow.call", 0, 0),
        _n("ca", "asset.create", 200, 0, source="original", target="fixed", folder_id=FOLDER,
           title="{asset.title} (workflow {var.client})", copy_fields=True, switch=True),
        _n("tr", "media.transcode", 400, 0, source="original", container="mp4", video_codec="h264", audio_codec="aac",
           resolution="720", update_created=True),
        _n("mv", "asset.move", 600, 0, folder_id=sub["id"]),
        _n("dr", "derivatives.regenerate", 800, 0, proxy=False, waveform=False, thumbnail=True),
        _n("tg", "tags.remove", 1000, 0, tags="loadtest-temp"),
        _n("w", "wait", 1200, 0, seconds=2),
        _n("dl", "asset.delete", 1400, 0, mode="media"),   # original dans Theia : fiche et fichiers
        _n("e", "end", 1600, 0, outcome="success")],
        [_e("t", "ca"), _e("ca", "tr"), _e("tr", "mv"), _e("mv", "dr"), _e("dr", "tg"), _e("tg", "w"), _e("w", "dl"),
         _e("dl", "e")])
    whisper = A.wf_whisper == "on"
    nodes = [
        _n("t", "manual", 0, 300),
        _n("v", "var.set", 200, 300, name="client", value="LOADTEST"),
        _n("rx", "var.regex", 400, 300, value="{asset.filename}", mode="extract", pattern=r"^([A-Za-z]+)", name="nom"),
        _n("an", "media.analyze", 600, 300, alias="analyse", source="original", measure="loudness"),
        _n("ms", "metadata.set", 800, 300, fields={"programme": "{var.client} {var.nom}"}),
        _n("mr", "metadata.read", 1000, 300, field="programme", condition="not_empty"),
        _n("sc", "flow.schedule", 1200, 300, start="00:00", end="", days="all", timezone="Europe/Paris", per_hour=0),
        _n("sp", "flow.split", 1400, 300),
        _n("tr", "media.transcode", 1600, 100, retry={"attempts": 2, "delay": 10, "factor": 2}, source="original",
           container="mp4", video_codec="h264", audio_codec="aac", resolution="720"),
        _n("rw", "media.rewrap", 1800, 100, source="last", container="mov"),
        _n("tc", "media.timecode", 2000, 100, source="last", mode="set", timecode="10:00:00:00", container="same"),
        _n("cv", "media.convert", 2200, 100, source="last", fps="29.97", fps_method="drop", output="h264_web"),
        _n("ov", "media.overlay", 2400, 100, source="last", text="{var.client}", bitc=True, output="h264_web"),
        _n("qc", "media.qc", 2600, 100, alias="qc", source="last"),
        _n("de", "media.detect", 1600, 300, alias="defauts", source="original"),
        _n("ps", "media.pse", 1800, 300, alias="pse", source="original"),
        (_n("ts", "media.transcribe", 2000, 300, alias="transcription", source="original", language="auto",
            model="base", format="srt", vad=True) if whisper else
         _n("ts", "log", 2000, 300, message="transcription écartée (--wf-whisper off)")),
        _n("sl", "media.slate", 1600, 500, mode="alone", lines="{asset.title}\nClient : {var.client}\nDate : {date}",
           size="720", fps="25", bars=3, tone=True, slate=3, black=1, output="h264_web"),
        # Briques de livraison (après la transcription) : sous-titres, empreinte, conformité, sonie, condition, marqueurs, rapport
        (_n("st", "media.subtitles", 2200, 300, mode="convert", sub_source="last", format="vtt") if whisper else
         _n("st", "log", 2200, 300, message="sous-titres écartés (--wf-whisper off)")),
        _n("ck", "media.checksum", 2200, 450, alias="empreinte", source="original", algo="xxh64", mode="compute"),
        _n("cf", "media.conform", 2400, 450, alias="conformite", source="original", profile="web_h264"),
        _n("lo", "media.loudness", 2600, 450, alias="sonie", source="original", preset="ebu_r128", container="same"),
        _n("cd", "flow.condition", 2600, 600, conditions="{var.conformite.passed} = oui\n{var.empreinte.hash} est renseigné", mode="any"),
        _n("mk", "markers.add", 2800, 600, alias="marqueurs", defects=True, pse=True, scenes=True, scene_source="proxy", target="player"),
        _n("rp", "report.create", 3000, 600, format="pdf", attach=True),
        _n("j", "flow.join", 2800, 300),
        _n("cl", "flow.call", 3000, 300, alias="enfant", workflow_id=heavy, inputs="client = {var.client}", wait=True),
        _n("fe", "flow.foreach", 3200, 300, alias="boucle", source="list", items="un\ndeux\ntrois", workflow_id=light,
           inputs="client = {var.client}", parallel=2, limit=10),
        _n("lg", "log", 3400, 300, message="fin : sonie {var.analyse.loudness}, QC {var.qc.passed}, PSE {var.pse.probably_ok}"),
        _n("w", "wait", 3600, 300, seconds=3),
        _n("e", "end", 3800, 300, outcome="success")]
    edges = [_e("t", "v"), _e("v", "rx"), _e("rx", "an"), _e("rx", "an", "nomatch"), _e("an", "ms"), _e("ms", "mr"),
             _e("mr", "sc", "yes"), _e("mr", "sc", "no"), _e("sc", "sp"), _e("sp", "tr", "b1"), _e("sp", "de", "b2"),
             _e("sp", "sl", "b3"), _e("tr", "rw"), _e("rw", "tc"), _e("tc", "cv"), _e("cv", "ov"), _e("ov", "qc"),
             _e("qc", "j", "pass"), _e("qc", "j", "fail"), _e("de", "ps", "clean"), _e("de", "ps", "defects"),
             _e("ps", "ts", "ok"), _e("ps", "ts", "check"), _e("ts", "st"), _e("st", "ck"), _e("ck", "cf"),
             _e("cf", "lo", "pass"), _e("cf", "lo", "fail"), _e("lo", "cd", "ok"), _e("lo", "cd", "fail"), _e("cd", "mk", "yes"),
             _e("cd", "mk", "no"), _e("mk", "rp"), _e("rp", "j"), _e("sl", "j"), _e("j", "cl"), _e("cl", "fe"),
             _e("fe", "lg"), _e("fe", "lg", "failed"), _e("lg", "w"), _e("w", "e")]
    main = post("LOADTEST workflow complet", "Test de charge : presque toutes les briques (livraison comprise)", nodes, edges)
    log(f"workflows de test créés : principal ({len(nodes)} briques), enfant asset (9), enfant léger (4)"
        f"{'' if whisper else ' — transcription écartée'}")
    return {"main": main, "heavy": heavy, "light": light}


WF = create_test_workflows() if A.workflows else {}


# --- Médias de test --------------------------------------------------------------------------------------------
def make_media(i: int) -> str:
    path = os.path.join(WORK, "media", f"loadtest-{i:03d}.mp4")
    if os.path.isfile(path) and os.path.getsize(path) > 0:      # générés d'avance (swarm.sh : sur le worker)
        return path
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=25:duration=30",
                    "-f", "lavfi", "-i", f"sine=frequency={300 + 20 * i}:duration=30", "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", "4000k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest", path], check=True)
    return path


# Encodages limités (LOADTEST_MEDIA_JOBS, 3 par défaut) : 20 encodages x264 simultanés épuisent la mémoire d'un poste
# qui porte aussi la pile testée (OOM constaté sur le manager Swarm).
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(max_workers=max(1, int(os.environ.get("LOADTEST_MEDIA_JOBS", "3")))) as pool:
    list(pool.map(make_media, range(1, A.media + 1)))
media_files = sorted(os.path.join(WORK, "media", f) for f in os.listdir(os.path.join(WORK, "media")))
log(f"{len(media_files)} médias de test générés ({sum(os.path.getsize(f) for f in media_files) // 1024 ** 2} Mio)")

T0 = time.monotonic()
WALL0 = time.time()
THINK = tuple(float(x) for x in A.think.split(","))
HALT = {"reason": None, "breakpoint": None}      # arrêt du scénario : point de rupture ou urgence


def halted() -> bool:
    return HALT["reason"] is not None or stopped()


def halt(reason: str, emergency: bool = False) -> None:
    if HALT["reason"] is None:
        HALT["reason"] = reason
        log(f"ARRÊT : {reason}")
        if emergency:                            # urgence : run.sh arrête aussi relevés et générateurs, puis nettoie
            open(STOP, "w").close()


class Plan:
    """Nombre d'utilisateurs voulu et nom de la phase à l'instant t (secondes depuis T0)."""

    def __init__(self):
        if A.profile == "load":
            self.duration = A.ramp + A.steady + A.down
        elif A.profile == "stress":
            steps = max(1, -(-(A.max_users - A.start_users) // A.step_users) + 1)
            self.duration = steps * A.step_seconds
        elif A.profile == "spike":
            self.pre, self.post = 120, 240
            self.duration = self.pre + A.spike_seconds + self.post
        else:
            self.duration = A.ramp + A.soak_seconds

    def at(self, t: float):
        if A.profile == "load":
            if t < A.ramp:
                return int(A.users * t / A.ramp) + 1, "montée"
            if t < A.ramp + A.steady:
                return A.users, "palier"
            if t < self.duration:
                return int(A.users * (1 - (t - A.ramp - A.steady) / A.down)), "arrêt"
            return 0, "après"
        if A.profile == "stress":
            if t >= self.duration:
                return 0, "après"
            k = int(t // A.step_seconds)
            users = min(A.max_users, A.start_users + k * A.step_users)
            prev = A.start_users + (k - 1) * A.step_users if k else 0
            rise = min(10.0, A.step_seconds / 3)                # nouveaux utilisateurs étalés sur 10 s
            frac = min(1.0, (t - k * A.step_seconds) / rise)
            return int(prev + (users - prev) * frac), f"palier {users:04d}"
        if A.profile == "spike":
            if t < self.pre:
                return A.spike_base, "1 base"
            if t < self.pre + A.spike_seconds:
                return A.spike_peak, "2 pic"
            if t < self.duration:
                return A.spike_base, "3 récupération"
            return 0, "après"
        if t < A.ramp:
            return int(A.users * t / A.ramp) + 1, "montée"
        return (A.users, "endurance") if t < self.duration else (0, "après")


PLAN = Plan()
END = T0 + PLAN.duration
END_STEADY = END                                  # compatibilité (ingest : durée des sources SRT)


def phase(t: float) -> str:
    return PLAN.at(t - T0)[1]


media_rows, media_lock = [], threading.Lock()


def multipart(fields: dict, file_field: str, path: str):
    boundary = uuid.uuid4().hex
    head = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    head += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{os.path.basename(path)}"\r\n'
             'Content-Type: video/mp4\r\n\r\n')
    return Upload(head.encode(), path, f"\r\n--{boundary}--\r\n".encode()), f"multipart/form-data; boundary={boundary}"


class Upload:
    """Corps d'un dépôt, lu du disque par morceaux (un fichier de 30 min ne passe pas en mémoire) ; relisible au nouvel essai."""

    def __init__(self, head, path, tail):
        self.head, self.path, self.tail = head, path, tail
        self.length = len(head) + os.path.getsize(path) + len(tail)

    def __iter__(self):
        yield self.head
        with open(self.path, "rb") as f:
            while chunk := f.read(1 << 20):
                yield chunk
        yield self.tail


def is_long(path: str) -> bool:
    """Médias longs : les premiers numéros (générés par swarm.sh)."""
    return int(re.search(r"(\d+)\.mp4$", path).group(1)) <= A.long_media


def media_seconds(path: str) -> int:
    """Durée du média de test, même règle que swarm.sh."""
    if is_long(path):
        return 1800
    mix = [int(d) for d in A.media_mix.split(",") if d]
    return mix[(int(re.search(r"(\d+)\.mp4$", path).group(1)) - 1) % len(mix)] if mix else A.media_seconds


def upload_order(files):
    """Médias longs répartis dans la première moitié des dépôts : ils ont le temps de finir avant la fin du test."""
    longs, order = [f for f in files if is_long(f)], [f for f in files if not is_long(f)]
    for n, f in enumerate(longs):
        order.insert(min(len(order), n * max(1, len(files) // 2) // len(longs)), f)
    return order


def uploader():
    """Dépose les médias au fil de la montée (un toutes les RAMP/MEDIA s), ou sur --upload-span, avec un compte opérateur."""
    c = Client()
    c.login("loadtest-op-01", OP_PW)
    span = {"load": A.ramp, "stress": PLAN.duration / 2, "spike": 100, "soak": A.ramp + A.soak_seconds * 0.8}[A.profile]
    span = A.upload_span or span
    files = upload_order(media_files[:len(media_files) - A.spike_uploads])
    gap = max(1.0, span / max(1, len(media_files)))
    for i, path in enumerate(files, 1):
        if halted():
            break
        upload_one(c, i, path)
        time.sleep(gap)


def spike_uploads():
    """Pic : --spike-uploads dépôts lancés au même instant (un compte opérateur par dépôt)."""
    while time.monotonic() < T0 + PLAN.pre:
        if halted():
            return
        time.sleep(0.2)
    files = media_files[len(media_files) - A.spike_uploads:]
    log(f"pic : {len(files)} dépôts simultanés")

    def one(n, path):
        c = Client()
        c.login(f"loadtest-op-{n % OPS + 1:02d}", OP_PW)
        upload_one(c, len(media_files) - A.spike_uploads + n + 1, path)
    ts = [threading.Thread(target=one, args=(n, f)) for n, f in enumerate(files)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()


def upload_one(c, i, path):
    """Un dépôt (multipart) ; résultat dans media.csv, asset noté pour le nettoyage."""
    title = f"LOADTEST {'long ' if is_long(path) else ''}{WORDS[i % len(WORDS)]} sujet {i:02d}"
    body, ctype = multipart({"title": title, "folder_id": FOLDERS[i % len(FOLDERS)]}, "file", path)
    t = time.monotonic()
    try:
        st, payload = c.request("POST", "/assets", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=120)
    except OSError as exc:
        st, payload = 0, str(exc).encode()
    ms = (time.monotonic() - t) * 1000
    aid = json.loads(payload)["id"] if st == 201 else None
    if aid:
        CREATED["assets"].append(aid)
        save_created()
        t2 = time.monotonic()                            # métadonnées descriptives, comme un documentaliste
        try:
            st2, p2 = c.request("PUT", f"/assets/{aid}/fields", body=json.dumps({"fields": random_fields(random.Random(i))}).encode(),
                                headers={"Content-Type": "application/json"})
        except OSError as exc:
            st2, p2 = 0, str(exc).encode()
        rec(-1, "dépôt : métadonnées", st2, t2, 0, None if st2 < 400 else p2[:120].decode(errors="replace"))
    with media_lock:
        media_rows.append({"n": i, "asset_id": aid, "upload_status": st, "upload_ms": round(ms, 1),
                           "uploaded_at": round(t - T0, 1), "long": is_long(path), "seconds": media_seconds(path), "size": os.path.getsize(path)})


def media_tracker():
    """Suit l'indexation, la vignette et le proxy de chaque média déposé (compte administrateur)."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    while True:
        with media_lock:
            pending = [m for m in media_rows if m["asset_id"] and "proxy" not in m]
            done = (len(media_rows) == len(media_files) or halted()) and not pending
        if done or time.monotonic() > max(END, VUS_DONE[0]) + 600 or stopped() or (VUS_DONE[0] and time.monotonic() > VUS_DONE[0] + 600):         # arrêt demandé (limite de stockage) : immédiat
            break
        for m in pending:
            try:
                st, a = c.json("GET", f"/assets/{m['asset_id']}")
            except OSError:                                  # serveur saturé : on réessaie au tour suivant
                continue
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
    for item in filter(None, A.streams.split(",")):
        kind, port = item.split(":")
        phrase, port = secrets.token_hex(12), int(port)
        config = {"port": port, "passphrase": phrase, **({"latency_ms": 200, "key_length": 16, "mode": "rendezvous", "peer": A.stream_peer}
                                                         if kind == "rendezvous" else {"tls": kind == "rtmps"})}
        st, s = admin.json("POST", "/ingest/sources", {"name": f"LOADTEST {kind.upper()}", "protocol": "srt" if kind == "rendezvous" else "rtmp",
                                                       "folder_id": FOLDER, "max_duration_seconds": 1800, "max_bytes": 1024 ** 3, "config": config})
        assert st == 201, (kind, st, s)
        sources.append({"id": s["id"], "port": port, "phrase": phrase, "kind": kind})
        CREATED["sources"].append(s["id"])
        save_created()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        st, lst = admin.json("GET", "/ingest/sources")
        states = {x["id"]: x.get("state") for x in (lst or {}).get("items", [])}
        if all(states.get(s["id"]) == "listening" for s in sources):
            break
        time.sleep(2)
    log(f"sources de test : {[ (s.get('kind', 'srt'), s['port'], states.get(s['id'])) for s in sources ]}")
    for s in sources:                     # une source n'enregistre que REC armé (manuel ou planifié) : armé ici
        st, _ = admin.json("POST", f"/ingest/sources/{s['id']}/rec")
        assert st == 200, f"REC de la source de test (port {s['port']}) : {st}"
    duration = int(PLAN.duration if A.profile != "load" else A.ramp + A.steady)
    for s in sources:
        url = f"srt://{A.srt_host}:{s['port']}?mode=caller&passphrase={s['phrase']}&pbkeylen=16&latency=200000"
        kind = s.get("kind")
        if kind in ("rtmp", "rtmps"):
            url = f"{kind}://{A.srt_host}:{s['port']}/live/{s['phrase']}"
        senders.append(Sender(url, duration, os.path.join(A.out, f"srt-sender-{s['port']}.log"), kind))


class Sender:
    """Émetteur (SRT, RTMP) ; comme un encodeur de terrain, il se reconnecte seul si la liaison tombe avant la fin."""

    def __init__(self, url, duration, logfile, kind=None):
        self.kind = kind
        self.url, self.end, self.log, self.restarts, self.stopping = url, time.monotonic() + duration, open(logfile, "a"), 0, False
        self.start()

    def start(self):
        if self.kind == "rendezvous":
            p = urllib.parse.urlsplit(self.url)
            self.p = subprocess.Popen(["docker", "run", "--rm", "-i", "--init", "--network", "host", "--memory", "768m", "--label", "mamload-gen=1", "-v", f"{WORK}:{WORK}:ro",
                                       "--entrypoint", "python", os.environ["LOADTEST_GEN_IMAGE"], os.path.join(WORK, "srt_rendezvous_send.py"), os.path.join(WORK, "emetteur.ts"),
                                       str(p.port), p.hostname, urllib.parse.parse_qs(p.query)["passphrase"][0], str(max(1, int(self.end - time.monotonic())))],
                                      stdout=subprocess.DEVNULL, stderr=self.log)
            return
        if self.kind:                                        # --streams : clip déjà encodé, envoyé en boucle
            self.p = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-stream_loop", "-1", "-i", os.path.join(WORK, "emetteur.ts"),
                                       "-t", str(max(1, int(self.end - time.monotonic()))), "-map", "0:v", "-map", "0:a", "-c", "copy",
                                       "-bsf:a", "aac_adtstoasc", "-f", "flv", self.url],
                                      stdout=subprocess.DEVNULL, stderr=self.log)
            return
        self.p = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
                                   "-f", "lavfi", "-i", "sine=frequency=1000", "-t", str(max(1, int(self.end - time.monotonic()))), "-c:v", "libx264",
                                   "-preset", "veryfast", "-b:v", "3M", "-maxrate", "3M", "-bufsize", "6M", "-g", "50", "-pix_fmt", "yuv420p",
                                   "-c:a", "aac", "-b:a", "128k", "-f", "mpegts", self.url], stdout=subprocess.DEVNULL, stderr=self.log)

    def poll(self):
        code = self.p.poll()
        if code is not None and not self.stopping and not halted() and time.monotonic() < self.end - 15 and self.restarts < 200:
            self.restarts += 1
            log(f"émetteur {self.kind or 'srt'} arrêté (code {code}) : reconnexion n° {self.restarts}")
            self.start()
            return None
        return code

    def terminate(self):
        self.stopping = True
        self.p.terminate()


def ingest_monitor():
    """Relevé des enregistrements toutes les 5 s, puis attente de la finalisation (média indexé, proxy prêt)."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    final_deadline, settled = None, {}
    while True:
        now = time.monotonic()
        st, lst = c.json("GET", "/ingest/recordings?limit=100")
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
            if r["id"] in settled:                                # proxy déjà prêt : plus relu
                row.update(settled[r["id"]])
            elif r.get("asset_id"):
                st2, a = c.json("GET", f"/assets/{r['asset_id']}")
                if st2 == 200:
                    p = next((d for d in a.get("derivatives", []) if d["kind"] == "proxy"), None)
                    row["proxy"] = p and p["status"]
                    row["encoder"] = p and (p.get("encoder") or {}).get("mode")
                    row["asset_status"] = a["status"]
                    if row["proxy"] in ("ready", "failed") and r["status"] in ("completed", "failed"):
                        settled[r["id"]] = {k: row[k] for k in ("proxy", "encoder", "asset_status")}
            ingest_rows.append(row)
        senders_done = all(p.poll() is not None for p in senders) and senders
        if senders_done and final_deadline is None:
            final_deadline = now + 600
        finished = recs and all(r["status"] in ("completed", "failed") for r in recs) and all(
            x.get("proxy") in ("ready", "failed") for x in ingest_rows[-len(recs):] if x["status"] == "completed")
        if (final_deadline and (finished or now > final_deadline)) or stopped():
            break
        time.sleep(5 if PLAN.duration < 3600 else 15)
    for s in sources:                                            # écoute arrêtée (sources de test)
        c.json("PATCH", f"/ingest/sources/{s['id']}", {"enabled": False})


# --- Utilisateurs virtuels ---------------------------------------------------------------------------------------
actions, act_lock = [], threading.Lock()
active = [0]
VUS_DONE = [0.0]                                  # instant où le dernier utilisateur virtuel s'est arrêté
ACTIONS = [("liste", 22), ("recherche", 18), ("recherche métadonnées", 12), ("filtre", 10), ("fiche", 18), ("métadonnées", 4), ("versions", 2), ("lecture", 12),
           ("dossiers", 5), ("jobs", 5), ("ingest", 4)]
NAMES, WEIGHTS = zip(*ACTIONS)
# Utilisateurs qui travaillent (--workers) : écritures dans le dossier de test, avec la consultation qui les entoure.
WORK_ACTIONS = [("liste", 15), ("recherche", 15), ("recherche métadonnées", 10), ("champs : écriture", 10), ("fiche", 12), ("création sous-dossier", 6), ("subclip : création", 18),
                ("subclip : suppression", 6), ("métadonnées : écriture", 18), ("dossiers", 10)]
WNAMES, WWEIGHTS = zip(*WORK_ACTIONS)
created_lock = threading.Lock()


def is_worker(i: int) -> bool:
    """Utilisateurs qui travaillent répartis parmi tous les indices : présents pendant toute la montée et l'arrêt."""
    return A.workers > 0 and (i * A.workers) // A.users != ((i + 1) * A.workers) // A.users


def wanted(i: int) -> bool:
    """L'utilisateur i doit-il être actif maintenant ? (les plus grands indices partent en premier)"""
    return not halted() and i < PLAN.at(time.monotonic() - T0)[0]


def vu(i: int):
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
    # Comme l'interface : vignette demandée seulement si la liste l'annonce prête (thumbnail_ready), lecture du proxy
    # seulement si la fiche l'a montré prêt (dérivé « proxy » à l'état ready) ; jamais de 404 provoqués par le test.
    thumbs, proxies, sizes = set(), set(), {}
    worker = is_worker(i)
    durations, my_clips, my_folders, n_folders = {}, [], [], [0]   # médias de test indexés (durée), mes créations

    def forget(path):
        """Média supprimé entre-temps (fin d'un workflow) : l'utilisateur ne le redemande plus."""
        aid = path.split("?")[0].split("/")[2] if path.startswith("/assets/") else None
        thumbs.discard(aid)
        proxies.discard(aid)
        durations.pop(aid, None)
        ids[:] = [x for x in ids if x != aid]

    def send(name, method, path, body, ok=(200, 201, 204)):
        t0 = time.monotonic()
        try:
            st, payload = c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                                    headers={"Content-Type": "application/json"})
        except OSError as exc:
            rec(i, name, 0, t0, 0, type(exc).__name__)
            return 0, None
        rec(i, name, st, t0, len(payload), None if st < 400 else payload[:120].decode(errors="replace"))
        if st == 404:
            forget(path)
        return st, (json.loads(payload) if st in ok and payload else None)

    def get(name, path, headers=None):
        t0 = time.monotonic()
        try:
            st, payload = c.request("GET", path, headers=headers)
        except OSError as exc:
            rec(i, name, 0, t0, 0, type(exc).__name__)
            return 0, None
        rec(i, name, st, t0, len(payload), None if st < 400 else payload[:120].decode(errors="replace"))
        if st == 404:
            forget(path)
        return st, payload

    try:
        while wanted(i):
            name = rnd.choices(WNAMES, WWEIGHTS)[0] if worker else rnd.choices(NAMES, WEIGHTS)[0]
            if name == "liste":
                st, p = get(name, f"/assets?folder_id={rnd.choice(FOLDERS)}&sort=newest&limit=24")
                if st == 200:
                    items = json.loads(p)["items"]
                    ids = [a["id"] for a in items] or ids
                    thumbs.update(a["id"] for a in items if a.get("thumbnail_ready"))
            elif name == "création sous-dossier":
                parents = FOLDERS + [f for f, depth in my_folders if depth < 3]
                parent = rnd.choice(parents)
                depth = 1 if parent in FOLDERS else dict(my_folders)[parent] + 1
                n_folders[0] += 1
                st, f = send(name, "POST", "/folders", {"name": f"LT {i:03d}-{n_folders[0]:03d} {secrets.token_hex(2)}",
                                                        "parent_id": parent})
                if st == 201 and f:
                    my_folders.append((f["id"], depth))
                    with created_lock:
                        CREATED["folders"].append(f["id"])
                    save_created()
            elif name == "subclip : création" and durations:
                aid = rnd.choice(sorted(durations))
                dur = durations[aid]
                tc_in = round(rnd.uniform(0, max(0.0, dur - 2.0)), 2)
                tc_out = round(min(dur, tc_in + rnd.uniform(1.0, 10.0)), 2)
                st, clip = send(name, "POST", f"/assets/{aid}/subclips",
                                {"title": f"LOADTEST extrait {rnd.choice(WORDS)}", "tc_in": tc_in, "tc_out": tc_out})
                if st == 201 and clip:
                    my_clips.append(clip["id"])
            elif name == "subclip : suppression" and my_clips:
                send(name, "DELETE", f"/subclips/{my_clips.pop(rnd.randrange(len(my_clips)))}", None)
            elif name == "métadonnées : écriture" and durations:
                aid = rnd.choice(sorted(durations))
                send(name, "PUT", f"/assets/{aid}/metadata", {"items": [
                    {"key": "Émission", "value": rnd.choice(WORDS)},
                    {"key": "Journaliste", "value": f"loadtest-op-{i % OPS + 1:02d}"},
                    {"key": "Mots-clés", "value": ", ".join(rnd.sample(SEARCHES, min(3, len(SEARCHES))))},
                    {"key": "Note", "value": f"révision {rnd.randrange(10**6)}"}]})
            elif name == "recherche métadonnées":
                get(name, metadata_search(rnd))
            elif name == "champs : écriture" and durations:
                send(name, "PUT", f"/assets/{rnd.choice(sorted(durations))}/fields", {"fields": random_fields(rnd)})
            elif name == "recherche":
                get(name, "/assets?" + urllib.parse.urlencode({"q": rnd.choice(SEARCHES), "limit": 24}))
            elif name == "filtre":
                get(name, "/assets?" + urllib.parse.urlencode({"type": "video", "status": rnd.choice(["indexed", "processing"]),
                                                                 "sort": rnd.choice(["title", "newest"]), "limit": 24}))
            elif name == "fiche" and ids:                        # détail : métadonnées techniques et personnalisées
                aid = rnd.choice(ids)
                st, p = get(name, f"/assets/{aid}")
                if st == 200:
                    detail = json.loads(p)
                    ready = next((d for d in detail.get("derivatives", []) if d.get("kind") == "proxy" and d.get("status") == "ready"), None)
                    if ready:
                        proxies.add(aid)
                        sizes[aid] = ready.get("size_bytes") or 0
                    if (detail.get("duration_seconds") or detail.get("duration")) and not detail.get("clip"):   # indexé, pas déjà un subclip
                        durations[aid] = float(detail.get("duration_seconds") or detail.get("duration"))
            elif name == "métadonnées":                          # schéma des métadonnées descriptives (fiche)
                get(name, "/metadata-fields")
            elif name == "versions" and ids:
                get(name, f"/assets/{rnd.choice(ids)}/versions")
            elif name == "lecture" and (thumbs or proxies):
                if media_token is None:
                    t0 = time.monotonic()
                    try:
                        st, p = c.json("POST", "/auth/media-token")
                    except OSError as exc:
                        st, p = 0, None
                    rec(i, "jeton média", st, t0, 0)
                    media_token = p["token"] if st == 200 else None
                if media_token:
                    aid = rnd.choice(sorted(proxies or thumbs))
                    q = "?access=" + urllib.parse.quote(media_token)
                    if aid in thumbs:
                        get("lecture : vignette", f"/assets/{aid}/thumbnail{q}")
                    st = None
                    if aid in proxies:
                        st, _ = get("lecture : proxy (1er Mo)", f"/assets/{aid}/proxy{q}", {"Range": "bytes=0-1048575"})
                    if st == 401:
                        media_token = None
                    elif st == 206 and sizes.get(aid, 0) > 2097152:      # petit proxy (subclip) : rien après 2 Mio
                        get("lecture : proxy (saut)", f"/assets/{aid}/proxy{q}", {"Range": "bytes=2097152-3145727"})
            elif name == "dossiers":
                get(name, "/folders")
            elif name == "jobs":
                get(name, "/jobs?limit=50")
            elif name == "ingest":
                get(name, "/ingest/recordings?limit=25")
            end_think = time.monotonic() + rnd.uniform(*THINK)       # temps de réflexion, interrompu si l'on doit partir
            while time.monotonic() < end_think and wanted(i):
                time.sleep(min(0.25, max(0.0, end_think - time.monotonic())))
    finally:
        with act_lock:
            active[0] -= 1


def rec(i, name, status, t0, size, err=None):
    now = time.monotonic()
    with act_lock:
        actions.append((round(t0 - T0, 3), i, name, status, round((now - t0) * 1000, 1), size, phase(t0), err))


timeline = []
health_rows = []                                  # (t, statut, ms) : sonde /health indépendante des utilisateurs


def sampler():
    """Utilisateurs actifs et CPU du générateur (ce processus) toutes les 2 s."""
    last = (time.monotonic(), sum(os.times()[:2]))
    while not (VUS_DONE[0] and time.monotonic() > VUS_DONE[0] + 5) and not stopped():
        time.sleep(2)
        now, cpu = time.monotonic(), sum(os.times()[:2])
        gen = 100 * (cpu - last[1]) / max(0.001, now - last[0])
        last = (now, cpu)
        timeline.append((round(now - T0, 1), active[0], round(gen, 1)))


def watchdog():
    """Arrêt d'urgence : le serveur ne répond plus à /health (N sondes d'affilée, délai 5 s chacune)."""
    fails = 0
    while not (VUS_DONE[0] and time.monotonic() > VUS_DONE[0] + 5) and not stopped():
        t0 = time.monotonic()
        try:
            conn = connect(5)
            conn.request("GET", "/health")
            st = conn.getresponse().status
            conn.close()
        except (OSError, http.client.HTTPException):
            st = 0
        ms = round((time.monotonic() - t0) * 1000, 1)
        health_rows.append((round(t0 - T0, 1), st, ms))
        fails = 0 if st == 200 else fails + 1
        if fails >= A.health_fails:
            halt(f"URGENCE : /health sans réponse correcte {fails} fois d'affilée (serveur saturé ou tombé)", emergency=True)
        time.sleep(max(0.0, 2 - (time.monotonic() - t0)))


def breaker():
    """Point de rupture : fenêtre glissante de 20 s, évaluée toutes les 10 s ; deux dépassements d'affilée."""
    strikes, first = 0, None
    while not halted() and time.monotonic() < END:
        time.sleep(10)
        now = time.monotonic() - T0
        with act_lock:                                       # requêtes TERMINÉES dans la fenêtre (début + durée)
            win = [r for r in actions[-20000:] if now - 20 <= r[0] + r[4] / 1000 < now and r[2] != "connexion"]
            users_active = active[0]
        users = PLAN.at(now)[0]
        # blocage : presque plus de réponses alors que des utilisateurs attendent (débit < 5 % du nominal ~0,5 req/s
        # par utilisateur) ; sans cette règle, un arrêt net ne produit aucune réponse donc aucun dépassement mesurable
        stalled = users_active >= 20 and len(win) < 0.025 * users_active * 20
        if len(win) < 20 and not stalled:
            continue
        lat = sorted(r[4] for r in win) or [float("inf")]
        p95 = lat[int(0.95 * (len(lat) - 1))]
        err = 100 * sum(1 for r in win if r[3] == 0 or r[3] >= 500) / max(1, len(win))   # 5xx et délais (404 exclus)
        bad = stalled or err > A.abort_error_pct or p95 > A.abort_p95_ms
        if A.profile != "stress":                                # autres profils : seulement la protection (erreurs massives)
            bad = stalled or err > 50
        strikes = strikes + 1 if bad else 0
        first = (first or (users, round(p95) if p95 != float("inf") else None, round(err, 1))) if bad else None
        if strikes >= 2:
            HALT["breakpoint"] = {"users": first[0], "p95_ms": first[1], "error_pct": first[2], "t": round(now),
                                  "stalled": stalled}
            what = "blocage (presque plus de réponses)" if stalled else f"p95 {first[1]} ms, erreurs 5xx/délais {first[2]} %"
            halt(f"point de rupture à ~{first[0]} utilisateurs ({what})"
                 if A.profile == "stress" else f"protection : {what}", emergency=stalled)


def controller():
    """Démarre les utilisateurs voulus par le plan ; chaque utilisateur s'arrête seul quand il n'est plus voulu."""
    threads = {}
    while not halted() and time.monotonic() < END:
        target = PLAN.at(time.monotonic() - T0)[0]
        for i in range(target):
            th = threads.get(i)
            if th is None or not th.is_alive():
                threads[i] = threading.Thread(target=vu, args=(i,), daemon=True)
                threads[i].start()
        time.sleep(0.2)
    for th in list(threads.values()):
        th.join()
    save_created()
    VUS_DONE[0] = time.monotonic()


workflow_rows, workflow_lock = [], threading.Lock()
master_rows = []

SRT = "1\n00:00:01,000 --> 00:00:03,000\nPremière ligne\n\n2\n00:00:04,000 --> 00:00:06,500\nDeuxième sous-titre\nsur deux lignes\n"
AS11_META = {"originator": "Theia", "distributor": "Theia", "copyright_year": "2026", "contact_email": "test@example.com", "contact_phone": "0100000000"}


def master_cases(clips: list) -> list:
    """(nom, briques après le déclencheur, média de départ) : clips = [(id, ID court)] de médias de 10 s."""
    first, codes = clips[0][0], [c[1] for c in clips]
    out = [(f, [("media.master", {"format": f, **(AS11_META if f == "as11_dpp" else {})}), ("media.checksum", {"source": "last", "algo": "md5", "mode": "compute"})], first)
           for f in ("avci100", "avci50", "as11_dpp", "avid_avci100", "j2k", *(() if SFTP_TARGET else ("avid_dnxhd120", "imf", "dcp")))]
    known, out = out, []                                    # les plus longs, déjà mesurés, à la fin du tour
    md5 = ("media.checksum", {"source": "last", "algo": "md5", "mode": "compute"})
    out.append(("avci100 comparé", [("media.master", {"format": "avci100", "scan": "progressive"}), ("media.compare", {"mode": "visual", "ssim_min": 0.9})], first))
    for fmt in ("prores", "dnxhr", "h264", "xdcam"):
        out.append((f"assembler {fmt}", [("media.assemble", {"mode": "list", "assets": " ".join(codes[1:3]), "gap": 1, "format": fmt}),
                                         ("media.qc", {"source": "last"})], first))
    events = "".join(f"{n:03d}  AX       V     C        00:00:0{n}:00 00:00:0{n + 2}:00 01:00:0{2 * (n - 1)}:00 01:00:0{2 * n}:00\n* FROM CLIP NAME: {code}\n\n"
                     for n, code in enumerate(codes[:3], 1))
    if SFTP_TARGET:                                         # paquets livrés dans un dossier ; « entrees » est surveillé par un autre workflow
        send = lambda sub: ("delivery.send", {"target_id": SFTP_TARGET, "source": "last", "subdir": sub, "conflict": "overwrite"})   # noqa: E731
        out += [("livrer IMF", [("media.master", {"format": "imf"}), md5, send("imf")], first),
                ("livrer DCP", [("media.master", {"format": "dcp"}), md5, send("dcp")], first),
                ("livrer Avid", [("media.master", {"format": "avid_dnxhd120"}), md5, send("Avid MediaFiles/MXF/1")], first),
                ("livrer vers le watch folder", [("media.master", {"format": "avci50"}), send("entrees")], clips[1][0])]
    if A.wf_teletext:
        out.insert(0, ("Teletext vers STL", ("ts", A.wf_teletext.partition(",")[0]), None))
    out.insert(0, ("LUT .ale sur un projet", ("ale", ""), None))
    return [("assembler EDL", ("edl", "TITLE: LOADTEST\nFCM: NON-DROP FRAME\n\n" + events), None), ("sous-titres STL, SCC, TTML", ("srt", SRT), None), *out, *known]


def sftp_target(c):
    """Destination « LOADTEST » ajoutée aux destinations en place (secrets des autres conservés), puis workflow qui surveille « entrees »."""
    global SFTP_TARGET
    host, port = A.wf_sftp.rsplit(":", 1)
    mine = {"id": "loadtest", "name": "LOADTEST SFTP", "kind": "sftp", "host": host, "port": int(port), "username": "theia", "secret": os.environ["LOADTEST_SFTP_PW"],
            "base_path": "/depot"}
    st, cur = c.json("GET", "/settings/delivery-targets")
    assert st == 200, (st, cur)
    others = [{k: v for k, v in t.items() if k not in ("secret_set", "used_by")} for t in cur["items"] if t["id"] != "loadtest"]
    st, r = c.json("PUT", "/settings/delivery-targets", {"items": [*others, mine]})
    assert st == 200, (st, r)
    TARGET_SET.append(others)
    st, r = c.json("POST", "/settings/delivery-targets/loadtest/test")
    mine["host_key"] = r.get("host_key")
    st, r = c.json("PUT", "/settings/delivery-targets", {"items": [*others, mine]})
    st, r = c.json("POST", "/settings/delivery-targets/loadtest/test")
    master_rows.append({"case": "destination SFTP : tester", "status": "succeeded" if r.get("ok") else "failed", "message": r.get("message")})
    if not r.get("ok"):
        return None
    SFTP_TARGET = "loadtest"
    st, wf = c.json("POST", "/workflows", {"name": f"LOADTEST watch SFTP {secrets.token_hex(2)}", "description": "", "enabled": True, "graph": {
        "nodes": [_n("t", "folder.watch", 0, 0, place="remote", target_id="loadtest", path="entrees", stable_seconds=10, interval_seconds=30, target="object",
                     folder_id=FOLDER, sidecar="none"), _n("c", "media.checksum", 200, 0, source="original", algo="md5", mode="compute"), _n("e", "end", 400, 0, outcome="success")],
        "edges": [_e("t", "c"), _e("c", "e")]}})
    if st != 201:
        master_rows.append({"case": "watch folder SFTP", "status": f"workflow refusé ({st})", "error": str(wf)[:300]})
        return None
    CREATED["workflows"].append(wf["id"])
    save_created()
    return wf["id"]


def sftp_done(c, watch):
    """Jobs du watch folder relevés ; workflow puis destination retirés, les autres destinations inchangées."""
    if watch:
        st, runs = c.json("GET", f"/workflow-runs?workflow_id={watch}&limit=50")
        for r in (runs.get("items") or []) if st == 200 else []:
            master_rows.append({"case": "watch folder SFTP", "status": r["status"], "message": (r.get("asset") or {}).get("title") or r.get("asset_title")})
        if st != 200 or not runs.get("items"):
            master_rows.append({"case": "watch folder SFTP", "status": "aucun job" if st == 200 else f"http {st}"})
        for _ in range(12):
            if c.request("DELETE", f"/workflows/{watch}")[0] in (204, 404):
                break
            time.sleep(5)
    global SFTP_TARGET
    SFTP_TARGET = ""
    if TARGET_SET:
        st, cur = c.json("GET", "/settings/delivery-targets")
        keep = [{k: v for k, v in t.items() if k not in ("secret_set", "used_by")} for t in cur["items"] if t["id"] != "loadtest"]
        for _ in range(12):
            st, r = c.json("PUT", "/settings/delivery-targets", {"items": keep})
            if st == 200:
                break
            time.sleep(5)
        log(f"destination SFTP de test retirée ({st}), {len(keep)} autre(s) en place")


def ale_case(c, turn: int) -> dict:
    """Projet Resolve d'essai et liste de plans Avid (.ale) jointe comme une LUT, puis relue."""
    project = os.path.join(WORK, f"loadtest-{turn}.drp")
    with zipfile.ZipFile(project, "w") as z:
        z.writestr("project.xml", "<Project/>")
    ale = os.path.join(WORK, f"loadtest-{turn}.ale")
    with open(ale, "w") as f:
        f.write("Heading\nFIELD_DELIM\tTABS\nVIDEO_FORMAT\t1080\nFPS\t25\n\nColumn\nName\tTracks\tStart\tEnd\n\nData\nPLAN1\tV\t01:00:00:00\t01:00:05:00\n")
    body, ctype = multipart({"title": f"LOADTEST projet {turn}", "folder_id": FOLDER}, "file", project)
    st, raw = c.request("POST", "/assets", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=60)
    if st != 201:
        return {"status": f"projet refusé ({st})", "error": raw[:200].decode(errors="replace")}
    pid = json.loads(raw)["id"]
    CREATED["assets"].append(pid)
    save_created()
    body, ctype = multipart({}, "file", ale)
    st, raw = c.request("POST", f"/assets/{pid}/luts", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=60)
    ok, listed = st == 201, c.json("GET", f"/assets/{pid}/attachments")
    return {"status": "succeeded" if ok and ".ale" in json.dumps(listed[1]) else "failed", "message": f"LUT {st}", "error": None if ok else raw[:200].decode(errors="replace")}


SFTP_TARGET, TARGET_SET = "", []


def master_load():
    """--wf-masters : chaque format de livraison à tour de rôle, un job à la fois, sur des médias de 10 s ; tour complet, puis un autre."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    clips: list = []
    while len(clips) < 3 and time.monotonic() < END and not halted() and not stopped():
        time.sleep(5)
        with media_lock:
            ready = [m["asset_id"] for m in media_rows if m.get("asset_id") and m.get("index_status") == "indexed"]
        for aid in ready:
            if aid not in [x[0] for x in clips]:
                st, a = c.json("GET", f"/assets/{aid}")
                if st == 200 and 0 < float(a.get("duration_seconds") or 0) <= 12:
                    clips.append((aid, a["code"]))
    if len(clips) < 3:
        log("fichiers maîtres : moins de 3 médias de 10 s, scénario écarté")
        return
    watch = None
    if A.wf_sftp:
        try:
            watch = sftp_target(c)
        except (AssertionError, OSError, KeyError) as exc:
            master_rows.append({"case": "destination SFTP : tester", "status": "failed", "error": str(exc)[:300]})
    turn = 0
    while time.monotonic() < END and not halted() and not stopped():
        turn += 1
        for name, bricks, aid in [x for x in master_cases(clips) if re.search(A.wf_cases, x[0])]:
            if time.monotonic() > END or halted() or stopped():
                break
            if aid is None:                                 # l'EDL ou les sous-titres sont déposés comme un média, puis donnés au workflow
                kind, text = bricks
                if kind == "ale":
                    master_rows.append({"case": name, "turn": turn, **ale_case(c, turn)})
                    continue
                path = text if kind == "ts" else os.path.join(WORK, f"loadtest-{turn}.{kind}")
                if kind != "ts":
                    with open(path, "w") as f:
                        f.write(text)
                body, ctype = multipart({"title": f"LOADTEST {kind} {turn}", "folder_id": FOLDER}, "file", path)
                st, raw = c.request("POST", "/assets", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=120)
                if st != 201:
                    master_rows.append({"case": name, "status": f"dépôt refusé ({st})", "error": raw[:200].decode(errors="replace")})
                    continue
                up = json.loads(raw)
                CREATED["assets"].append(up["id"])
                save_created()
                if kind == "edl":
                    aid, bricks = up["id"], [("media.assemble", {"mode": "edl", "format": "h264"}), ("media.qc", {"source": "last"})]
                elif kind == "ts":
                    for _ in range(60):                     # attendre l'analyse du fichier
                        if c.json("GET", f"/assets/{up['id']}")[1].get("status") in ("indexed", "failed"):
                            break
                        time.sleep(3)
                    aid, bricks = up["id"], [("media.subtitles", {"mode": "convert", "sub_source": "video", "page": A.wf_teletext.partition(",")[2], "format": f}) for f in ("srt", "stl")]
                else:
                    aid, bricks = clips[0][0], [("media.subtitles", {"mode": "convert", "sub_source": "asset", "sub_asset": up["id"], "format": f}) for f in ("stl", "scc", "ttml")]
            chain = [_n("t", "manual", 0, 0), *(_n(f"b{i}", b, 200 * i, 0, **p) for i, (b, p) in enumerate(bricks, 1)), _n("e", "end", 200 * len(bricks) + 200, 0, outcome="success")]
            ports = {"media.compare": ("same", "different"), "media.qc": ("pass", "fail")}
            links = [_e("t", "b1"), *(_e(f"b{i}", f"b{i + 1}" if i < len(bricks) else "e", port) for i, (b, _) in enumerate(bricks, 1) for port in ports.get(b, ("out",)))]
            row = {"case": name, "turn": turn, "started": round(time.monotonic() - T0, 1)}
            master_rows.append(row)
            try:
                st, wf = c.json("POST", "/workflows", {"name": f"LOADTEST {name} {turn} {secrets.token_hex(2)}", "description": "", "enabled": True,
                                                       "graph": {"nodes": chain, "edges": links}})
                if st != 201:
                    row.update(status=f"workflow refusé ({st})", error=str(wf)[:300])
                    continue
                CREATED["workflows"].append(wf["id"])
                save_created()
                st, r = c.json("POST", f"/workflows/{wf['id']}/runs", {"asset_id": aid})
                if st != 201:
                    row.update(status=f"lancement refusé ({st})", error=str(r)[:300])
                    continue
                rid, limit = r["id"], time.monotonic() + 1500
                c.json("PATCH", f"/workflow-runs/{rid}", {"priority": "urgent"})   # la file de la charge ne doit pas retarder les cas
                while time.monotonic() < limit and not stopped():
                    time.sleep(3)
                    try:
                        st, r = c.json("GET", f"/workflow-runs/{rid}")
                    except OSError:
                        continue
                    if st == 200 and r["status"] in ("succeeded", "failed", "cancelled"):
                        break
                else:
                    c.json("POST", f"/workflow-runs/{rid}/cancel")
                steps = r.get("steps") or []
                bad = next((s for s in steps if s["status"] == "failed"), None)
                row.update(status=r.get("status"), seconds=round(time.monotonic() - T0 - row["started"], 1),
                           message=" | ".join(str((s.get("output") or {}).get("message") or "")[:200] for s in steps if s["status"] == "succeeded"),
                           error=(bad.get("error") or "")[:300] if bad else None)
                for _ in range(6):
                    if c.request("DELETE", f"/workflows/{wf['id']}")[0] in (204, 404):
                        break
                    time.sleep(3)
            except OSError as exc:
                row.update(status="réseau", error=str(exc)[:200])
        if A.wf_cases:
            if watch:
                time.sleep(90)                              # dernier fichier livré : vu, stable, importé
            break
    sftp_done(c, watch)
    log(f"fichiers maîtres : {len(master_rows)} job(s), {sum(r.get('status') == 'succeeded' for r in master_rows)} réussi(s), {turn} tour(s)")


def workflow_load():
    """--workflows N : N jobs du workflow principal en même temps sur les médias de test indexés, relancés au fur et
    à mesure jusqu'à la fin de la charge ; puis --wf-drain s pour finir, et annulation des derniers."""
    c = Client()
    c.login("loadtest-admin", ADMIN_PW)
    inflight = {}                                            # run_id → ligne
    rnd = random.Random(7)
    durations: dict = {}                                     # asset → durée (s), pour les subclips

    def subclip_for(aid):
        """Subclip de 5 à 20 s créé sur le média (workflow sur un segment) ; None si impossible (durée inconnue, refus)."""
        if aid not in durations:
            st, a = c.json("GET", f"/assets/{aid}")
            durations[aid] = float(a.get("duration_seconds") or 0) if st == 200 else 0
        d = durations[aid]
        if d < 6:
            return None
        length = min(d - 0.5, rnd.uniform(5, 20))
        tc_in = round(rnd.uniform(0, max(0.0, d - length - 0.1)), 3)
        st, clip = c.json("POST", f"/assets/{aid}/subclips", {"title": f"LOADTEST wf {secrets.token_hex(2)}",
                                                              "tc_in": tc_in, "tc_out": round(tc_in + length, 3)})
        return clip if st == 201 else None

    def ready_assets():
        with media_lock:
            return [m["asset_id"] for m in media_rows if m.get("asset_id") and m.get("index_status") == "indexed"]

    def poll():
        for rid, row in list(inflight.items()):
            try:
                st, r = c.json("GET", f"/workflow-runs/{rid}")
            except OSError:
                continue
            # Seuls les états finaux libèrent une place (l'état « pending » d'un job qui attend son tour en est un
            # actif : le compter comme fini relançait un job toutes les 5 s, constaté au premier essai).
            if st != 200 or r["status"] not in ("succeeded", "failed", "cancelled"):
                continue
            row.update(status=r["status"], ended=round(time.monotonic() - T0, 1), steps_done=r.get("steps_done"))
            row["seconds"] = round(row["ended"] - row["started"], 1)
            failed = [s for s in r.get("steps") or [] if s["status"] == "failed"]
            if failed:
                row["failed_brick"], row["error"] = failed[0]["label"], (failed[0].get("error") or "")[:300]
            inflight.pop(rid)

    deadline = max(END, T0 + 60)
    while time.monotonic() < deadline and not halted() and not stopped():
        assets = ready_assets()
        while assets and len(inflight) < A.workflows:
            if A.media_seconds > 60:                        # médias longs : un job chacun, comparable d'une version à l'autre
                assets = [a for a in assets if a not in {r["asset_id"] for r in workflow_rows}]
                if not assets:
                    break
            if A.long_media:                                # médias longs : un seul job chacun, lancé dès qu'ils sont prêts
                with media_lock:
                    longs = {m["asset_id"] for m in media_rows if m.get("long")}
                fresh = [a for a in assets if a in longs and a not in {r["asset_id"] for r in workflow_rows}]
                assets_now = fresh or [a for a in assets if a not in longs]
                if not assets_now:
                    break
            else:
                longs, assets_now = set(), assets
            aid = rnd.choice(assets_now)
            clip = None
            if aid not in longs and A.wf_subclips > 0 and rnd.random() < A.wf_subclips:
                try:
                    clip = subclip_for(aid)
                except OSError:
                    clip = None
            t = time.monotonic()
            try:
                st, r = c.json("POST", f"/workflows/{WF['main']}/runs", {"subclip_id": clip["id"]} if clip else {"asset_id": aid})
            except OSError as exc:
                st, r = 0, {"detail": str(exc)}
            row = {"run_id": r.get("id") if st == 201 else None, "asset_id": aid, "subclip": bool(clip), "long": aid in longs,
                   "clip_seconds": round(clip["tc_out"] - clip["tc_in"], 1) if clip else None, "started": round(t - T0, 1),
                   "phase": phase(t - T0), "start_ms": round((time.monotonic() - t) * 1000, 1), "status": "launched" if st == 201 else f"http {st}"}
            with workflow_lock:
                workflow_rows.append(row)
            if st != 201:
                time.sleep(5)
                break
            inflight[row["run_id"]] = row
        poll()
        time.sleep(5)
    log(f"workflows : fin de la charge, {len(inflight)} job(s) encore en cours ({A.wf_drain} s pour finir)")
    limit = time.monotonic() + A.wf_drain
    while inflight and time.monotonic() < limit and not stopped():
        poll()
        time.sleep(5)
    for rid, row in list(inflight.items()):
        c.json("POST", f"/workflow-runs/{rid}/cancel")
        row.update(status="cancelled (fin du test)", ended=round(time.monotonic() - T0, 1))
    for _ in range(12):                                     # suppression : refusée tant qu'une exécution tourne encore
        left = [w for w in WF.values() if c.request("DELETE", f"/workflows/{w}")[0] not in (204, 404)]
        if not left:
            break
        time.sleep(5)
    log(f"workflows : {len(workflow_rows)} job(s) lancés, workflows de test supprimés")


feature_rows: list = []


def sftp_ready():
    """Destination SFTP de test, attendue 10 min : elle est posée quand trois médias courts sont prêts."""
    limit = time.monotonic() + 600
    while A.wf_sftp and not SFTP_TARGET and time.monotonic() < min(limit, END) and not halted() and not stopped():
        time.sleep(3)
    return SFTP_TARGET


def features_load():
    """--features N : tour des fonctions (features.py) toutes les N secondes, tant qu'il reste de quoi en finir un."""
    from features import Tour
    shorts = [f for f in media_files if media_seconds(f) <= 30] or media_files
    tour = Tour({"client": Client, "admin_pw": ADMIN_PW, "op_pw": OP_PW, "folder": FOLDER, "created": CREATED, "save": save_created, "multipart": multipart,
                 "work": WORK, "stop": lambda: halted() or stopped(), "log": log, "source": lambda: sources[tour.turn % len(sources)]["id"] if sources else None,   # une autre source à chaque tour
                 "target": sftp_ready, "show": A.feature_show, "big": lambda: max((f for f in media_files if os.path.getsize(f) < 400 * 1024 ** 2), key=os.path.getsize), "clip": lambda n=0: shorts[n % len(shorts)]})
    tour.rows = feature_rows
    begin = time.monotonic()
    while not halted() and not stopped() and (tour.turn == 0 or time.monotonic() < END - 1800):
        t = time.monotonic()
        try:
            tour.once({fn for name, fn in tour.CHECKS if re.search(A.feature_cases, name)})
        except Exception as exc:                            # noqa: BLE001 — un tour perdu ne doit pas arrêter le test
            feature_rows.append({"check": "tour", "turn": tour.turn, "status": "échec", "detail": f"{type(exc).__name__} : {exc}"[:400]})
        log(f"tour des fonctions {tour.turn} : {sum(r['status'] == 'ok' for r in feature_rows if r['turn'] == tour.turn)} contrôle(s) réussi(s), "
            f"{[r['check'] for r in feature_rows if r['turn'] == tour.turn and r['status'] == 'échec']} en échec, "
            f"{[r['check'] for r in feature_rows if r['turn'] == tour.turn and r['status'] == 'écarté']} écarté(s), {time.monotonic() - t:.0f} s")
        if A.feature_cases:
            break
        while time.monotonic() < min(t + A.features, END) and not halted() and not stopped():
            time.sleep(2)
    log(f"tour des fonctions : {tour.turn} tour(s) en {time.monotonic() - begin:.0f} s")


log(f"départ : profil {A.profile}, durée prévue {PLAN.duration} s, réflexion {THINK[0]}–{THINK[1]} s")
bg = [threading.Thread(target=uploader), threading.Thread(target=media_tracker), threading.Thread(target=sampler),
      threading.Thread(target=watchdog), threading.Thread(target=breaker, daemon=True)]
if A.profile == "spike" and A.spike_uploads:
    bg.append(threading.Thread(target=spike_uploads))
if A.workflows:
    bg.append(threading.Thread(target=workflow_load))
    if A.wf_masters:
        bg.append(threading.Thread(target=master_load))
if A.features:
    bg.append(threading.Thread(target=features_load))
if A.ingests or A.streams:
    start_ingests()
    bg.append(threading.Thread(target=ingest_monitor))
for t in bg:
    t.start()
controller()
log("utilisateurs virtuels arrêtés ; arrêt des sources SRT et attente des finalisations")
for p in senders:
    if p.poll() is None:
        p.terminate()
for t in bg:
    if not t.daemon:
        t.join()

stop_reason = HALT["reason"] or ("limite de stockage" if stopped() else None)

# --- Résultats ---------------------------------------------------------------------------------------------------
with open(os.path.join(A.out, "actions.csv"), "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["t", "vu", "action", "status", "ms", "bytes", "phase", "error"])
    w.writerows(actions)
for name, rows in (("media.csv", media_rows), ("ingest.csv", ingest_rows), ("workflows.csv", workflow_rows), ("features.csv", feature_rows)):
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


steady = [r for r in actions if r[6] in ("palier", "endurance")] or actions
summary = {"params": vars(A) | {"ops_accounts": OPS}, "start_wall": WALL0, "stop_reason": stop_reason,
           "overall": stats(actions, max(1, END - T0)), "steady": stats(steady, A.steady),
           "steady_by_action": {k: stats([r for r in steady if r[2] == k], A.steady) for k in sorted({r[2] for r in steady})},
           "all_by_action": {k: stats([r for r in actions if r[2] == k], max(1, END - T0)) for k in sorted({r[2] for r in actions})},
           "errors_sample": sorted({f"{r[2]} → {r[3]} {r[7] or ''}"[:200] for r in actions if r[3] == 0 or r[3] >= 400})[:30],
           "timeline": [], "max_active": max((a for _, a, _g in timeline), default=0), "media": media_rows,
           "ingest_final": {}, "profile": A.profile, "halt": HALT, "phases": [], "health": health_rows,
           "duration_s": round(min(time.monotonic(), max(END, VUS_DONE[0])) - T0, 1)}
for name in sorted({r[6] for r in actions}):
    rows_ = [r for r in actions if r[6] == name]
    t_in = [r[0] for r in rows_]
    span_ = max(1.0, max(t_in) - min(t_in))
    act_ = [a for t, a, *_ in timeline if min(t_in) <= t <= max(t_in)]
    hl = [h[2] for h in health_rows if min(t_in) <= h[0] <= max(t_in) and h[1] == 200]
    gen = [g for t, _a, g in timeline if min(t_in) <= t <= max(t_in) and g is not None]
    summary["phases"].append({"phase": name, "t0": round(min(t_in), 1), "t1": round(max(t_in), 1),
                              "users": max(act_) if act_ else None, **stats(rows_, span_),
                              "e5xx": sum(1 for r in rows_ if r[3] >= 500), "net_err": sum(1 for r in rows_ if r[3] == 0),
                              "health_p95": pct(hl, 95), "health_fail": sum(1 for h in health_rows if min(t_in) <= h[0] <= max(t_in) and h[1] != 200),
                              "generator_cpu_pct": round(max(gen), 1) if gen else None})
for s in range(0, int(max(END, VUS_DONE[0] or END) - T0) + 10, 10):
    win = [r for r in actions if s <= r[0] < s + 10]
    act = [a for t, a, _g in timeline if s <= t < s + 10]
    summary["timeline"].append({"t": s, "active": max(act) if act else 0, "per_s": round(len(win) / 10, 2),
                                "p95": pct([r[4] for r in win], 95), "errors": sum(1 for r in win if r[3] == 0 or r[3] >= 400)})
for r in ingest_rows:
    summary["ingest_final"][r["recording"]] = r
if A.workflows:
    done_ = [r for r in workflow_rows if r.get("seconds") is not None]
    by_status = {}
    for r in workflow_rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    fails = {}
    for r in workflow_rows:
        if r.get("failed_brick"):
            k = f"{r['failed_brick']} : {(r.get('error') or '')[:120]}"
            fails[k] = fails.get(k, 0) + 1
    summary["srt_reconnections"] = [s.restarts for s in senders]
    summary["workflows"] = {"concurrency": A.workflows, "whisper": A.wf_whisper, "launched": len(workflow_rows),
                            "by_status": by_status, "duration_s": {"p50": pct([r["seconds"] for r in done_], 50),
                                                                   "p95": pct([r["seconds"] for r in done_], 95),
                                                                   "max": max((r["seconds"] for r in done_), default=None)},
                            "start_ms_p95": pct([r["start_ms"] for r in workflow_rows], 95),
                            "failures": dict(sorted(fails.items(), key=lambda kv: -kv[1])[:15])}
    log(f"workflows : {summary['workflows']['launched']} lancés, {by_status}, durée p50 "
        f"{summary['workflows']['duration_s']['p50']} s, p95 {summary['workflows']['duration_s']['p95']} s")
if A.features:
    summary["features"] = feature_rows
if A.wf_masters:
    summary["masters"] = master_rows
with open(os.path.join(A.out, "summary.json"), "w") as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)
log(f"palier : {summary['steady']}")
for ph in summary["phases"]:
    log(f"  {ph['phase']:<16} {ph['users'] or 0:>5} utilisateurs  {ph['per_s'] or 0:>7.1f} req/s  p50 {ph['p50']}  "
        f"p95 {ph['p95']}  p99 {ph['p99']} ms  erreurs {ph['error_pct']} %  santé p95 {ph['health_p95']} ms  "
        f"générateur {ph['generator_cpu_pct']} % CPU")
if HALT["reason"]:
    log(f"arrêt : {HALT['reason']}")
