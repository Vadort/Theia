"""Profil des requêtes SQL par route (base jetable) : python /bench/sql_profile.py

Exécute chaque route dans le processus (vraie base PostgreSQL et vrai Elasticsearch) et compte les
requêtes SQL et leur durée : révèle les requêtes répétées (N+1) et les plus coûteuses."""
import asyncio
import collections
import json
import os
import time
from urllib.parse import urlsplit

from sqlalchemy import event

from mam.api.main import app
from mam.db import get_engine

stats = collections.Counter()
times = collections.Counter()
samples = collections.defaultdict(collections.Counter)
current = {"route": None}


@event.listens_for(get_engine(), "before_cursor_execute")
def before(conn, cursor, statement, params, context, executemany):
    conn.info.setdefault("t", []).append(time.perf_counter())


@event.listens_for(get_engine(), "after_cursor_execute")
def after(conn, cursor, statement, params, context, executemany):
    dt = time.perf_counter() - conn.info["t"].pop()
    if current["route"]:
        stats[current["route"]] += 1
        times[current["route"]] += dt
        samples[current["route"]][" ".join(statement.split())[:110]] += 1


class Resp:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return json.loads(self.body)


def asgi(method, url, headers=None, body=None):
    """Appel direct de l'application ASGI (sans client HTTP de test, absent de l'image)."""
    parts = urlsplit(url)
    raw = json.dumps(body).encode() if body is not None else b""
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if body is not None:
        hdrs.append((b"content-type", b"application/json"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": parts.path, "raw_path": parts.path.encode(), "query_string": parts.query.encode(), "headers": hdrs,
             "client": ("127.0.0.1", 1), "server": ("bench", 80), "root_path": ""}
    out = {"status": 0, "body": b""}
    sent = {"done": False}

    async def receive():
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.sleep(3600)

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
    asyncio.run(app(scope, receive, send))
    return Resp(out["status"], out["body"])


class Client:
    def get(self, path, headers=None):
        return asgi("GET", path, headers)

    def post(self, path, json=None):
        return asgi("POST", path, body=json)


client = Client()
token = client.post("/auth/login", json={"email": "bench-operateur@example.invalid", "password": os.environ["BENCH_PASSWORD"]}).json()["access_token"]
H = {"Authorization": f"Bearer {token}"}
folder = client.get("/folders", headers=H).json()
fid = folder[len(folder) // 2]["id"]
aid = client.get("/assets?limit=1", headers=H).json()["items"][0]["id"]
routes = {"recherche": "/assets?q=reu&limit=24", "liste dossier": f"/assets?folder_id={fid}&sort=newest&limit=24",
          "fiche": f"/assets/{aid}", "dossiers": "/folders", "jobs (50)": "/jobs?limit=50", "jobs échec": "/jobs?status=failed&limit=5",
          "ingest": "/ingest/recordings?limit=25", "auth/me": "/auth/me"}
out = {}
for name, path in routes.items():
    client.get(path, headers=H)                                   # préchauffage
    stats[name] = times[name] = 0
    samples[name].clear()
    current["route"] = name
    t = time.perf_counter()
    r = client.get(path, headers=H)
    total = (time.perf_counter() - t) * 1000
    current["route"] = None
    top = samples[name].most_common(3)
    out[name] = {"status": r.status_code, "sql": stats[name], "sql_ms": round(times[name] * 1000, 1), "total_ms": round(total, 1),
                 "repeated": [[n, s] for s, n in top if n > 1]}
    print(f"{name:14} HTTP {r.status_code}  {stats[name]:4} requêtes SQL  {times[name] * 1000:7.1f} ms SQL  {total:7.1f} ms total")
    for s, n in top:
        if n > 1:
            print(f"{'':16}×{n:<4} {s}")
if os.environ.get("BENCH_OUT"):
    with open(os.environ["BENCH_OUT"], "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
