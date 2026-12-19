"""python /bench/folders_load.py URL SECONDES CLIENTS : arborescence (GET /folders) pour l'opérateur et l'administrateur
du banc : chargement complet sans compression, complet en gzip, puis rechargement inchangé (If-None-Match → 304).
Débit, latences et octets transférés par réponse."""
import gzip
import json
import os
import sys
import threading
import time
import urllib.request

BASE, DURATION, CONC = sys.argv[1].rstrip("/"), float(sys.argv[2]), int(sys.argv[3])


class NoRaise(urllib.request.HTTPErrorProcessor):
    def http_response(self, request, response):                  # 304 rendu tel quel, sans exception
        return response


opener = urllib.request.build_opener(NoRaise)


def call(token, headers=None, path="/folders"):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}", **(headers or {})})
    with opener.open(req, timeout=30) as r:
        return r.status, r.headers, r.read()


def login(email):
    req = urllib.request.Request(BASE + "/auth/login", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"email": email, "password": os.environ["BENCH_PASSWORD"]}).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["access_token"]


def run(token, headers, expect):
    lat, sizes, bad, lock, stop = [], [], [0], threading.Lock(), time.monotonic() + DURATION

    def worker():
        while time.monotonic() < stop:
            t = time.perf_counter()
            status, _, body = call(token, headers)
            dt = time.perf_counter() - t
            with lock:
                if status == expect:
                    lat.append(dt)
                    sizes.append(len(body))
                else:
                    bad[0] += 1
    threads = [threading.Thread(target=worker) for _ in range(CONC)]
    t0 = time.monotonic()
    [t.start() for t in threads]
    [t.join() for t in threads]
    lat.sort()
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))] * 1000  # noqa: E731
    return len(lat) / (time.monotonic() - t0), q(0.5), q(0.95), sum(sizes) / len(sizes), bad[0]


for who in ("bench-operateur", "bench-admin"):
    token = login(f"{who}@example.invalid")
    status, h, body = call(token)
    n, etag = len(json.loads(body)), h["ETag"]
    assert call(token, {"If-None-Match": etag})[0] == 304
    print(f"== {who} : {n} dossiers, JSON {len(body) / 1024:.0f} Ko (gzip {len(gzip.compress(body, 5)) / 1024:.0f} Ko)")
    for label, headers, expect in (("complet, sans compression", {"Accept-Encoding": "identity"}, 200),
                                   ("complet, gzip", {"Accept-Encoding": "gzip"}, 200),
                                   ("inchangé (304)", {"Accept-Encoding": "gzip", "If-None-Match": etag}, 304)):
        rps, p50, p95, size, bad = run(token, headers, expect)
        print(f"  {label:27} {rps:7.1f} req/s  p50 {p50:7.1f} ms  p95 {p95:7.1f} ms  {size / 1024:7.1f} Ko/réponse  écarts {bad}")
