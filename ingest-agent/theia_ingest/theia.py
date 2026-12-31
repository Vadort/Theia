"""Client de l'API de Theia : dossiers, envoi par morceaux (/uploads), métadonnées."""
import http.client
import json
import ssl
from urllib.parse import quote, urlsplit


class TheiaError(Exception):
    """Refus définitif : recommencer ne changerait rien."""

    def __init__(self, message: str, status: int = 0, code: str | None = None):
        super().__init__(message)
        self.status, self.code = status, code


class TheiaUnavailable(TheiaError):
    """Panne passagère (réseau, serveur arrêté, surcharge) : à retenter plus tard."""


class Theia:
    def __init__(self, url: str, token: str | None = None, timeout: float = 60):
        parts = urlsplit(url)
        self._https, self._host, self._port = parts.scheme == "https", parts.hostname, parts.port
        self._base, self._token, self._timeout = parts.path.rstrip("/"), token, timeout
        self._ingest: str | None = None
        self.agent_id: str | None = None       # une fois ce poste connu de Theia

    def _call(self, method: str, path: str, body: bytes | dict | list | None = None) -> object:
        headers = {"Accept": "application/json", "User-Agent": "theia-ingest"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            body, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        if self._https:
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request(method, self._base + path, body=body, headers=headers)
            answer = conn.getresponse()
            status, raw = answer.status, answer.read()
        except ssl.SSLCertVerificationError as exc:
            raise TheiaError(f"certificat de Theia refusé : {exc.verify_message}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TheiaUnavailable(f"Theia injoignable : {exc or type(exc).__name__}") from exc
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        if 200 <= status < 300:
            if raw and data is None:
                raise TheiaError("réponse inattendue : l'adresse est-elle bien celle de Theia ?", status)
            return data
        if 300 <= status < 400:                # jamais suivie : le token partirait vers une autre adresse
            raise TheiaError("Theia redirige vers une autre adresse : corrigez « theia.url » (https ?)", status)
        detail, code = data.get("detail") if isinstance(data, dict) else None, None
        if isinstance(detail, dict):
            detail, code = detail.get("message"), detail.get("code")
        message = f"Theia : {detail if isinstance(detail, str) else 'erreur'} ({status})"
        raise (TheiaUnavailable if status >= 500 and status != 507 or status in (408, 425, 429) else TheiaError)(message, status, code)

    def sign_in(self, username: str, password: str, code: str | None, name: str, replaces: str | None = None) -> str:
        """Connexion avec un compte Theia : rend un token limité aux besoins de l'agent. Le mot de passe et la session ne servent qu'ici.
        `replaces` : ancien token de cet agent, révoqué une fois le nouveau obtenu."""
        body = {"username": username, "password": password}
        self._token = self._call("POST", "/auth/login", {**body, "code": code} if code else body)["access_token"]
        try:
            if self.me().get("two_factor_required"):
                raise TheiaError("activez d'abord la double authentification de ce compte dans Theia")
            days = self._call("GET", "/tokens/policy")["max_days"]
            made = self._call("POST", "/tokens", {"name": name[:100], "scopes": ["read", "upload", "edit"], "expires_in_days": days})
            if replaces:
                try:
                    for old in self._call("GET", "/tokens"):
                        if old["id"] != made["id"] and not old["revoked_at"] and replaces.startswith(old["prefix"]):
                            self._call("DELETE", f"/tokens/{quote(old['id'])}")
                except TheiaError:
                    pass                       # sans gravité : il expirera
            return made["token"]
        finally:
            try:
                self._call("POST", "/auth/logout")
            except TheiaError:
                pass
            self._token = None

    def me(self) -> dict:
        return self._call("GET", "/auth/me")

    def folders(self) -> list[dict]:
        """Dossiers où ce token peut déposer, avec leur chemin complet. `describe` : il peut aussi y remplir les fiches."""
        rows = {f["id"]: f for f in self._call("GET", "/folders")}

        def path(f: dict) -> str:
            names, seen = [], set()
            while f and f["id"] not in seen:
                seen.add(f["id"])
                names.append(f["name"])
                f = rows.get(f["parent_id"])
            return " / ".join(reversed(names))
        return sorted(({"id": f["id"], "path": path(f), "describe": "edit" in f["rights"]} for f in rows.values() if "upload" in f["rights"]), key=lambda f: f["path"].lower())

    def ingest_folder(self, refresh: bool = False) -> str | None:
        """Dossier « INGEST », créé par Theia au premier envoi. Demandé une seule fois par lancement de l'agent."""
        if self._ingest is None or refresh:
            try:
                self._ingest = self._call("POST", "/folders/ingest")["id"]
            except TheiaUnavailable:
                raise
            except TheiaError as exc:
                if exc.status not in (404, 405):
                    raise
                return None                    # Theia plus ancien : dossier par défaut (« Médias »)
        return self._ingest

    def start(self, title: str, filename: str, size: int, folder: str | None) -> dict:
        body = {"title": title, "filename": filename, "size_bytes": size}
        if self.agent_id:
            body["agent_id"] = self.agent_id
        return self._call("POST", "/uploads", {**body, "folder_id": folder} if folder else body)

    def state(self, upload: str) -> dict:
        return self._call("GET", f"/uploads/{quote(upload)}")

    def part(self, upload: str, number: int, data: bytes) -> None:
        self._call("PUT", f"/uploads/{quote(upload)}/parts/{number}", data)

    def complete(self, upload: str) -> dict:
        return self._call("POST", f"/uploads/{quote(upload)}/complete")

    def cancel(self, upload: str) -> None:
        self._call("DELETE", f"/uploads/{quote(upload)}")

    def describe(self, asset: str, items: dict[str, str]) -> None:
        """Ajoute à la fiche. Theia remplace la liste entière : ce qui y est déjà (origine, ajouts d'un workflow) est renvoyé avec."""
        path, new = f"/assets/{quote(asset)}", {k.casefold() for k in items}
        kept = [i for i in self._call("GET", path).get("custom_metadata") or [] if i["key"].casefold() not in new]
        self._call("PUT", f"{path}/metadata", {"items": [{"key": k, "value": v} for k, v in items.items()] + kept})

    def announce(self, agent: str, body: dict) -> None:
        self._call("PUT", f"/ingest/agents/{quote(agent)}", body)
