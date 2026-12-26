"""Test d'une installation en service : `python -m mam.cli selftest`, lancé par scripts/upgrade.sh après une mise à jour.

Il fait le parcours d'un utilisateur par l'API : connexion, dossier, dépôt d'une courte vidéo, analyse, vignette, proxy,
lecture, recherche, suppression. Compte, dossier et média portent un nom réservé et sont supprimés à la fin, même en cas
d'échec ; ceux d'un essai interrompu le sont au passage suivant. La vidéo ne déclenche aucun workflow (mam.projects.SELFTEST_FILE).
"""
import json as jsonlib
import secrets
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from sqlalchemy import delete, select, text, update

from mam.projects import SELFTEST_FILE

USERNAME = "theia-selftest"
FOLDER = "Theia - test de l'installation"
WIDTH, HEIGHT, FRAMES = 320, 180, 50


class Failed(Exception):
    """Contrôle en échec ; le message dit ce qui manque et où regarder."""


def sample_video() -> bytes:
    """Deux secondes de vidéo non compressée (YUV4MPEG2) : aucun encodage ni fichier d'exemple nécessaire."""
    out = [f"YUV4MPEG2 W{WIDTH} H{HEIGHT} F25:1 Ip A1:1 C420jpeg\n".encode()]
    row = bytes(16 + (x * 219) // WIDTH for x in range(WIDTH))
    chroma = b"\x80" * (WIDTH * HEIGHT // 2)
    for i in range(FRAMES):
        shift = i * 6
        out += [b"FRAME\n", (row[shift:] + row[:shift]) * HEIGHT, chroma]
    return b"".join(out)


class Response:
    def __init__(self, status_code: int, content: bytes):
        self.status_code, self.content = status_code, content

    def json(self):
        return jsonlib.loads(self.content)


class Http:
    """Client HTTP minimal (bibliothèque standard), sans passer par un éventuel proxy du serveur."""

    def __init__(self):
        self.headers: dict[str, str] = {}
        self._open = build_opener(ProxyHandler({})).open

    def request(self, method, url, *, params=None, json=None, data=None, files=None, headers=None, timeout=60) -> Response:
        head, body = {**self.headers, **(headers or {})}, None
        if json is not None:
            head["Content-Type"], body = "application/json", jsonlib.dumps(json).encode()
        elif files:
            mark = uuid.uuid4().hex
            parts = [f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in (data or {}).items()]
            for k, (name, content, mime) in files.items():
                parts += [f'--{mark}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode(),
                          content, b"\r\n"]
            head["Content-Type"], body = f"multipart/form-data; boundary={mark}", b"".join(parts) + f"--{mark}--\r\n".encode()
        request = Request(url + (f"?{urlencode(params)}" if params else ""), data=body, headers=head, method=method)
        try:
            with self._open(request, timeout=timeout) as r:
                return Response(r.status, r.read())
        except HTTPError as exc:
            with exc:
                return Response(exc.code, exc.read())


def _wait(what: str, probe, timeout: float, where: str):
    end = time.monotonic() + timeout
    while True:
        found = probe()
        if found:
            return found
        if time.monotonic() > end:
            raise Failed(f"{what} : toujours rien après {timeout:.0f} s ({where})")
        time.sleep(1)


def schema_revisions(db) -> tuple[str, str]:
    """(révision de la base, révision attendue par ce code)."""
    from mam.dbrestore import _scripts
    return db.scalar(text("SELECT version_num FROM alembic_version")), _scripts().get_current_head()


def _drop_account(db) -> None:
    from mam.models import ApiToken, Asset, AssetVersion, FolderGrant, GroupMember, User, UserSession
    user = db.scalar(select(User).where(User.username == USERNAME))
    if user is None:
        return
    for model in (UserSession, ApiToken, FolderGrant, GroupMember):
        db.execute(delete(model).where(model.user_id == user.id))
    db.execute(update(Asset).where(Asset.file_version_by == user.id).values(file_version_by=None))
    db.execute(update(AssetVersion).where(AssetVersion.created_by == user.id).values(created_by=None))
    db.delete(user)
    db.commit()


class _Run:
    def __init__(self, session_factory, base_url: str, timeout: float, http):
        self.sessions, self.base, self.timeout, self.http = session_factory, base_url.rstrip("/"), timeout, http
        self.folder = self.asset = None
        self.title = f"selftest {uuid.uuid4().hex[:10]}"

    def call(self, method: str, path: str, *expected: int, **kw):
        response = self.http.request(method, self.base + path, **kw)
        if response.status_code not in (expected or (200,)):
            raise Failed(f"{method} {path.split('?')[0]} : réponse {response.status_code} {response.content[:200].decode(errors='replace')}")
        return response

    # --- contrôles, dans l'ordre ---
    def services(self):
        self.call("GET", "/ready")
        return "base, file d'attente et stockage répondent"

    def schema(self):
        with self.sessions() as db:
            current, expected = schema_revisions(db)
        if current != expected:
            raise Failed(f"base en version {current}, le code attend {expected} (lancer la migration)")
        return f"version {current}"

    def login(self):
        from mam.auth import hash_password
        from mam.models import User, UserSession
        password = secrets.token_urlsafe(24)
        with self.sessions() as db:
            _drop_account(db)
            db.add(User(username=USERNAME, password_hash=hash_password(password), is_admin=True, is_active=True))
            db.commit()
        token = self.call("POST", "/auth/login", json={"username": USERNAME, "password": password}).json()["access_token"]
        with self.sessions() as db:      # compte jetable : pas de double authentification à activer, même imposée à tous
            db.execute(update(UserSession).where(UserSession.user_id.in_(select(User.id).where(User.username == USERNAME))).values(mfa_pending=False))
            db.commit()
        self.http.headers["Authorization"] = f"Bearer {token}"
        return "compte de test connecté"

    def upload(self):
        self.leftovers()
        self.folder = self.call("POST", "/folders", 201, json={"name": FOLDER}).json()["id"]
        self.asset = self.call("POST", "/assets", 201, data={"title": self.title, "folder_id": self.folder},
                               files={"file": (SELFTEST_FILE, sample_video(), "video/x-yuv4mpeg")}).json()["id"]
        return "vidéo de 2 s déposée"

    def _derivative(self, kind: str):
        d = next((d for d in self.call("GET", f"/assets/{self.asset}").json()["derivatives"] if d["kind"] == kind), None)
        if d and d["status"] == "failed":
            raise Failed(f"{kind} en échec : {d.get('error')}")
        return d if d and d["status"] == "ready" else None

    def indexing(self):
        def probe():
            a = self.call("GET", f"/assets/{self.asset}").json()
            if a["status"] == "failed":
                raise Failed(f"analyse en échec : {a.get('error')}")
            return a if a["status"] == "indexed" else None
        a = _wait("analyse", probe, self.timeout, "service indexer")
        if not a.get("duration_seconds"):
            raise Failed("durée de la vidéo non détectée")
        return f"durée lue : {a['duration_seconds']:.0f} s"

    def thumbnail(self):
        _wait("vignette", lambda: self._derivative("thumbnail"), self.timeout, "services transcoder et ffmpeg-launcher")
        return f"{len(self.call('GET', f'/assets/{self.asset}/thumbnail').content)} octets"

    def proxy(self):
        _wait("proxy", lambda: self._derivative("proxy"), self.timeout, "services transcoder et ffmpeg-launcher")
        head = self.call("GET", f"/assets/{self.asset}/proxy", 206, headers={"Range": "bytes=0-99"}).content
        if b"ftyp" not in head:
            raise Failed("le proxy n'est pas un fichier MP4")
        return "encodé et lisible"

    def search(self):
        def probe():
            r = self.call("GET", "/assets", params={"q": self.title})
            return r if any(a["id"] == self.asset for a in r.json()["items"]) else None
        body = _wait("recherche", probe, 60, "service search-sync, puis « reindex --repair »").json()
        if body["degraded"]:
            raise Failed("faite dans PostgreSQL : Elasticsearch ne répond pas")
        return f"trouvée par {body['backend']}"

    def deletion(self):
        self.call("DELETE", f"/assets/{self.asset}", 204)
        self.call("GET", f"/assets/{self.asset}", 404)
        self.asset = None
        self.call("DELETE", f"/folders/{self.folder}", 204)
        self.folder = None
        return "média et dossier supprimés"

    # --- nettoyage ---
    def leftovers(self):
        """Dossier d'un essai interrompu : seuls les médias de test y sont supprimés."""
        old = [f["id"] for f in self.call("GET", "/folders").json() if f["name"] == FOLDER and not f.get("parent_id")]
        for folder in old:
            for a in self.call("GET", "/assets", params={"folder_id": folder}).json()["items"]:
                if a["filename"] == SELFTEST_FILE:
                    self.call("DELETE", f"/assets/{a['id']}", 204, 404)
            self.call("DELETE", f"/folders/{folder}", 204)

    def cleanup(self) -> str | None:
        problem = None
        try:
            if self.asset:
                self.call("DELETE", f"/assets/{self.asset}", 204, 404)
            if self.folder:
                self.call("DELETE", f"/folders/{self.folder}", 204, 404)
        except (Failed, OSError) as exc:
            problem = f"média ou dossier de test non supprimé, repris au prochain essai : {exc}"
        try:
            with self.sessions() as db:
                _drop_account(db)
        except Exception as exc:
            problem = f"compte {USERNAME} non supprimé : {exc!r}"[:300]
        return problem


STEPS = (("Services", "services"), ("Structure de la base", "schema"), ("Connexion", "login"), ("Dépôt", "upload"),
         ("Analyse", "indexing"), ("Vignette", "thumbnail"), ("Proxy", "proxy"), ("Recherche", "search"), ("Suppression", "deletion"))


def run(session_factory, base_url: str = "http://127.0.0.1:8000", timeout: float = 600, http=None, out=print) -> bool:
    """Lance tous les contrôles et s'arrête au premier échec. True : tout est bon."""
    test = _Run(session_factory, base_url, timeout, http or Http())
    ok = True
    try:
        for label, step in STEPS:
            started = time.monotonic()
            try:
                detail = getattr(test, step)()
            except (Failed, OSError) as exc:
                out(f"KO  {label} : {exc}")
                ok = False
                break
            out(f"OK  {label} : {detail} ({time.monotonic() - started:.1f} s)")
    finally:
        problem = test.cleanup()
        if problem:
            out(f"KO  Nettoyage : {problem}")
            ok = False
    return ok
