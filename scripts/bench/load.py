"""Test de charge HTTP (base jetable) : python /bench/load.py <url> <secondes> <concurrence> [scénario…]

Se connecte avec le compte opérateur (BENCH_PASSWORD), puis pour chaque scénario envoie des requêtes en
parallèle pendant la durée donnée. Affiche requêtes/s, latences p50/p95/p99 et erreurs ; écrit le
résultat en JSON (BENCH_OUT) pour comparer avant/après."""
import json
import os
import statistics
import sys
import threading
import time
import urllib.parse
import urllib.request

BASE, DURATION, CONC = sys.argv[1].rstrip("/"), float(sys.argv[2]), int(sys.argv[3])


def call(path, token=None, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read()


def login(email):
    return json.loads(call("/auth/login", body={"email": email, "password": os.environ["BENCH_PASSWORD"]})[1])["access_token"]


op = login("bench-operateur@example.invalid")
_, folders = call("/folders", op)
folders = json.loads(folders)
some_folder = folders[len(folders) // 2]["id"]
_, page = call("/assets?limit=50", op)
ids = [a["id"] for a in json.loads(page)["items"]]
SCENARIOS = {
    "recherche « reu »": lambda i: f"/assets?q={urllib.parse.quote('reu')}&limit=24",
    "recherche 2 mots": lambda i: f"/assets?q={urllib.parse.quote('journal sp')}&limit=24",
    "liste dossier (récents)": lambda i: f"/assets?folder_id={some_folder}&sort=newest&limit=24",
    "liste filtrée échecs": lambda i: "/assets?status=failed&limit=24",
    "fiche média": lambda i: f"/assets/{ids[i % len(ids)]}",
    "dossiers": lambda i: "/folders",
    "jobs (50)": lambda i: "/jobs?limit=50",
    "jobs en échec": lambda i: "/jobs?status=failed&limit=5",
    "enregistrements ingest": lambda i: "/ingest/recordings?limit=25",
    "session (/auth/me)": lambda i: "/auth/me",
}
chosen = sys.argv[4:] or list(SCENARIOS)
results = {}
for name in chosen:
    make = SCENARIOS[name]
    lat, errors, stop, lock = [], [0], time.monotonic() + DURATION, threading.Lock()
    counter = [0]
    for i in range(3):                                           # préchauffage
        call(make(i), op)

    def worker():
        while time.monotonic() < stop:
            with lock:
                counter[0] += 1
                i = counter[0]
            t = time.perf_counter()
            try:
                call(make(i), op)
                dt = time.perf_counter() - t
                with lock:
                    lat.append(dt)
            except Exception:
                with lock:
                    errors[0] += 1
    threads = [threading.Thread(target=worker) for _ in range(CONC)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    lat.sort()
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))] * 1000 if lat else float("nan")
    results[name] = {"rps": round(len(lat) / elapsed, 1), "p50_ms": round(q(0.5), 1), "p95_ms": round(q(0.95), 1),
                     "p99_ms": round(q(0.99), 1), "errors": errors[0], "n": len(lat)}
    r = results[name]
    print(f"{name:26} {r['rps']:7.1f} req/s  p50 {r['p50_ms']:7.1f} ms  p95 {r['p95_ms']:7.1f} ms  p99 {r['p99_ms']:7.1f} ms  erreurs {r['errors']}")
if os.environ.get("BENCH_OUT"):
    with open(os.environ["BENCH_OUT"], "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
