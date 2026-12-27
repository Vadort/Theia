"""« Tour des fonctions » du test de charge (--features) : ce que les autres scénarios ne font pas, un tour après l'autre.

Chaque contrôle vérifie un RÉSULTAT (droit refusé, champ écrit, fichier archivé puis revenu…), pas seulement un code
de réponse. Tout est créé dans le dossier de test ou sous un nom « LOADTEST » / « loadtest-op-tmp », puis supprimé en
fin de tour ; ce qui resterait est repris par remote_admin.py. Aucun réglage global n'est écrit, aucune notification
n'est envoyée. Un contrôle en échec n'arrête pas le tour : il est noté (features.csv, rubrique « features »).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import time
import urllib.parse
import zipfile
from datetime import datetime, timedelta, timezone


class Failed(Exception):
    """Résultat différent de celui attendu."""


class Skipped(Exception):
    """Contrôle impossible ici (rien à tester : pas de source, pas de destination…)."""


READS = ("/home", "/stats/activity", "/audit?limit=100", "/audit/retention", "/jobs/active", "/jobs/failures", "/jobs?limit=100&status=ready",
         "/workflows", "/workflows/bricks", "/workflows/options", "/workflows/stats", "/workflow-runs?limit=100", "/workflow-approvals",
         "/settings/workflow-constants", "/settings/workflow-loops", "/ingest/sources", "/ingest/protocols", "/ingest/recordings?limit=100", "/storages", "/sends",
         "/users", "/groups", "/capabilities", "/capabilities/send-storages", "/metadata-fields", "/saved-searches", "/rundowns", "/rundowns/media",
         "/auth/me", "/auth/me/access", "/auth/sessions", "/auth/methods", "/auth/totp", "/tokens", "/tokens/policy",
         "/settings/pivot", "/settings/naming", "/settings/delivery-targets", "/settings/retention", "/settings/retention/preview?jobs_days=30&workflow_days=20", "/settings/fixity",
         "/settings/logos", "/settings/encode-profiles", "/settings/sessions", "/settings/pad-qc", "/settings/airlog", "/settings/mos",
         "/settings/alerts", "/settings/notify-channels", "/settings/api-endpoints", "/settings/db-backup")


def totp(secret: str, now: float) -> str:
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    d = hmac.new(key, struct.pack(">Q", int(now) // 30), hashlib.sha1).digest()
    o = d[-1] & 15
    return f"{(struct.unpack('>I', d[o:o + 4])[0] & 0x7FFFFFFF) % 10**6:06d}"


class Tour:
    """env : client(), admin_pw, op_pw, folder, created, save, multipart, source(), target(), work, stop(), log()."""

    def __init__(self, env: dict):
        self.e, self.rows, self.turn, self.undo = env, [], 0, []
        self.c = env["client"]()
        self.c.login("loadtest-admin", env["admin_pw"])

    # --- Outils ---------------------------------------------------------------------------------------------------
    def call(self, method, path, body=None, want=(200, 201, 202, 204), client=None):
        st, out = (client or self.c).json(method, path, body)
        if st not in (want if isinstance(want, tuple) else (want,)):
            raise Failed(f"{method} {path.split('?')[0]} : {st} (attendu {want}) {json.dumps(out, ensure_ascii=False)[:200]}")
        return out

    def check(self, ok, message):
        if not ok:
            raise Failed(message)

    def wait(self, what, probe, seconds=600, every=3):
        limit = time.monotonic() + seconds
        while time.monotonic() < limit and not self.e["stop"]():
            got = probe()
            if got:
                return got
            time.sleep(every)
        raise Failed(f"{what} : rien après {seconds} s" if not self.e["stop"]() else "test arrêté")

    def step(self, name, fn):
        t = time.monotonic()
        row = {"check": name, "turn": self.turn, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            row.update(status="ok", detail=str(fn() or "")[:300])
        except Skipped as exc:
            row.update(status="écarté", detail=str(exc)[:300])
        except (Failed, OSError, KeyError, TypeError, IndexError, StopIteration, RuntimeError, ValueError) as exc:
            row.update(status="échec", detail=f"{type(exc).__name__} : {exc}"[:400])
            self.e["log"](f"tour des fonctions, {name} : {row['detail'][:200]}")
        row["seconds"] = round(time.monotonic() - t, 1)
        self.rows.append(row)
        return row["status"] == "ok"

    def upload(self, title, path, folder=None):
        body, ctype = self.e["multipart"]({"title": title, "folder_id": folder or self.sub}, "file", path)
        st, raw = self.c.request("POST", "/assets", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=120)
        self.check(st == 201, f"dépôt : {st} {raw[:150]!r}")
        a = json.loads(raw)
        self.own(a["id"])
        return a

    def own(self, asset_id):
        self.e["created"]["assets"].append(asset_id)
        self.e["save"]()

    def ready(self, asset_id, proxy=False):
        def probe():
            a = self.call("GET", f"/assets/{asset_id}")
            if a["status"] == "failed":
                raise Failed(f"indexation en échec : {str(a.get('error'))[:150]}")
            done = {d["kind"] for d in a.get("derivatives", []) if d["status"] == "ready"}
            return a if a["status"] == "indexed" and (not proxy or "proxy" in done) else None
        return self.wait("média prêt", probe, 1500)

    def workflow(self, name, nodes, edges):
        w = self.call("POST", "/workflows", {"name": f"LOADTEST {name} {secrets.token_hex(2)}", "description": "", "enabled": True,
                                             "graph": {"nodes": [{"id": i, "brick": b, "params": p, "x": 200 * n, "y": 0} for n, (i, b, p) in enumerate(nodes)],
                                                       "edges": [{"from": a, "port": o, "to": b} for a, o, b in edges]}})
        self.e["created"]["workflows"].append(w["id"])
        self.e["save"]()
        return w

    def drop_workflow(self, wid):
        self.wait("suppression du workflow", lambda: self.c.request("DELETE", f"/workflows/{wid}")[0] in (204, 404), 60)

    def finished(self, run_id, seconds=1500):
        def probe():
            r = self.call("GET", f"/workflow-runs/{run_id}")
            return r if r["status"] in ("succeeded", "failed", "cancelled") else None
        r = self.wait("job de workflow", probe, seconds)
        bad = next((s for s in r.get("steps") or [] if s["status"] == "failed"), None)
        self.check(r["status"] == "succeeded", f"job {r['status']} : {(bad or {}).get('label')} — {str((bad or {}).get('error'))[:200]}")
        return r

    def run(self, name, bricks, asset_id, ports=None, urgent=True, keep=0):
        """Chaîne de briques lancée sur un média ; `ports` : sorties à relier pour les briques qui en ont plusieurs."""
        nodes = [("t", "manual", {}), *((f"b{n}", b, p) for n, (b, p) in enumerate(bricks, 1)), ("e", "end", {"outcome": "success"})]
        edges = [("t", "out", "b1")]
        for n, (b, _) in enumerate(bricks, 1):
            edges += [(f"b{n}", port, f"b{n + 1}" if n < len(bricks) else "e") for port in (ports or {}).get(b, ("out",))]
        w = self.workflow(name, nodes, edges)
        try:
            r = self.call("POST", f"/workflows/{w['id']}/runs", {"asset_id": asset_id}, 201)
            if urgent:
                self.call("PATCH", f"/workflow-runs/{r['id']}", {"priority": "urgent"})
            r = self.finished(r["id"])
            limit = time.monotonic() + keep                    # le résultat reste visible avant d'être effacé
            while time.monotonic() < limit and not self.e["stop"]():
                time.sleep(2)
            return " | ".join(str((s.get("output") or {}).get("message") or "")[:90] for s in r["steps"] if s["brick"] not in ("manual", "end"))
        finally:
            self.drop_workflow(w["id"])

    # --- Contrôles ------------------------------------------------------------------------------------------------
    def pages(self):
        bad, slow = [], 0.0
        for path in READS:
            t = time.monotonic()
            st, _ = self.c.request("GET", path)
            slow = max(slow, time.monotonic() - t)
            if st != 200:
                bad.append(f"{path} {st}")
        self.check(not bad, ", ".join(bad))
        return f"{len(READS)} lectures, la plus longue {slow * 1000:.0f} ms"

    def rights(self):
        """Compte sans accès, puis lecture par un groupe, puis modification directe, puis retour à rien."""
        name = f"loadtest-op-tmp-{secrets.token_hex(3)}"
        pw = secrets.token_urlsafe(18)
        u = self.call("POST", "/users", {"username": name, "password": pw}, 201)
        g = self.call("POST", "/groups", {"name": f"LOADTEST groupe {secrets.token_hex(3)}", "description": "test de charge"}, 201)
        try:
            other = self.e["client"]()
            st, j = other.json("POST", "/auth/login", {"username": name, "password": pw})
            self.check(st == 200, f"connexion du compte créé : {st}")
            other.token = j["access_token"]
            new = secrets.token_urlsafe(18)                  # mot de passe provisoire : rien d'autre n'est permis avant de le changer
            self.call("GET", "/assets?limit=1", None, 403, other)
            self.call("POST", "/auth/password", {"current_password": pw, "new_password": new}, 204, other)
            other.login(name, new)
            pw = new
            path = f"/assets/{self.asset['id']}"
            self.call("GET", path, None, (403, 404), other)
            self.call("PUT", f"/groups/{g['id']}/members/{u['id']}")
            self.call("PUT", f"/folders/{self.e['folder']}/group-grants/{g['id']}", {"level": "read_only"})
            self.call("GET", path, None, 200, other)
            self.call("PATCH", path, {"title": "refusé"}, 403, other)
            self.call("PUT", f"/folders/{self.e['folder']}/grants/{u['id']}", {"level": "modify"})
            self.call("PUT", f"{path}/fields", {"fields": {"programme": "LOADTEST droits"}}, 200, other)
            self.check(self.call("GET", f"/users/{u['id']}/access")["folders"], "accès effectifs vides")
            self.call("PUT", f"/users/{u['id']}/capabilities", {"capabilities": ["ingest.view"]})
            self.call("GET", "/users", None, 403, other)
            self.call("DELETE", f"/folders/{self.e['folder']}/grants/{u['id']}")
            self.call("DELETE", f"/groups/{g['id']}/members/{u['id']}")
            self.call("GET", path, None, (403, 404), other)
            self.two_factor(other, name, pw)
        finally:
            self.c.request("DELETE", f"/groups/{g['id']}")
            self.c.request("DELETE", f"/users/{u['id']}")
        self.check(self.e["client"]().json("POST", "/auth/login", {"username": name, "password": pw})[0] == 401, "compte supprimé encore accepté")
        return "accès refusé, lecture par groupe, modification, retrait, double authentification, compte supprimé"

    def two_factor(self, other, name, pw):
        if not self.call("GET", "/auth/totp", None, 200, other)["available"]:
            return
        secret = self.call("POST", "/auth/totp/setup", {"password": pw}, 200, other)["secret"]
        self.call("POST", "/auth/totp/confirm", {"code": totp(secret, time.time())}, 200, other)
        st, j = self.e["client"]().json("POST", "/auth/login", {"username": name, "password": pw})
        self.check("access_token" not in (j or {}) or not j["access_token"], f"connexion sans code acceptée ({st})")
        time.sleep(31 - time.time() % 30)                    # un code ne sert qu'une fois : le suivant
        self.call("POST", "/auth/login", {"username": name, "password": pw, "code": totp(secret, time.time())}, 200, self.e["client"]())

    def tokens(self):
        t = self.call("POST", "/tokens", {"name": "LOADTEST jeton", "scopes": ["read"], "expires_in_days": 1, "root_folder_id": self.sub}, 201)
        k = self.e["client"]()
        k.token = t["token"]
        self.call("GET", f"/assets/{self.asset['id']}", None, 200, k)
        self.call("DELETE", f"/assets/{self.asset['id']}", None, (401, 403), k)
        self.call("DELETE", f"/tokens/{t['id']}", None, 204)
        self.call("GET", "/assets?limit=1", None, 401, k)
        return "lecture permise, suppression refusée, jeton révoqué refusé"

    def advanced_search(self):
        word = f"zq{secrets.token_hex(4)}"
        self.call("PUT", f"/assets/{self.asset['id']}/fields", {"fields": {"programme": word}})
        where = urllib.parse.quote(f"programme:is:{word}")
        found = self.wait("recherche avancée", lambda: self.call("GET", f"/assets?where={where}")["items"], 60)
        self.check([a["id"] for a in found] == [self.asset["id"]], f"{len(found)} résultat(s)")
        self.wait("recherche plein texte", lambda: any(a["id"] == self.asset["id"] for a in self.call("GET", f"/assets?q={word}")["items"]), 60)
        s = self.call("POST", "/saved-searches", {"name": f"LOADTEST {word}", "params": {"where": f"programme:is:{word}"}}, 201)
        self.call("PATCH", f"/saved-searches/{s['id']}", {"name": f"LOADTEST {word} 2"})
        self.call("DELETE", f"/saved-searches/{s['id']}")

    def chunked(self):
        with open(self.e["clip"](), "rb") as f:
            data = f.read()
        up = self.call("POST", "/uploads", {"title": "LOADTEST morceaux", "filename": "loadtest-morceaux.mp4", "size_bytes": len(data), "folder_id": self.sub}, 201)
        size = up["part_size"]
        parts = [data[i:i + size] for i in range(0, len(data), size)]
        self.call("POST", f"/uploads/{up['id']}/complete", None, 409)     # incomplet : refusé
        for n, part in enumerate(parts, 1):
            st, raw = self.c.request("PUT", f"/uploads/{up['id']}/parts/{n}", body=part, headers={"Content-Type": "application/octet-stream"}, timeout=120)
            self.check(st == 204, f"morceau {n} : {st} {raw[:100]!r}")
        a = self.call("POST", f"/uploads/{up['id']}/complete", None, 201)
        self.own(a["id"])
        self.ready(a["id"])
        st, back = self.c.request("GET", f"/assets/{a['id']}/original", timeout=120)
        self.check(st == 200 and hashlib.sha256(back).digest() == hashlib.sha256(data).digest(), f"original relu différent ({st}, {len(back)} octets)")
        return f"{len(parts)} morceau(x), {len(data) // 1024} Kio, relu identique"

    def versions(self):
        a = self.ready(self.upload("LOADTEST versions", self.e["clip"]())["id"])

        def post():                                          # 409 tant que le proxy de la première version se fait
            body, ctype = self.e["multipart"]({"comment": "LOADTEST v2"}, "file", self.e["clip"](1))
            st, raw = self.c.request("POST", f"/assets/{a['id']}/versions", body=body, headers={"Content-Type": ctype, "Content-Length": str(body.length)}, timeout=120)
            self.check(st in (201, 409), f"nouvelle version : {st} {raw[:150]!r}")
            return st == 201
        self.wait("nouvelle version", post, 900, 5)
        self.ready(a["id"], proxy=True)
        self.check(self.c.request("GET", f"/assets/{a['id']}/versions/1/original", timeout=120)[0] == 200, "ancienne version illisible")
        self.check(self.call("GET", f"/assets/{a['id']}/history"), "historique vide")
        self.call("GET", f"/assets/{a['id']}/files")

    def organise(self):
        """Dossiers, renommage, déplacement, liens, reprise de lecture, suppression groupée."""
        a = self.upload("LOADTEST classement", self.e["clip"]())
        self.ready(a["id"])
        f = self.call("POST", "/folders", {"name": f"LT classement {secrets.token_hex(2)}", "parent_id": self.sub}, 201)
        self.e["created"]["folders"].append(f["id"])
        self.e["save"]()
        self.call("PATCH", f"/folders/{f['id']}", {"name": f"LT renommé {secrets.token_hex(2)}"})
        self.call("GET", f"/folders/{f['id']}/move-impact?parent_id={self.e['folder']}", None, (200, 422))
        self.call("PATCH", f"/assets/{a['id']}", {"title": "LOADTEST renommé"})
        self.call("POST", f"/assets/{a['id']}/move", {"folder_id": f["id"]})
        got = self.call("GET", f"/assets/{a['id']}")
        self.check(got["folder_id"] == f["id"] and got["title"] == "LOADTEST renommé", "déplacement ou nouveau titre perdu")
        self.call("DELETE", f"/folders/{f['id']}", None, 409)               # dossier non vide
        path = os.path.join(self.e["work"], "loadtest-tour.drp")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("project.xml", "<Project/>")
        p = self.upload("LOADTEST projet du tour", path)        # un projet de montage relié à ses médias, puis emporté en .zip
        self.call("POST", f"/assets/{p['id']}/links", {"asset_id": a["id"], "path": "Media/plan.mp4"})
        self.check(self.call("GET", f"/assets/{p['id']}/links"), "lien absent")
        t = self.call("POST", "/auth/media-token")["token"]
        st, raw = self.c.request("GET", f"/assets/{p['id']}/project.zip?access={urllib.parse.quote(t)}", timeout=120)
        self.check(st == 200 and raw[:2] == b"PK" and b"Media/plan.mp4" in raw, f"projet .zip : {st} {raw[:120]!r}")
        self.call("DELETE", f"/assets/{p['id']}/links/{a['id']}")
        self.call("PUT", f"/assets/{a['id']}/view", {"position_seconds": 3})
        out = self.call("POST", "/assets/delete", {"ids": [a["id"]]}, 200)
        self.check(self.c.request("GET", f"/assets/{a['id']}")[0] == 404, f"suppression groupée : {str(out)[:150]}")
        self.call("DELETE", f"/folders/{f['id']}")

    def subclip(self):
        s = self.call("POST", f"/assets/{self.asset['id']}/subclips", {"title": "LOADTEST subclip", "tc_in": 1, "tc_out": 4}, 201)
        self.call("PATCH", f"/subclips/{s['id']}", {"title": "LOADTEST subclip 2", "tc_out": 5})
        got = next(x for x in self.call("GET", f"/assets/{self.asset['id']}/subclips") if x["id"] == s["id"])
        self.check(got["tc_out"] == 5 and got["title"].endswith("2"), "subclip non modifié")
        self.call("POST", f"/assets/{self.asset['id']}/subclips", {"title": "x", "tc_in": 5, "tc_out": 2}, (400, 422))
        self.call("DELETE", f"/subclips/{s['id']}")

    def regenerate(self):
        for kind in ("thumbnail", "proxy"):                    # la forme d'onde suit le proxy
            self.call("POST", f"/assets/{self.asset['id']}/derivatives/{kind}/regenerate", {"replace": True}, (202, 409))
        self.ready(self.asset["id"], proxy=True)
        t = self.call("POST", "/auth/media-token")["token"]
        for part in ("thumbnail", "waveform", "proxy"):
            st, raw = self.c.request("GET", f"/assets/{self.asset['id']}/{part}?access={urllib.parse.quote(t)}", headers={"Range": "bytes=0-1023"} if part == "proxy" else None)
            self.check(st in (200, 206) and raw, f"{part} : {st}")

    def recording(self):
        """STOP puis REC sur une source SRT de test, et une planification lointaine créée, modifiée, supprimée."""
        src = self.e["source"]()
        if not src:
            raise Skipped("aucune source SRT de test")
        at = datetime.now(timezone.utc) + timedelta(days=3)
        plan = {"source_id": src, "title": "LOADTEST planification", "starts_at": at.isoformat(), "ends_at": (at + timedelta(minutes=5)).isoformat(),
                "timezone": "Europe/Paris", "repeat": "none", "folder_id": self.e["folder"]}
        s = self.call("POST", "/ingest/schedules", plan, 201)
        self.call("PUT", f"/ingest/schedules/{s['id']}", {**plan, "title": "LOADTEST planification 2"})
        q = urllib.parse.urlencode({"since": (at - timedelta(days=1)).isoformat(), "until": (at + timedelta(days=1)).isoformat()})
        self.check("LOADTEST planification 2" in json.dumps(self.call("GET", f"/ingest/schedules?{q}")), "planification absente de l'agenda")
        self.call("DELETE", f"/ingest/schedules/{s['id']}")
        self.call("POST", f"/ingest/sources/{src}/stop")
        time.sleep(15)
        self.call("POST", f"/ingest/sources/{src}/rec")
        self.wait("reprise de l'enregistrement", lambda: [r for r in self.call("GET", f"/ingest/recordings?source_id={src}&status=receiving")["items"]], 90)
        return "planification, STOP puis REC : l'enregistrement reprend"

    def script_test(self):
        code = "result['message'] = 'vu ' + context['asset']['title']\nresult['fields'] = {'programme': 'jamais écrit'}\n"
        before = self.call("GET", f"/assets/{self.asset['id']}")
        s = self.call("POST", "/workflows/script-tests", {"code": code, "asset_code": self.asset["code"]}, 201)
        r = self.wait("essai du script", lambda: (lambda x: x if x["status"] not in ("pending", "processing") else None)(self.call("GET", f"/workflows/script-tests/{s['id']}")), 300)
        self.check(r["ok"] and r["message"] == f"vu {before['title']}", f"essai : {r.get('error') or r.get('message')}")
        self.check("jamais écrit" not in json.dumps(self.call("GET", f"/assets/{self.asset['id']}"), ensure_ascii=False), "l'essai a écrit sur le média")

    def script_brick(self):
        word = secrets.token_hex(4)
        out = self.run("script", [("script.run", {"code": f"result['fields'] = {{'programme': 'script {word}'}}\nresult['message'] = 'écrit'\n"})], self.asset["id"])
        self.check(f"script {word}" in json.dumps(self.call("GET", f"/assets/{self.asset['id']}"), ensure_ascii=False), "champ non écrit par le script")
        return out

    def picture_sound(self):
        return self.run("image et son", [
            ("media.downscale", {"source": "original", "size": "720", "output": "h264"}), ("media.upscale", {"source": "last", "size": "1080", "sharpen": "light", "output": "h264"}),
            ("media.audiomap", {"source": "original", "layout": "2+1", "container": "mov"}), ("media.qc", {"source": "last"}),
            ("media.ocr", {"source": "original", "mode": "interval", "interval": 2, "target": "player"}), ("report.create", {"format": "pdf", "attach": True})],
            self.asset["id"], {"media.qc": ("pass", "fail"), "media.ocr": ("found", "none")})

    def attachments(self):
        items = self.call("GET", f"/assets/{self.asset['id']}/attachments")
        self.check(items, "aucune pièce jointe (rapport attendu)")
        st, raw = self.c.request("GET", f"/attachments/{items[0]['id']}/download")
        self.check(st == 200 and raw[:4] == b"%PDF", f"rapport : {st} {raw[:8]!r}")
        self.call("GET", f"/assets/{self.asset['id']}/markers")
        self.call("DELETE", f"/attachments/{items[0]['id']}")

    def copies(self):
        """Copie, copie virtuelle, renommage par convention, suppression par le workflow."""
        a = self.ready(self.upload("LOADTEST copies", self.e["clip"]())["id"])
        names = self.call("GET", "/settings/naming")["items"]
        out = self.run("copies", [
            ("asset.copy", {"target": "fixed", "folder_id": self.sub, "title": "LOADTEST copie", "copy_fields": True, "switch": True}),
            *([("asset.rename", {"convention": names[0]["id"]})] if names else []), ("asset.delete", {"mode": "media"})], a["id"])
        out += " | " + self.run("copie virtuelle", [("asset.link", {"target": "fixed", "folder_id": self.sub, "title": "LOADTEST lien", "switch": True}),
                                                    ("asset.delete", {"mode": "media"})], a["id"])
        self.check(self.c.request("GET", f"/assets/{a['id']}/original", timeout=120)[0] == 200, "original perdu après la suppression de ses copies")
        return out

    def sidecar(self):
        word = f"fiche {secrets.token_hex(4)}"
        path = os.path.join(self.e["work"], "loadtest-fiche.json")
        with open(path, "w") as f:
            json.dump({"emission": word}, f)
        s = self.upload("LOADTEST fiche JSON", path)
        self.wait("fiche déposée", lambda: self.call("GET", f"/assets/{s['id']}")["status"] in ("indexed", "failed"), 300)   # pas un média : rien à analyser
        code = self.call("GET", f"/assets/{s['id']}")["code"]
        out = self.run("fiche annexe", [("metadata.sidecar", {"location": "asset", "sidecar_asset": code, "format": "json", "mapping": "programme = emission", "fail_missing": True})],
                       self.asset["id"], {"metadata.sidecar": ("out", "missing")})
        self.check(word in json.dumps(self.call("GET", f"/assets/{self.asset['id']}"), ensure_ascii=False), f"champ non rempli : {out}")
        return out

    def approval(self):
        """Validation (refusée puis acceptée), puis attente d'un champ rempli par une personne."""
        word = secrets.token_hex(4)
        w = self.workflow("validation", [("t", "manual", {}), ("a", "user.approve", {"message": "LOADTEST"}), ("m", "metadata.wait", {"field": "location", "condition": "equals", "value": word}),
                                         ("e", "end", {"outcome": "success"})],
                          [("t", "out", "a"), ("a", "approved", "m"), ("a", "rejected", "e"), ("a", "timeout", "e"), ("m", "ok", "e"), ("m", "timeout", "e")])
        try:
            for decision in ("rejected", "approved"):
                r = self.call("POST", f"/workflows/{w['id']}/runs", {"asset_id": self.asset["id"]}, 201)
                self.call("PATCH", f"/workflow-runs/{r['id']}", {"priority": "urgent"})
                step = self.wait("demande de validation", lambda r=r: next((s for s in self.call("GET", f"/workflow-runs/{r['id']}")["steps"]
                                                                            if s["brick"] == "user.approve" and s["status"] == "on_hold"), None), 300)
                self.check(r["id"] in json.dumps(self.call("GET", "/workflow-approvals")), "absente de la liste des validations")
                self.call("POST", f"/workflow-runs/{r['id']}/steps/{step['id']}/decision", {"decision": decision, "comment": "LOADTEST"})
                if decision == "approved":
                    self.wait("attente du champ", lambda r=r: any(s["brick"] == "metadata.wait" and s["status"] == "on_hold"
                                                                  for s in self.call("GET", f"/workflow-runs/{r['id']}")["steps"]), 300)
                    self.call("PUT", f"/assets/{self.asset['id']}/fields", {"fields": {"location": word}})
                self.finished(r["id"], 300)
            r = self.call("POST", f"/workflows/{w['id']}/runs", {"asset_id": self.asset["id"]}, 201)       # troisième : annulée
            self.call("POST", f"/workflow-runs/{r['id']}/cancel")
            self.wait("annulation", lambda: self.call("GET", f"/workflow-runs/{r['id']}")["status"] == "cancelled", 120)
        finally:
            self.drop_workflow(w["id"])
        return "refus, accord, champ attendu puis rempli, annulation"

    def triggers(self):
        """Webhook (signature du corps fausse puis juste), média prêt, recherche enregistrée, planification."""
        secret, word = secrets.token_hex(16), f"zq{secrets.token_hex(4)}"
        search = self.call("POST", "/saved-searches", {"name": f"LOADTEST déclencheur {word}", "params": {"where": f"programme:is:{word}"}}, 201)
        end = [("l", "log", {"message": "LOADTEST"}), ("e", "end", {"outcome": "success"})]
        kinds = {"webhook": ("webhook.receive", {"secret": secret, "per_minute": 60}), "média prêt": ("asset.ready", {"folder_id": self.sub, "media_kind": "video"}),
                 "recherche": ("search.match", {"saved_search_id": search["id"], "tag": f"lt-{word}"}), "horaire": ("schedule.interval", {"every": 10, "unit": "minutes"})}
        made = {k: self.workflow(f"déclencheur {k}", [("t", *v), *end], [("t", "out", "l"), ("l", "out", "e")]) for k, v in kinds.items()}
        try:
            url = urllib.parse.urlsplit(self.call("GET", f"/workflows/{made['webhook']['id']}")["webhook_url"])
            path, body = f"{url.path}?{url.query}" if url.query else url.path, json.dumps({"asset_id": self.asset["id"], "client": "LOADTEST"}).encode()
            out = self.e["client"]()
            head = lambda s: {"Content-Type": "application/json", "X-Theia-Signature": "sha256=" + hmac.new(s.encode(), body, hashlib.sha256).hexdigest()}   # noqa: E731
            st = out.request("POST", path, body=body, headers=head("faux"))[0]
            self.check(st in (401, 403, 404), f"webhook mal signé : {st}")
            st, raw = out.request("POST", path, body=body, headers=head(secret))
            self.check(st == 202, f"webhook : {st} {raw[:150]!r}")
            self.upload("LOADTEST déclencheur", self.e["clip"]())
            self.call("PUT", f"/assets/{self.asset['id']}/fields", {"fields": {"programme": word}})
            for kind, w in made.items():
                run = self.wait(f"déclencheur {kind}", lambda w=w: self.call("GET", f"/workflow-runs?workflow_id={w['id']}&limit=5")["items"], 900)[0]
                self.finished(run["id"], 600)
        finally:
            for w in made.values():
                self.call("PATCH", f"/workflows/{w['id']}", {"enabled": False})
            for w in made.values():
                self.drop_workflow(w["id"])
            self.call("DELETE", f"/saved-searches/{search['id']}")
        return ", ".join(made)

    def archive(self):
        """Archivage SFTP, original retiré de Theia, restauration, contenu identique."""
        target = self.e["target"]()
        if not target:
            raise Skipped("pas de destination SFTP de test (--wf-masters)")
        a = self.ready(self.upload("LOADTEST archive", self.e["clip"]())["id"], proxy=True)
        with open(self.e["clip"](), "rb") as f:
            want = hashlib.sha256(f.read()).digest()
        state = lambda: self.call("GET", f"/assets/{a['id']}/archive")       # noqa: E731
        self.call("POST", f"/assets/{a['id']}/archive", {"action": "archive", "target": target})
        self.wait("archivage", lambda: state().get("action") == "restore", 900)
        self.check(self.c.request("GET", f"/assets/{a['id']}/original")[0] in (404, 409, 410), "original encore servi alors qu'il est archivé")
        self.call("POST", f"/assets/{a['id']}/archive", {"action": "restore", "keep_archive": False})
        self.wait("restauration", lambda: state().get("action") == "archive", 900)
        st, raw = self.c.request("GET", f"/assets/{a['id']}/original", timeout=120)
        self.check(st == 200 and hashlib.sha256(raw).digest() == want, f"original restauré différent ({st})")
        return "archivé, restauré, identique"

    def archive_workflow(self):
        """Même aller-retour par un workflow : empreinte, Archiver, Restaurer, empreinte vérifiée. Priorité ordinaire : comme un job lancé par un utilisateur."""
        target = self.e["target"]()
        if not target:
            raise Skipped("pas de destination SFTP de test (--wf-masters)")
        show = self.e.get("show") or 0
        path = self.e["big"]() if show else self.e["clip"]()
        a = self.ready(self.upload("LOADTEST ARCHIVAGE À VOIR" if show else "LOADTEST workflow archive", path)["id"], proxy=True)
        with open(path, "rb") as f:
            want = hashlib.sha256(f.read()).hexdigest()
        verify = ("media.checksum", {"source": "original", "algo": "sha256", "mode": "verify", "expected": want})
        if show:                                               # --feature-show N : un seul workflow, qu'on a le temps de regarder
            self.e["log"](f"À VOIR : workflow « LOADTEST ARCHIVAGE À VOIR » lancé, média {a.get('code')}, {show} s archivé puis {show} s restauré")
            return self.run("ARCHIVAGE À VOIR", [verify, ("asset.archive", {"mode": "remote", "target_id": target, "subdir": "{date}"}), ("wait", {"seconds": show}),
                                                 ("asset.restore", {"keep_archive": False}), verify], a["id"], urgent=False, keep=show)
        t = time.monotonic()
        out = self.run("archivage", [verify, ("asset.archive", {"mode": "remote", "target_id": target, "subdir": "{date}"})], a["id"], urgent=False)
        state = self.call("GET", f"/assets/{a['id']}/archive")
        self.check(state.get("action") == "restore", f"média non archivé après le workflow : {out}")
        sent = time.monotonic() - t
        self.run("restauration", [("asset.restore", {"keep_archive": False}), verify], a["id"], urgent=False)
        st, raw = self.c.request("GET", f"/assets/{a['id']}/original", timeout=120)
        self.check(st == 200 and hashlib.sha256(raw).hexdigest() == want, f"original restauré différent ({st})")
        return f"archivé en {sent:.0f} s, restauré en {time.monotonic() - t - sent:.0f} s, identique"

    def archive_batch(self, count=20):
        """COUNT médias archivés en même temps par un workflow, puis restaurés par un autre ; chaque original relu et comparé."""
        target = self.e["target"]()
        if not target:
            raise Skipped("pas de destination SFTP de test (--wf-masters)")
        show = self.e.get("show") or 0
        want, ids = {}, []
        for n in range(count):
            path = self.e["clip"](n)
            a = self.upload(f"LOADTEST lot {n + 1:02d}", path)
            ids.append(a["id"])
            with open(path, "rb") as f:
                want[a["id"]] = hashlib.sha256(f.read()).digest()
        for i in ids:
            self.ready(i, proxy=True)
        state = lambda i: self.call("GET", f"/assets/{i}/archive").get("action")       # noqa: E731
        chain = lambda name, brick, params: self.workflow(name, [("t", "manual", {}), ("b", brick, params), ("e", "end", {"outcome": "success"})],   # noqa: E731
                                                          [("t", "out", "b"), ("b", "out", "e")])

        def batch(name, brick, params, after):
            w = chain(name, brick, params)
            made.append(w["id"])
            self.e["log"](f"À VOIR : workflow « LOADTEST {name} » lancé sur {count} médias")
            t = time.monotonic()
            runs = [self.call("POST", f"/workflows/{w['id']}/runs", {"asset_id": i}, 201)["id"] for i in ids]
            for r in runs:
                self.finished(r)
            took = time.monotonic() - t
            bad = [i for i in ids if state(i) != after]
            self.check(not bad, f"{name} : {len(bad)} média(s) sur {count} dans le mauvais état")
            self.e["log"](f"À VOIR : {name} terminé, {count} sur {count} en {took:.0f} s")
            limit = time.monotonic() + show
            while time.monotonic() < limit and not self.e["stop"]():
                time.sleep(2)
            return took
        made: list = []
        try:
            sent = batch(f"ARCHIVER {count}", "asset.archive", {"mode": "remote", "target_id": target, "subdir": "{date}"}, "restore")
            refused = sum(self.c.request("GET", f"/assets/{i}/original")[0] in (404, 409, 410) for i in ids)
            self.check(refused == count, f"original encore servi pour {count - refused} média(s) archivé(s)")
            back = batch(f"RESTAURER {count}", "asset.restore", {"keep_archive": False}, "archive")
            for i in ids:
                st, raw = self.c.request("GET", f"/assets/{i}/original", timeout=120)
                self.check(st == 200 and hashlib.sha256(raw).digest() == want[i], f"original restauré différent ({st})")
        finally:
            for w in made:
                self.drop_workflow(w)
        return f"{count} archivés en {sent:.0f} s, {count} restaurés en {back:.0f} s par un autre workflow, tous identiques"

    # --- Boucle ---------------------------------------------------------------------------------------------------
    CHECKS = (("pages et réglages (lecture)", "pages"), ("comptes, groupes, droits, double authentification", "rights"), ("jetons d'API", "tokens"),
              ("recherche avancée et enregistrée", "advanced_search"), ("dépôt en morceaux", "chunked"), ("versions", "versions"),
              ("dossiers, déplacement, liens, suppression groupée", "organise"), ("subclips", "subclip"), ("proxy, vignette, forme d'onde refaits", "regenerate"),
              ("planification, STOP, REC", "recording"), ("essai d'un script", "script_test"), ("brique Script", "script_brick"),
              ("échelle, pistes audio, OCR, rapport", "picture_sound"), ("pièces jointes et marqueurs", "attachments"),
              ("copie, copie virtuelle, renommage", "copies"), ("fiche annexe", "sidecar"), ("validation et attente", "approval"),
              ("déclencheurs", "triggers"), ("archivage et restauration", "archive"),
              ("archivage par un workflow", "archive_workflow"),
              ("lot de 20 archivés puis restaurés", "archive_batch"))

    def once(self, only=None):
        self.turn += 1
        f = self.call("POST", "/folders", {"name": f"LOADTEST tour {self.turn}", "parent_id": self.e["folder"]}, 201)
        self.sub = f["id"]
        self.e["created"]["folders"].append(f["id"])
        self.e["save"]()

        def media():
            self.asset = self.ready(self.upload(f"LOADTEST tour {self.turn}", self.e["clip"]())["id"], proxy=True)
        if not self.step("dépôt, analyse et proxy", media):
            return
        for name, fn in self.CHECKS:
            if self.e["stop"]():
                return
            if only is None or fn in only:
                self.step(name, getattr(self, fn))
        items = self.call("GET", f"/assets?folder_id={self.sub}&limit=100")["items"]
        if items:                                              # le tour ne laisse rien : pas de médias qui s'accumulent
            self.call("POST", "/assets/delete", {"ids": [a["id"] for a in items]}, 200)
