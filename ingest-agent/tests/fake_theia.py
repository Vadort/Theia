"""Faux serveur Theia : même contrat que /uploads, avec des pannes à la demande."""
import json
import math
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "mam_pat_test"
SESSION = "mam_sess_test"
PART = 1000


class FakeTheia:
    def __init__(self):
        self.uploads, self.assets, self.parts_received, self.calls = {}, {}, [], []
        self.session, self.code, self.tokens = False, None, [{"id": "vieux", "prefix": "mam_pat_vieux", "revoked_at": None}]
        self.agents, self.owner, self.origin = {}, None, []        # annonces reçues ; identifiant pris ; métadonnées posées par Theia
        self.fail = lambda method, path: None  # rend un code d'erreur, ou « drop » : traité, mais réponse perdue
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.calls.append((self.command, self.path))
                failure = fake.fail(self.command, self.path)
                if isinstance(failure, int):
                    status, data = failure, {"detail": "panne simulée"}
                elif self.path == "/auth/login":
                    status, data = fake.login(json.loads(body))
                elif self.headers.get("Authorization") == f"Bearer {SESSION}" and fake.session:
                    status, data = fake.account(self.command, self.path, body)
                elif self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    status, data = 401, {"detail": "token refusé"}
                else:
                    status, data = fake.route(self.command, self.path, body)
                if failure == "drop":
                    self.close_connection = True
                    return
                raw = b"" if data is None else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST = do_PUT = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def login(self, body):
        if (body["username"], body["password"]) != ("ana", "secret"):
            return 401, {"detail": "identifiants invalides"}
        if self.code and body.get("code") != self.code:
            code = "totp_invalid" if body.get("code") else "totp_required"
            return 401, {"detail": {"code": code, "message": "code incorrect ou déjà utilisé"}}
        self.session = True
        return 200, {"access_token": SESSION}

    def account(self, method, path, body):
        if path == "/auth/logout":
            self.session = False
            return 204, None
        if path == "/tokens/policy":
            return 200, {"max_days": 90, "max_active": 20}
        if (method, path) == ("POST", "/tokens"):
            made = {**json.loads(body), "id": "neuf", "prefix": TOKEN[:12], "revoked_at": None}
            self.tokens.append(made)
            return 201, {**made, "token": TOKEN}
        if (method, path) == ("GET", "/tokens"):
            return 200, self.tokens
        if method == "DELETE":
            self.tokens = [t for t in self.tokens if t["id"] != path.rsplit("/", 1)[1]]
            return 204, None
        return self.route(method, path, body)

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def route(self, method, path, body):
        if path == "/auth/me":
            return 200, {"username": "test"}
        if path == "/folders":
            return 200, [{"id": "a", "name": "Médias", "parent_id": None, "rights": ["read"]},
                         {"id": "b", "name": "Rushes", "parent_id": "a", "rights": ["read", "upload"]}]
        if (method, path) == ("POST", "/folders/ingest"):
            return 200, {"id": "ingest-1", "name": "INGEST"}
        if (method, path) == ("POST", "/uploads"):
            up = {**json.loads(body), "id": str(uuid.uuid4()), "parts": {}}
            self.uploads[up["id"]] = up
            return 201, self.state(up)
        if m := re.fullmatch(r"/ingest/agents/([\w-]+)", path):
            if self.owner and m[1] == self.owner:
                return 409, {"detail": "ce poste est lié à un autre compte"}
            self.agents.setdefault(m[1], []).append(json.loads(body))
            return 204, None
        if method == "GET" and (m := re.fullmatch(r"/assets/([\w-]+)", path)):
            return 200, {"custom_metadata": self.assets[m[1]].get("metadata") or self.origin}
        if m := re.fullmatch(r"/assets/([\w-]+)/metadata", path):
            self.assets[m[1]]["metadata"] = json.loads(body)["items"]
            return 200, {}
        m = re.fullmatch(r"/uploads/([\w-]+)(?:/parts/(\d+)|/(complete))?", path)
        up = self.uploads.get(m[1])
        if m[3] and up is None and m[1] in self.assets:
            return 201, self.assets[m[1]]["out"]
        if up is None:
            return 404, {"detail": "envoi introuvable ou expiré"}
        if m[2]:
            self.parts_received.append((m[1], int(m[2])))
            up["parts"][int(m[2])] = body
            return 204, None
        if m[3]:
            data = b"".join(up["parts"][n] for n in sorted(up["parts"]))
            if len(data) != up["size_bytes"]:
                return 409, {"detail": "morceaux manquants"}
            del self.uploads[up["id"]]
            out = {"id": up["id"], "code": "K8M3QZ", "title": up["title"]}
            self.assets[up["id"]] = {"data": data, "out": out, "up": up}
            return 201, out
        if method == "DELETE":
            del self.uploads[up["id"]]
            return 204, None
        return 200, self.state(up)

    @staticmethod
    def state(up):
        return {"id": up["id"], "part_size": PART, "parts": math.ceil(up["size_bytes"] / PART), "done": sorted(up["parts"]), "expires_at": "x"}
