"""Client du service storage-mounter (réseau interne, jeton MOUNTER_TOKEN) : dépôt et effacement des
identifiants SMB. Le mot de passe transite une seule fois, de l'API vers le service, et n'est conservé
nulle part ailleurs."""
import json
from functools import lru_cache

import urllib3

from mam.config import get_settings


class MounterUnavailable(Exception):
    pass


class MounterClient:
    def __init__(self, url: str, token: str, http: urllib3.PoolManager | None = None):
        self.url = url.rstrip("/")
        self.token = token
        self.http = http or urllib3.PoolManager(retries=False)

    def _request(self, method: str, path: str, body: dict | None = None) -> int:
        if not self.token:
            raise MounterUnavailable("MOUNTER_TOKEN non configuré")
        try:
            r = self.http.request(method, f"{self.url}{path}", headers={"Authorization": f"Bearer {self.token}",
                                                                       "Content-Type": "application/json"},
                                  body=json.dumps(body).encode() if body is not None else None,
                                  timeout=urllib3.Timeout(connect=3, read=10))
        except urllib3.exceptions.HTTPError as exc:
            raise MounterUnavailable("service de montage injoignable") from exc
        if r.status >= 400:
            raise MounterUnavailable(f"service de montage : HTTP {r.status}")
        return r.status

    def put_credentials(self, storage_id, username: str, password: str, domain: str | None) -> None:
        self._request("PUT", f"/credentials/{storage_id}", {"username": username, "password": password, "domain": domain})

    def delete_credentials(self, storage_id) -> None:
        self._request("DELETE", f"/credentials/{storage_id}")

    def test(self, body: dict) -> dict:
        """Test de connexion (montage temporaire) ; le mot de passe éventuel transite sans être conservé."""
        if not self.token:
            raise MounterUnavailable("MOUNTER_TOKEN non configuré")
        try:
            r = self.http.request("POST", f"{self.url}/test", headers={"Authorization": f"Bearer {self.token}",
                                                                      "Content-Type": "application/json"},
                                  body=json.dumps(body, default=str).encode(), timeout=urllib3.Timeout(connect=3, read=90))
        except urllib3.exceptions.HTTPError as exc:
            raise MounterUnavailable("service de montage injoignable") from exc
        if r.status >= 400:
            raise MounterUnavailable(f"service de montage : HTTP {r.status}")
        return json.loads(r.data)


@lru_cache
def get_mounter_client() -> MounterClient:
    s = get_settings()
    return MounterClient(s.mounter_url, s.mounter_token)
