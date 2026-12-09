"""Synthèse d'un profil stress / spike / soak : python3 scripts/loadtest/report_campaign.py <dossier de résultats>

Lit summary.json (phases, point de rupture, sondes /health, CPU du générateur), containers.csv, host.csv,
postgres.csv et media.csv écrits par run.sh / loadtest.py. Produit des tableaux Markdown de valeurs mesurées
uniquement : par phase, débit et latences côté client, erreurs, ressources de chaque service, PostgreSQL et hôte."""
import csv
import json
import os
import statistics
import sys
from collections import defaultdict

D = sys.argv[1]
S = json.load(open(os.path.join(D, "summary.json")))
W0 = S["start_wall"]
SERVICES = ["api", "postgres", "redis", "elasticsearch", "minio", "indexer", "search-sync", "transcoder", "ffmpeg-launcher"]


def rows(name):
    path = os.path.join(D, name)
    return list(csv.DictReader(open(path))) if os.path.exists(path) else []


def n(v, nd=0):
    if v is None:
        return "—"
    return f"{v:,.{nd}f}".replace(",", " ").replace(".", ",")


def short(name):
    for s in sorted(SERVICES, key=len, reverse=True):
        if f"-{s}-" in name:
            return s
    return name


containers = rows("containers.csv")
host = rows("host.csv")
pg = rows("postgres.csv")


def window(data, ph, key="t"):
    a, b = W0 + ph["t0"], W0 + ph["t1"]
    return [r for r in data if a <= float(r[key]) <= b]


out = []
pr = out.append
bp = S.get("halt", {}).get("breakpoint")
pr(f"### Profil `{S['profile']}` — durée {n(S.get('duration_s'))} s, utilisateurs actifs au maximum {S['max_active']}\n")
pr(f"Arrêt : {S.get('stop_reason') or 'fin prévue du scénario'}."
   + (f" Point de rupture détecté à **~{bp['users']} utilisateurs** (p95 {bp['p95_ms']} ms, 5xx/délais {bp['error_pct']} %)."
      if bp else "") + "\n")

pr("| Phase | Utilisateurs | Req/s | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Erreurs (%) | dont 5xx | Délais/réseau | /health p95 (ms) | /health KO | CPU générateur (%) |")
pr("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
for ph in S["phases"]:
    pr(f"| {ph['phase']} | {ph['users'] or '—'} | {n(ph['per_s'], 1)} | {n(ph['p50'], 1)} | {n(ph['p95'], 1)} | {n(ph['p99'], 1)} | "
       f"{n(ph['max'], 0)} | {n(ph['error_pct'], 2)} | {ph.get('e5xx', 0)} | {ph.get('net_err', 0)} | {n(ph['health_p95'], 1)} | "
       f"{ph['health_fail']} | {n(ph['generator_cpu_pct'], 0)} |")
pr("")

# Ressources par phase : moyenne et maximum du CPU (% d'un cœur) et maximum de la mémoire par service
pr("#### Ressources par phase (CPU en % d'un cœur : moyenne / max ; mémoire max en Mio)\n")
present = [s for s in SERVICES if any(short(r["name"]) == s for r in containers)]
pr("| Phase | " + " | ".join(present) + " | connexions PG (max) | requêtes PG actives (max) | charge hôte (max) | RAM hôte dispo (min, Gio) |")
pr("|---|" + "---:|" * (len(present) + 4))
for ph in S["phases"]:
    win = window(containers, ph)
    by = defaultdict(list)
    for r in win:
        by[short(r["name"])].append(r)
    cells = []
    for s in present:
        rs = by.get(s, [])
        cpu = [float(r["cpu_pct"]) for r in rs if r["cpu_pct"]]
        mem = [float(r["mem_bytes"]) for r in rs if r["mem_bytes"]]
        cells.append(f"{n(statistics.fmean(cpu))} / {n(max(cpu))} ; {n(max(mem) / 2 ** 20)}" if cpu and mem else "—")
    pw = window(pg, ph)
    hw = window(host, ph)
    conns = max((int(r["connections"]) for r in pw if r["connections"]), default=None)
    act = max((int(r["active"]) for r in pw if r["active"]), default=None)
    load = max((float(r["load1"]) for r in hw if r["load1"]), default=None)
    mem = min((int(r["mem_avail_kb"]) for r in hw if r["mem_avail_kb"]), default=None)
    pr(f"| {ph['phase']} | " + " | ".join(cells) + f" | {n(conns)} | {n(act)} | {n(load, 1)} | {n(mem / 2 ** 20 if mem else None, 1)} |")
pr("")

# Mémoire de début et de fin par service (fuites) : utile surtout pour le profil soak
if containers:
    pr("#### Mémoire par service : premier et dernier relevé (dérive sur la durée du test)\n")
    pr("| Service | Début (Mio) | Fin (Mio) | Max (Mio) | Écart fin − début |")
    pr("|---|---:|---:|---:|---:|")
    by = defaultdict(list)
    for r in containers:
        if r["mem_bytes"]:
            by[short(r["name"])].append((float(r["t"]), float(r["mem_bytes"])))
    for s in present:
        v = sorted(by[s])
        if len(v) < 2:
            continue
        head = statistics.fmean(m for _, m in v[:5]) / 2 ** 20
        tail = statistics.fmean(m for _, m in v[-5:]) / 2 ** 20
        pr(f"| {s} | {n(head)} | {n(tail)} | {n(max(m for _, m in v) / 2 ** 20)} | {'+' if tail >= head else ''}{n(tail - head)} |")
    pr("")

media = rows("media.csv")
if media:
    ok = [m for m in media if m.get("proxy_status") == "ready"]
    up = [float(m["upload_ms"]) for m in media if m.get("upload_ms")]
    lat = [float(m["proxy"]) - float(m["uploaded_at"]) for m in ok if m.get("proxy") and m.get("uploaded_at")]
    span = (max(float(m["proxy"]) for m in ok) - min(float(m["uploaded_at"]) for m in ok)) if ok else 0
    pr("#### Médias déposés pendant le test\n")
    pr(f"{len(media)} dépôts ({sum(1 for m in media if m.get('upload_status') == '201')} acceptés) ; dépôt p50 {n(statistics.median(up)) if up else '—'} ms, "
       f"max {n(max(up)) if up else '—'} ms ; proxy prêt pour {len(ok)} ; délai dépôt → proxy p50 {n(statistics.median(lat)) if lat else '—'} s, "
       f"max {n(max(lat)) if lat else '—'} s ; débit de traitement {n(60 * len(ok) / span, 1) if span else '—'} médias/min.\n")

errs = S.get("errors_sample") or []
if errs:
    pr("#### Échantillon d'erreurs\n")
    for e in errs[:12]:
        pr(f"- `{e}`")
    pr("")
print("\n".join(out))
