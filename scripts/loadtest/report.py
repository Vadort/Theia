"""Synthèse chiffrée d'un test de charge : python3 scripts/loadtest/report.py <dossier de résultats> > synthese.md

Lit summary.json, containers.csv, host.csv, postgres.csv, pg_statements.tsv, media.csv, ingest.csv, disk.json,
cleanup.json (écrits par run.sh / loadtest.py) et produit des tableaux Markdown : uniquement des valeurs mesurées."""
import csv
import re
import json
import os
import statistics
import sys
from collections import defaultdict

D = sys.argv[1]
S = json.load(open(os.path.join(D, "summary.json")))
P = S["params"]
t_ramp, t_steady_end = P["ramp"], P["ramp"] + P["steady"]
W0 = S["start_wall"]


def rows(name):
    path = os.path.join(D, name)
    return list(csv.DictReader(open(path))) if os.path.exists(path) else []


def f(v, nd=1):
    return "—" if v is None else (f"{v:,.{nd}f}".replace(",", " ").replace(".", ",") if isinstance(v, float) else f"{v:,}".replace(",", " "))


def pct(vals, p):
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))] if s else None


out = []
pr = out.append
pr(f"## Paramètres\n\n{P['users']} utilisateurs virtuels ({P['ops_accounts']} comptes opérateurs), {P['media']} médias, "
   f"{P['ingests']} ingest SRT ; montée {P['ramp']} s, palier {P['steady']} s, arrêt {P['down']} s ; "
   f"utilisateurs actifs au maximum : {S['max_active']}. Arrêt anticipé : {S['stop_reason'] or 'non'}.\n")

pr("## Actions des utilisateurs (palier)\n")
pr("| Action | Nombre | Par s | Erreurs | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |")
pr("|---|---:|---:|---:|---:|---:|---:|---:|")
for k, v in sorted(S["steady_by_action"].items(), key=lambda kv: -kv[1]["n"]):
    pr(f"| {k} | {f(v['n'])} | {f(v['per_s'], 2)} | {v['errors']} ({f(v['error_pct'], 2)} %) | {f(v['p50'])} | {f(v['p95'])} | {f(v['p99'])} | {f(v['max'])} |")
st = S["steady"]
pr(f"| **Total palier** | {f(st['n'])} | {f(st['per_s'], 2)} | {st['errors']} ({f(st['error_pct'], 2)} %) | {f(st['p50'])} | {f(st['p95'])} | {f(st['p99'])} | {f(st['max'])} |")
ov = S["overall"]
pr(f"\nSur tout le test : {f(ov['n'])} actions, {f(ov['per_s'], 2)} /s, {ov['errors']} erreurs ({f(ov['error_pct'], 2)} %), "
   f"p50 {f(ov['p50'])} ms, p95 {f(ov['p95'])} ms, p99 {f(ov['p99'])} ms, max {f(ov['max'])} ms.\n")
if S["errors_sample"]:
    pr("Erreurs observées (échantillon) :\n")
    for e in S["errors_sample"]:
        pr(f"- `{e}`")
    pr("")

pr("## Chronologie (fenêtres de 10 s)\n")
pr("| t (s) | Utilisateurs actifs | Actions/s | p95 (ms) | Erreurs |")
pr("|---:|---:|---:|---:|---:|")
tl = S["timeline"]
for w in tl[:: max(1, len(tl) // 24)]:
    pr(f"| {w['t']} | {w['active']} | {f(w['per_s'], 2)} | {f(w['p95'])} | {w['errors']} |")

# --- Conteneurs ---------------------------------------------------------------------------------------------------
C = rows("containers.csv")
by = defaultdict(list)
for r in C:
    name = r["name"]
    if re.fullmatch(r"mam-ffmpeg-[0-9a-f]{8}-[0-9a-f]{6}", name):
        key = "job FFmpeg"
    else:
        m = re.fullmatch(r"(?:mamload|mam)-(.+)-\d+", name)       # pile de test ou serveur en service
        key = m.group(1) if m else None
    if key:
        by[key].append(r)
pr("\n## Conteneurs (relevés toutes les ~5 s, sur tout le test)\n")
pr("| Service | CPU moyen (%) | CPU max (%) | Mémoire max | Limite | Réseau reçu / émis | Disque lu / écrit |")
pr("|---|---:|---:|---:|---:|---:|---:|")
mib = lambda b: f"{int(b) / 1024 ** 2:,.0f} Mio".replace(",", " ")
for k in sorted(by):
    rs = by[k]
    cpu = [float(r["cpu_pct"]) for r in rs]
    last = max(rs, key=lambda r: int(r["t"]))
    first = min(rs, key=lambda r: int(r["t"]))
    d = lambda c: max(0, int(last[c]) - int(first[c])) if k != "job FFmpeg" else sum(int(r[c]) for r in rs if r is last)
    pr(f"| {k} | {f(statistics.fmean(cpu))} | {f(max(cpu))} | {mib(max(int(r['mem_bytes']) for r in rs))} | {mib(int(last['mem_limit']))} | "
       f"{mib(d('net_rx'))} / {mib(d('net_tx'))} | {mib(d('blk_read'))} / {mib(d('blk_write'))} |")
jobs_per_t = defaultdict(int)
for r in by.get("job FFmpeg", []):
    jobs_per_t[r["t"]] += 1
pr(f"\nConteneurs FFmpeg de jobs simultanés (relevés) : max {max(jobs_per_t.values(), default=0)}.\n")

# --- Hôte ---------------------------------------------------------------------------------------------------------
H = rows("host.csv")
if H:
    load = [float(r["load1"]) for r in H]
    mem = [int(r["mem_avail_kb"]) for r in H]
    da = [int(r["disk_avail"]) for r in H]
    io = [(int(r["t"]), int(r["disk_read_sectors"] or 0), int(r["disk_write_sectors"] or 0), int(r["disk_io_ms"] or 0)) for r in H if r.get("disk_read_sectors")]
    pr("## Hôte\n")
    pr(f"- Charge (load 1 min) : moyenne {f(statistics.fmean(load), 2)}, max {f(max(load), 2)}.")
    pr(f"- Mémoire disponible : min {f(min(mem) / 1024 ** 2, 1)} Gio, max {f(max(mem) / 1024 ** 2, 1)} Gio.")
    pr(f"- Espace libre (racine Docker) : début {f(da[0] / 1024 ** 3, 2)} Gio, min {f(min(da) / 1024 ** 3, 2)} Gio, "
       f"soit {f((da[0] - min(da)) / 1024 ** 2, 0)} Mio consommés au plus pendant le test.")
    if len(io) > 1:
        dt = io[-1][0] - io[0][0]
        rd, wr, busy = (io[-1][1] - io[0][1]) * 512, (io[-1][2] - io[0][2]) * 512, io[-1][3] - io[0][3]
        rates = [((b[2] - a[2]) * 512 / max(1, b[0] - a[0])) for a, b in zip(io, io[1:])]
        pr(f"- Disque : {f(rd / 1024 ** 2, 0)} Mio lus, {f(wr / 1024 ** 2, 0)} Mio écrits en {dt} s "
           f"(écriture moyenne {f(wr / dt / 1024 ** 2, 1)} Mio/s, pointe {f(max(rates) / 1024 ** 2, 1)} Mio/s) ; occupation {f(100 * busy / (dt * 1000), 1)} %.")
    pr("")

# --- PostgreSQL ---------------------------------------------------------------------------------------------------
G = rows("postgres.csv")
if len(G) > 1:
    a, b = G[0], G[-1]
    dt = int(b["t"]) - int(a["t"])
    hit = (int(b["blks_hit"]) - int(a["blks_hit"]))
    rd = (int(b["blks_read"]) - int(a["blks_read"]))
    pr("## PostgreSQL\n")
    pr(f"- Transactions validées : {f((int(b['xact_commit']) - int(a['xact_commit'])) / dt, 1)} /s en moyenne ; annulées : "
       f"{int(b['xact_rollback']) - int(a['xact_rollback'])}.")
    pr(f"- Connexions : max {max(int(r['connections']) for r in G)}, actives au même instant : max {max(int(r['active']) for r in G)} ; "
       f"en attente de verrou : max {max(int(r['waiting_lock']) for r in G)}.")
    pr(f"- Requête active la plus longue relevée : {max(int(r['longest_active_ms']) for r in G)} ms.")
    pr(f"- Cache : {f(100 * hit / max(1, hit + rd), 2)} % de blocs lus en mémoire ({rd} lectures disque).")
    size = open(os.path.join(D, "pg_size.txt")).read().strip() if os.path.exists(os.path.join(D, "pg_size.txt")) else "?"
    if size.isdigit():
        pr(f"- Taille de la base en fin de test : {f(int(size) / 1024 ** 2, 1)} Mio.")
    pr("")
    if os.path.exists(os.path.join(D, "pg_statements.tsv")):
        lines = [l.rstrip("\n").split("\t") for l in open(os.path.join(D, "pg_statements.tsv")) if l.strip()]
        if len(lines) > 1:
            pr("Requêtes les plus coûteuses (pg_stat_statements, temps cumulé) :\n")
            pr("| Appels | Total (ms) | Moyenne (ms) | Max (ms) | Requête |")
            pr("|---:|---:|---:|---:|---|")
            for l in lines[1:11]:
                if len(l) >= 6:
                    pr(f"| {l[0]} | {l[1]} | {l[2]} | {l[3]} | `{l[5][:110]}` |")
            pr("")

# --- Médias ---------------------------------------------------------------------------------------------------------
M = rows("media.csv")
if M:
    pr("## Médias de test : dépôt et traitements (secondes depuis le dépôt)\n")
    up = [float(r["upload_ms"]) for r in M if r["upload_ms"]]
    def since(col):
        return [float(r[col]) - float(r["uploaded_at"]) for r in M if r.get(col) and r.get("uploaded_at")]
    ok = sum(1 for r in M if r.get("proxy_status") == "ready")
    pr(f"- Dépôts : {len(M)} ({sum(1 for r in M if r['upload_status'] == '201')} acceptés), durée p50 {f(pct(up, 50))} ms, max {f(max(up))} ms.")
    for col, label in (("indexed", "indexé"), ("thumbnail", "vignette prête"), ("proxy", "proxy prêt")):
        v = since(col)
        if v:
            pr(f"- {label} : p50 {f(pct(v, 50))} s, p95 {f(pct(v, 95))} s, max {f(max(v))} s ({len(v)} médias).")
    pr(f"- Proxys prêts : {ok}/{len(M)} ; modes d'encodage : {sorted({r.get('proxy_encoder') or '—' for r in M})}.\n")

# --- Ingest SRT --------------------------------------------------------------------------------------------------------
I = rows("ingest.csv")
if I:
    pr("## Ingest SRT\n")
    pr("| Enregistrement | Réception (s) | Volume | Débit moyen | Segments du proxy en direct (max) | Fin de réception → média indexé | → proxy prêt | Mode du proxy | Erreurs |")
    pr("|---|---:|---:|---:|---:|---:|---:|---|---|")
    for rid in sorted({r["recording"] for r in I}):
        rs = [r for r in I if r["recording"] == rid]
        recv = [r for r in rs if r["status"] == "receiving"]
        end_recv = float(recv[-1]["t"]) if recv else None
        idx = next((float(r["t"]) for r in rs if r.get("asset_status") == "indexed"), None)
        prx = next((float(r["t"]) for r in rs if r.get("proxy") == "ready"), None)
        last = rs[-1]
        b = max(int(r["bytes"] or 0) for r in rs)
        dur = max(float(r["duration"] or 0) for r in rs)
        seg = max(int(r["live_segments"] or 0) for r in rs)
        errs = sorted({r["error"] for r in rs if r.get("error")})
        pr(f"| {last['source']} ({rid}) | {f(dur)} | {mib(b)} | {f(b * 8 / dur / 1e6, 2) + ' Mbit/s' if dur else '—'} | {seg} | "
           f"{f(idx - end_recv) + ' s' if idx and end_recv else '—'} | {f(prx - end_recv) + ' s' if prx and end_recv else '—'} | "
           f"{last.get('encoder') or '—'} | {'; '.join(errs) or '—'} |")
    states = defaultdict(set)
    for r in I:
        states[r["recording"]].add(r.get("live_status") or "—")
    pr(f"\nÉtats du proxy en direct observés : { {k: sorted(v) for k, v in states.items()} }.\n")

# --- Prometheus (côté serveur) -----------------------------------------------------------------------------------------
def prom(name):
    path = os.path.join(D, f"prom_{name}.json")
    try:
        return json.load(open(path))["data"]["result"]
    except (OSError, ValueError, KeyError):
        return []


q = {n: {tuple(sorted(r["metric"].items())): r["value"][1] for r in prom(n)} for n in ("p50", "p95", "p99")}
if q["p95"]:
    counts = defaultdict(lambda: [0, 0])
    for r in prom("count"):
        n = float(r["value"][1])
        counts[r["metric"].get("route")][0] += n
        if r["metric"].get("status", "200")[0] in "45":
            counts[r["metric"].get("route")][1] += n
    pr("## Côté serveur (Prometheus, requêtes GET pendant le test)\n")
    pr("| Route | Requêtes | Erreurs 4xx/5xx | p50 (ms) | p95 (ms) | p99 (ms) |")
    pr("|---|---:|---:|---:|---:|---:|")
    ms = lambda v: "—" if v in (None, "NaN") else f(float(v) * 1000)
    for key in sorted(q["p95"], key=lambda k: -counts[dict(k).get("route")][0]):
        route = dict(key).get("route")
        if q["p95"][key] == "NaN" or counts[route][0] < 1:
            continue
        pr(f"| `{route}` | {f(int(counts[route][0]))} | {f(int(counts[route][1]))} | {ms(q['p50'].get(key))} | {ms(q['p95'][key])} | {ms(q['p99'].get(key))} |")
    inflight = prom("inflight_max")
    pr(f"\nRequêtes HTTP simultanées dans l'API (max relevé) : {inflight[0]['value'][1] if inflight else '—'}.")
    for r in prom("ffmpeg_jobs"):
        if float(r["value"][1]) < 0.5:
            continue
        pr(f"- Jobs FFmpeg {r['metric'].get('kind')} / {r['metric'].get('outcome')} : {f(float(r['value'][1]), 0)}")
    p50f = {r["metric"].get("kind"): r["value"][1] for r in prom("ffmpeg_p50")}
    for r in prom("ffmpeg_p95"):
        k = r["metric"].get("kind")
        if r["value"][1] != "NaN":
            pr(f"- Durée d'un job FFmpeg {k} : p50 {f(float(p50f.get(k, 'nan')), 1)} s, p95 {f(float(r['value'][1]), 1)} s")
    seg = prom("live_segments")
    pr(f"- Segments de proxy en direct publiés : {f(float(seg[0]['value'][1]), 0) if seg else '—'}\n")

# --- Disque et nettoyage ---------------------------------------------------------------------------------------------
if os.path.exists(os.path.join(D, "verify.json")):
    v = json.load(open(os.path.join(D, "verify.json")))
    pr("## Nettoyage et données préexistantes (serveur)\n")
    pr(f"- Restes du test : dossier {'présent' if v['folder'] else 'supprimé'}, comptes {v['users'] or 'aucun'}, sources {v['sources'] or 'aucune'}, "
       f"enregistrements {v['recordings']}, médias {v['test_assets_left'] or 'aucun'}, objets {len(v['test_s3_keys_left'])}, sessions {v['sessions_left']}.")
    pr(f"- Médias préexistants identiques (identifiant, fichier, taille, dossier) : {'oui' if v['preexisting_assets_same'] else 'NON'} "
       f"({v['assets_before']} → {v['assets_now']}) ; objets préexistants manquants : {len(v['preexisting_s3_missing'])} ; "
       f"stockage objet {f(v['s3_bytes_before'] / 1024 ** 3, 3)} → {f(v['s3_bytes'] / 1024 ** 3, 3)} Gio.")
if os.path.exists(os.path.join(D, "cleanup.json")):
    c = json.load(open(os.path.join(D, "cleanup.json")))
    pr("## Espace disque et nettoyage\n")
    pr(f"- Espace libre avant : {f(c['free_before'] / 1024 ** 3, 2)} Gio ; après nettoyage : {f(c['free_after'] / 1024 ** 3, 2)} Gio "
       f"(écart {f((c['free_before'] - c['free_after']) / 1024 ** 2, 0)} Mio, activité du poste comprise) ; limite d'arrêt : {f(c['limit'] / 1024 ** 3, 2)} Gio.")
    left = [x for x in c.get("left", []) if x]
    pr(f"- Restes du test après nettoyage : {', '.join(left) if left else 'aucun'} ; volumes « mam » préexistants : {c.get('mam_volumes_after')}.")
print("\n".join(out))
