#!/usr/bin/env python3
"""Tests de pannes dans une pile JETABLE (projet « theiapannes »), à lancer sur une machine de traitement, jamais sur le manager.

    PANNES_TAG=<version> python3 scripts/pannes/pannes.py --out DOSSIER [--only redis,minio] [--media 4] [--seconds 45]

Pour chaque essai : N médias déposés et traités en même temps (index, vignette, proxy, workflow). Le premier essai est sans panne ;
les suivants coupent un ou deux services au milieu. Mesure : tout est-il fini sans intervention, et avec combien de retard ? La pile
et tout ce qu'elle a créé sont supprimés à la fin. Seuls les conteneurs du projet « theiapannes » sont arrêtés.
"""
import argparse
import base64
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
PROJECT, LABEL, PORT = "theiapannes", "theiapannes.ffmpeg-job", 18100
ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--only", default="")
ap.add_argument("--media", type=int, default=4)
ap.add_argument("--seconds", type=int, default=45)
ap.add_argument("--limit", type=int, default=720, help="durée maximale d'un essai (s)")
A = ap.parse_args()
TAG = os.environ["PANNES_TAG"]
WORK = tempfile.mkdtemp(prefix="theiapannes.", dir=os.path.expanduser("~"))
ENV = os.path.join(WORK, "env")
os.makedirs(A.out, exist_ok=True)


def log(m):
    print(time.strftime("[%H:%M:%S] ") + m, flush=True)


def sh(*a, check=True, timeout=600):
    r = subprocess.run(a, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(a)[:200]} : {r.stderr[-1500:]}")
    return r.stdout.strip()


def dc(*a, **k):
    return sh("docker", "compose", "-p", PROJECT, "--env-file", ENV, "-f", f"{ROOT}/docker-compose.yml",
              "-f", f"{ROOT}/scripts/pannes/compose.pannes.yml", *a, **k)


def cname(service):
    return f"{PROJECT}-{service}-1"


def jobs():
    return sh("docker", "ps", "-aq", "--filter", f"label={LABEL}").split()


def write_env():
    pw, s3, es = (secrets.token_urlsafe(24) for _ in range(3))
    values = {
        "PANNES_ENV": ENV, "PANNES_TAG": TAG, "MAM_ENV": "loadtest", "POSTGRES_USER": "pannes", "POSTGRES_PASSWORD": pw, "POSTGRES_DB": "pannes",
        "DATABASE_URL": f"postgresql+psycopg://pannes:{pw}@postgres:5432/pannes", "REDIS_URL": "redis://redis:6379/0",
        "S3_ENDPOINT_URL": "http://minio:9000", "S3_ACCESS_KEY": "pannes-access", "S3_SECRET_KEY": s3, "S3_BUCKET": "media", "S3_REGION": "us-east-1",
        "ES_URL": "http://elasticsearch:9200", "ES_USERNAME": "elastic", "ES_PASSWORD": es, "ES_INDEX_ALIAS": "mam-assets", "SEARCH_BACKEND": "elasticsearch",
        "LOG_FORMAT": "json", "LAUNCHER_TOKEN": secrets.token_urlsafe(24), "MOUNTER_TOKEN": secrets.token_urlsafe(24),
        "MAM_SECRET_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(), "DOCKER_GID": str(os.stat("/var/run/docker.sock").st_gid),
        "STORAGE_HOST_ROOT": f"{WORK}/storages", "DB_BACKUP_HOST_ROOT": f"{WORK}/DB_PGSQL",
        "FFMPEG_NVENC": "off", "FFMPEG_OPENCL": "off", "FFMPEG_WHISPER_GPU": "off", "FFMPEG_MAX_CONTAINERS": "4"}
    os.makedirs(f"{WORK}/storages")
    with open(ENV, "w") as fh:
        fh.write("".join(f"{k}={v}\n" for k, v in values.items()))
    os.chmod(ENV, 0o600)


class Api:
    token = None

    def __call__(self, method, path, body=None, ctype="application/json", timeout=20):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
        try:
            h = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            if body is not None:
                h["Content-Type"] = ctype
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
            c.request(method, path, body, h)
            r = c.getresponse()
            data = r.read()
            try:
                return r.status, json.loads(data) if data else None
            except ValueError:
                return r.status, None
        except (OSError, http.client.HTTPException) as exc:
            return 0, {"detail": str(exc)}
        finally:
            c.close()


api = Api()


def node(i, brick, x, **params):
    return {"id": i, "brick": brick, "params": params, "x": x, "y": 0}


def prepare():
    code = sh("docker", "exec", cname("api"), "python", "-m", "mam.cli", "setup-code").split()[-1]
    pw = secrets.token_urlsafe(18)
    st, r = api("POST", "/setup", {"username": "pannes", "password": pw, "setup_code": code})
    assert st == 201, (st, r)
    st, r = api("POST", "/auth/login", {"username": "pannes", "password": pw})
    assert st == 200, (st, r)
    api.token = r["access_token"]
    st, folder = api("POST", "/folders", {"name": "Pannes"})
    assert st == 201, (st, folder)
    nodes = [node("t", "manual", 0), node("tr", "media.transcode", 200, source="original", container="mp4", video_codec="h264", audio_codec="aac", resolution="720"),
             node("ck", "media.checksum", 400, source="original", algo="xxh64", mode="compute"),
             node("rw", "media.rewrap", 600, source="last", container="mov"), node("e", "end", 800, outcome="success")]
    ids = [n["id"] for n in nodes]
    st, wf = api("POST", "/workflows", {"name": "Pannes", "description": "", "enabled": True, "graph": {
        "nodes": nodes, "edges": [{"from": a, "port": "out", "to": b} for a, b in zip(ids, ids[1:])]}})
    assert st == 201, (st, wf)
    st, source = api("POST", "/ingest/sources", {"name": "Pannes SRT", "protocol": "srt", "folder_id": folder["id"], "max_duration_seconds": 600,
                                                 "max_bytes": 1024 ** 3, "config": {"port": 9000, "latency_ms": 200, "key_length": 16, "passphrase": PHRASE}})
    assert st == 201, (st, source)
    return folder["id"], wf["id"], source["id"]


def make_media():
    d = f"{WORK}/media"
    os.makedirs(d)
    os.chmod(d, 0o777)
    sh("docker", "run", "--rm", "--network", "none", "--entrypoint", "ffmpeg", "-v", f"{d}:/out", f"mam-media:{TAG}", "-v", "error",
       "-f", "lavfi", "-i", f"testsrc2=s=1920x1080:r=25:d={A.seconds}", "-f", "lavfi", "-i", f"sine=440:d={A.seconds}", "-c:v", "libx264",
       "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "/out/m.mp4")
    return open(f"{d}/m.mp4", "rb").read()


def upload(data, title, folder, timeout=120):
    pad = secrets.token_bytes(32)
    data = data + (len(pad) + 8).to_bytes(4, "big") + b"free" + pad          # boîte MP4 ignorée : contenu différent à chaque dépôt
    b = secrets.token_hex(12)
    head = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in (("title", title), ("folder_id", folder)))
    head += f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{title}.mp4"\r\nContent-Type: video/mp4\r\n\r\n'
    st, r = api("POST", "/assets", head.encode() + data + f"\r\n--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}", timeout)
    assert st == 201, (st, r)
    return r["id"]


def cut(*services, seconds, extra=None):
    """Arrêt brutal (SIGKILL), attente, redémarrage."""
    def run():
        for s in services:
            sh("docker", "kill", cname(s))
        if extra:
            extra()
        time.sleep(seconds)
        for s in services:
            sh("docker", "start", cname(s))
    return run


def kill_jobs():
    for j in jobs():
        sh("docker", "rm", "-f", j, check=False)


def network(*services, seconds):
    def run():
        net = f"{PROJECT}_default"
        for s in services:
            sh("docker", "network", "disconnect", "-f", net, cname(s))
        time.sleep(seconds)
        for s in services:
            sh("docker", "network", "connect", "--alias", s, net, cname(s))
    return run


def freeze(service, seconds):
    def run():
        sh("docker", "pause", cname(service))
        time.sleep(seconds)
        sh("docker", "unpause", cname(service))
    return run


WORKER = ("transcoder", "ffmpeg-launcher", "workflow", "ingest", "script-proxy")
CASES = {
    "temoin": ("aucune panne", None),
    "redis": ("Redis tué 30 s", cut("redis", seconds=30)),
    "minio": ("MinIO tué 40 s", cut("minio", seconds=40)),
    "minio-fige": ("MinIO figé 60 s (répond plus, sans être arrêté)", freeze("minio", 60)),
    "postgres": ("PostgreSQL tué 30 s", cut("postgres", seconds=30)),
    "transcoder": ("transcoder tué 5 s", cut("transcoder", seconds=5)),
    "lanceur": ("lanceur FFmpeg tué 5 s", cut("ffmpeg-launcher", seconds=5)),
    "workflow": ("moteur de workflows tué 10 s", cut("workflow", seconds=10)),
    "worker": ("worker entier tué 40 s, jobs FFmpeg compris", cut(*WORKER, seconds=40, extra=kill_jobs)),
    "reseau": ("réseau du worker coupé 45 s", network(*WORKER, seconds=45)),
}


CASES.update({
    "elastic": ("Elasticsearch tué 40 s", cut("elasticsearch", seconds=40)),
    "api": ("API tuée 20 s", cut("api", seconds=20)),
    "indexer": ("indexer tué 15 s", cut("indexer", seconds=15)),
    "search-sync": ("search-sync tué 20 s", cut("search-sync", seconds=20)),
    "ingest": ("ingest tué 10 s pendant un enregistrement", cut("ingest", seconds=10)),
    # Deux pertes en même temps
    "api+ingest": ("API et ingest tués 20 s pendant un enregistrement", cut("api", "ingest", seconds=20)),
    "elastic+sync": ("Elasticsearch et search-sync tués 30 s", cut("elasticsearch", "search-sync", seconds=30)),
    "redis+postgres": ("Redis et PostgreSQL tués 30 s", cut("redis", "postgres", seconds=30)),
    "minio+transcoder": ("MinIO et transcoder tués 30 s", cut("minio", "transcoder", seconds=30)),
    "workflow+lanceur": ("moteur de workflows et lanceur FFmpeg tués 15 s", cut("workflow", "ffmpeg-launcher", seconds=15)),
})
SENDER, PHRASE = f"{PROJECT}-srt", secrets.token_hex(12)


def start_srt(source):
    """Enregistrement SRT de 50 s ; l'émetteur se reconnecte seul, comme un encodeur de terrain."""
    st, r = api("POST", f"/ingest/sources/{source}/rec")
    assert st == 200, (st, r)
    sh("docker", "run", "-d", "--name", SENDER, "--network", f"{PROJECT}_default", "--cpus", "1", "--entrypoint", "sh", f"mam-media:{TAG}", "-c",
       "end=$(($(date +%s)+50)); while [ $(date +%s) -lt $end ]; do ffmpeg -nostdin -v error -re -f lavfi -i testsrc2=s=640x360:r=25 "
       "-t $((end-$(date +%s))) -c:v libx264 -preset ultrafast -g 25 -pix_fmt yuv420p -f mpegts 'srt://ingest:9000?mode=caller&latency=200000&pbkeylen=16&passphrase=" + PHRASE + "'; sleep 1; done")


def search_gap():
    """Fiches en base absentes de la recherche."""
    base = int(sh("docker", "exec", cname("postgres"), "psql", "-U", "pannes", "-d", "pannes", "-Atc", "select count(*) from assets", check=False) or -1)
    out = sh("docker", "exec", cname("elasticsearch"), "sh", "-c",
             'curl -s -m 5 -u elastic:$ELASTIC_PASSWORD "localhost:9200/mam-assets/_refresh" >/dev/null; curl -s -m 5 -u elastic:$ELASTIC_PASSWORD "localhost:9200/mam-assets/_count"', check=False)
    try:
        return base - json.loads(out)["count"]
    except (ValueError, KeyError):
        return None


def running():
    st, r = api("GET", "/ready", timeout=8)
    return st == 200


def trial(name, folder, workflow, source, data):
    label, fault = CASES[name]
    log(f"--- {name} : {label}")
    since = time.strftime("%Y-%m-%dT%H:%M:%S")
    ids = [upload(data, f"{name}-{n + 1}", folder) for n in range(A.media)]
    recording, during = "ingest" in name, None
    if recording:
        start_srt(source)
    t0, runs, rows, started, launched, broken, error = time.monotonic(), {}, {i: {} for i in ids}, None, None, {}, []
    while time.monotonic() - t0 < A.limit:
        now = round(time.monotonic() - t0, 1)
        for i in ids:
            row = rows[i]
            if "proxy" not in row or i not in runs:
                st, a = api("GET", f"/assets/{i}")
                if st == 200:
                    if a["status"] == "failed":
                        row["index"] = "failed"
                    for d in a.get("derivatives", []):
                        if d["status"] in ("ready", "failed") and d["kind"] in ("thumbnail", "proxy"):
                            row.setdefault(d["kind"], (d["status"], now))
                    if a["status"] == "indexed" and i not in runs:
                        st, r = api("POST", f"/workflows/{workflow}/runs", {"asset_id": i})
                        if st == 201:
                            runs[i] = r["id"]
            if i in runs and "run" not in row:
                st, r = api("GET", f"/workflow-runs/{runs[i]}")
                if st == 200 and r["status"] in ("succeeded", "failed", "cancelled"):
                    row["run"] = (r["status"], now)
                    bad = next((s for s in r.get("steps") or [] if s["status"] == "failed"), None)
                    if bad:
                        row["error"] = f"{bad.get('label')} : {(bad.get('error') or '')[:300]}"
        if len(runs) == len(ids):
            launched = launched or now + 0.1
        if fault and started is None and launched and now >= launched + 12 and jobs():      # tous les traitements sont lancés
            started = now

            def go():
                try:
                    fault()
                except Exception as exc:
                    error.append(str(exc))
                broken["end"] = time.monotonic()
            threading.Thread(target=go, daemon=True).start()
        if started is not None and during is None and now >= started + 5 and name != "temoin":       # dépôt pendant la panne
            try:
                extra = upload(data, f"{name}-pendant", folder, 25)
                ids.append(extra)
                rows[extra], during = {}, "accepté"
            except AssertionError as exc:
                during = f"refusé ({exc.args[0][0]})"
        if broken.get("end") and "ready" not in broken and running():
            broken["ready"] = round(time.monotonic() - broken["end"], 1)
        if all(("proxy" in r and "run" in r) or r.get("index") == "failed" for r in rows.values()) and (not fault or "ready" in broken):
            break
        time.sleep(2)
    srt = None
    if recording:
        for _ in range(60):
            st, r = api("GET", "/ingest/recordings?limit=25")
            srt = [(x["status"], round(x.get("duration_seconds") or 0)) for x in (r or {}).get("items", [])]
            if not sh("docker", "ps", "-q", "--filter", f"name={SENDER}") and srt and all(s in ("completed", "failed") for s, _ in srt):
                break
            time.sleep(3)
        sh("docker", "rm", "-f", SENDER, check=False)
        st, _ = api("POST", f"/ingest/sources/{source}/stop")                 # sinon REC reste armé, prêt pour l'émetteur suivant
        assert st == 200, st
    gap, waited = search_gap(), time.monotonic()
    while gap != 0 and time.monotonic() - waited < 150:
        time.sleep(3)
        gap = search_gap()
    searchable = round(time.monotonic() - waited, 1)
    total = round(time.monotonic() - t0, 1)
    ok = sum(r.get("run", ("", 0))[0] == "succeeded" and r.get("proxy", ("", 0))[0] == "ready" for r in rows.values())
    stopped = [l for l in dc("ps", "-a", "--format", "{{.Service}} {{.State}} {{.Health}}").splitlines()
               if "db-backup-init" not in l and ("running" not in l or "unhealthy" in l)]
    result = {"case": name, "label": label, "ok": ok, "media": len(ids), "upload_during": during, "srt": srt, "search_gap": gap, "search_wait": searchable, "seconds": total, "fault_at": started, "api_back": broken.get("ready"),
              "stopped": stopped, "harness_error": error, "rows": list(rows.values()), "leftover_jobs": len(jobs())}
    with open(f"{A.out}/{name}.log", "w") as fh:
        fh.write(dc("logs", "--no-color", "--since", since, "api", "indexer", "transcoder", "workflow", "ffmpeg-launcher", "guardian", check=False))
    with open(f"{A.out}/results.jsonl", "a") as fh:
        fh.write(json.dumps(result, ensure_ascii=False) + "\n")
    log(f"{ok}/{len(ids)} finis en {total} s ; dépôt pendant la panne : {during} ; recherche : écart {gap} après {searchable} s ; SRT {srt} ; panne à {started} s ; arrêtés : {stopped or 'aucun'} ; "
        + " | ".join(r["error"] for r in rows.values() if r.get("error")) + " ".join(error))
    for s in stopped:                                        # essai suivant sur une pile complète
        sh("docker", "start", cname(s.split()[0]), check=False)


def main():
    if sh("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}"):
        sys.exit(f"une pile {PROJECT} existe déjà")
    names = [n for n in A.only.split(",") if n] or list(CASES)
    write_env()
    try:
        log("démarrage de la pile jetable")
        dc("up", "-d", "--no-build", "--wait", "--wait-timeout", "300", timeout=400)
        folder, workflow, source = prepare()
        data = make_media()
        for n in names:
            trial(n, folder, workflow, source, data)
    finally:
        log("nettoyage")
        sh("docker", "rm", "-f", SENDER, check=False)
        dc("down", "-v", "--remove-orphans", "--timeout", "20", check=False)
        kill_jobs()
        sh("docker", "run", "--rm", "--network", "none", "--entrypoint", "rm", "-u", "0", "-v", f"{WORK}:/w", f"mam-runtime:{TAG}", "-rf", "/w/DB_PGSQL", "/w/storages", "/w/media", check=False)
        shutil.rmtree(WORK, ignore_errors=True)
        left = [v for v in sh("docker", "volume", "ls", "-q").splitlines() if v.startswith(PROJECT)] + jobs()
        log(f"reste : {left or 'rien'}{' ' + WORK if os.path.exists(WORK) else ''}")


main()
