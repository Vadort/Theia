"""Double authentification (mam.mfa) et connexion d'entreprise (mam.oidc), contre un faux fournisseur OpenID Connect local."""
import base64
import hashlib
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from mam import mfa, oidc
from mam.auth import hash_password
from mam.models import AuditEvent, Group, GroupMember, User

PW = "mot de passe solide"
PUBLIC = "http://testserver"


@pytest.fixture
def app(ctx, monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", "cle-de-test-0123456789-0123456789-abcdef")
    monkeypatch.setenv("MAM_PUBLIC_URL", PUBLIC)
    client, _, Session, queue = ctx
    with Session() as s:
        s.add_all([User(username="chef", password_hash=hash_password(PW), is_admin=True),
                   User(username="alice", password_hash=hash_password(PW)), User(username="bob", password_hash=hash_password(PW))])
        s.commit()
    return client, Session, queue


def login(client, name, code=None, pw=PW):
    return client.post("/auth/login", json={"username": name, "password": pw, **({"code": code} if code else {})})


def auth(r):
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def policy(client, h, value):
    r = client.put("/settings/two-factor", json={"policy": value}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def step(offset=0):
    return int(time.time()) // mfa.PERIOD + offset


def enroll(client, h, password=PW):
    r = client.post("/auth/totp/setup", json={"password": password}, headers=h)
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    assert r.json()["qr"].startswith("data:image/svg+xml") and secret in r.json()["uri"]
    r = client.post("/auth/totp/confirm", json={"code": mfa.code_at(secret, step(-1))}, headers=h)
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


# --- Double authentification ---------------------------------------------------------------------------------------------

def test_totp_matches_rfc6238_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    for t, code in ((59, "94287082"), (1111111109, "07081804"), (20000000000, "65353130")):
        assert mfa.code_at(secret, t // 30) == code[-6:]


def test_off_by_default_and_admin_only(app):
    client, _, _ = app
    chef, alice = auth(login(client, "chef")), auth(login(client, "alice"))
    assert client.get("/settings/two-factor", headers=chef).json()["policy"] == "off"
    assert client.get("/auth/totp", headers=alice).json()["available"] is False
    assert client.post("/auth/totp/setup", json={"password": PW}, headers=alice).status_code == 409
    for path in ("/settings/two-factor", "/settings/oidc"):
        assert client.get(path, headers=alice).status_code == 403
    assert client.put("/settings/two-factor", json={"policy": "all"}, headers=alice).status_code == 403
    assert client.get("/auth/methods").json() == {"oidc": None}


def test_optional_enrolment_login_replay_and_recovery(app):
    client, Session, _ = app
    policy(client, auth(login(client, "chef")), "optional")
    other, h = auth(login(client, "alice")), auth(login(client, "alice"))
    assert client.post("/auth/totp/setup", json={"password": "faux"}, headers=h).status_code == 403
    secret, recovery = enroll(client, h)
    assert len(set(recovery)) == 10
    assert client.get("/auth/me", headers=h).status_code == 200 and client.get("/auth/me", headers=other).status_code == 401
    with Session() as s:                                     # rien en clair en base
        u = s.query(User).filter_by(username="alice").one()
        assert secret not in u.totp_secret and recovery[0] not in json.dumps(u.totp_recovery)
    r = login(client, "alice")
    assert r.status_code == 401 and r.json()["detail"]["code"] == "totp_required"
    assert login(client, "alice", mfa.code_at(secret, step(-1))).json()["detail"]["code"] == "totp_invalid"    # déjà servi
    code = mfa.code_at(secret, step())
    auth(login(client, "alice", f"{code[:3]} {code[3:]}"))
    assert login(client, "alice", code).status_code == 401
    auth(login(client, "alice", recovery[0].lower()))
    assert login(client, "alice", recovery[0]).status_code == 401
    auth(login(client, "bob"))                                 # au choix de chacun : non demandé aux autres


def test_wrong_codes_are_rate_limited(app):
    client, _, _ = app
    policy(client, auth(login(client, "chef")), "optional")
    secret, _ = enroll(client, auth(login(client, "alice")))
    for _ in range(3):
        assert login(client, "alice", "000000").status_code == 401
        assert login(client, "alice").status_code in (401, 429)      # le bon mot de passe seul n'efface pas les échecs
    assert login(client, "alice", mfa.code_at(secret, step(1))).status_code == 429


def test_required_blocks_everything_until_enrolled(app):
    client, _, _ = app
    chef = auth(login(client, "chef"))
    policy(client, chef, "all")
    h = auth(login(client, "alice"))
    assert client.get("/auth/me", headers=h).json()["two_factor_required"] is True
    for method, path in (("get", "/folders"), ("post", "/tokens"), ("post", "/auth/media-token"), ("get", "/auth/sessions")):
        assert getattr(client, method)(path, headers=h).status_code == 403
    secret, _ = enroll(client, h, password="")                 # vient de se connecter : mot de passe non redemandé
    assert client.get("/folders", headers=h).status_code == 200
    assert client.get("/auth/me", headers=h).json()["two_factor_required"] is False
    r = client.post("/auth/totp/disable", json={"password": PW, "code": mfa.code_at(secret, step())}, headers=h)
    assert r.status_code == 409 and "imposée" in r.json()["detail"]
    policy(client, chef, "admins")
    auth(login(client, "bob"))
    assert client.get("/auth/me", headers=auth(login(client, "bob"))).json()["two_factor_required"] is False
    assert client.get("/auth/me", headers=auth(login(client, "chef"))).json()["two_factor_required"] is True


def test_disable_and_admin_reset(app):
    client, Session, _ = app
    chef = auth(login(client, "chef"))
    policy(client, chef, "optional")
    h = auth(login(client, "alice"))
    secret, recovery = enroll(client, h)
    assert client.post("/auth/totp/disable", json={"password": "faux", "code": recovery[0]}, headers=h).status_code == 403
    assert client.post("/auth/totp/disable", json={"password": PW, "code": recovery[0]}, headers=h).status_code == 204
    auth(login(client, "alice"))
    enroll(client, h)
    ids = {u["username"]: u for u in client.get("/users", headers=chef).json()}
    assert ids["alice"]["totp_enabled"] is True
    assert client.post(f"/users/{ids['alice']['id']}/totp/reset", headers=auth(login(client, "bob"))).status_code == 403
    assert client.post(f"/users/{ids['chef']['id']}/totp/reset", headers=chef).status_code == 400
    assert client.post(f"/users/{ids['alice']['id']}/totp/reset", headers=chef).status_code == 204
    assert client.get("/auth/me", headers=h).status_code == 401
    auth(login(client, "alice"))
    with Session() as s:
        assert {"two_factor_enabled", "two_factor_disabled", "two_factor_reset"} <= {a.action for a in s.query(AuditEvent)}


def test_policy_needs_the_encryption_key(app, monkeypatch):
    client, _, _ = app
    chef = auth(login(client, "chef"))
    monkeypatch.setenv("MAM_SECRET_KEY", "")
    assert client.put("/settings/two-factor", json={"policy": "all"}, headers=chef).status_code == 503


# --- Connexion d'entreprise -----------------------------------------------------------------------------------------------

class Provider:
    """Faux fournisseur : découverte, clés, jetons. `claims` : identité rendue ; `tweak` : altération du jeton."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.claims, self.tweak, self.sign = {"sub": "u-1", "preferred_username": "Carole", "email": "carole@example.org"}, {}, None
        self.challenge = self.nonce = None
        self.forms = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, body, code=200):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    u = provider.url
                    return self.reply({"issuer": u, "authorization_endpoint": f"{u}/auth", "token_endpoint": f"{u}/token", "jwks_uri": f"{u}/jwks"})
                jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(provider.key.public_key()))
                self.reply({"keys": [{**jwk, "kid": "k1", "use": "sig"}]})

            def do_POST(self):
                form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                provider.forms.append((form, self.headers.get("Authorization")))
                digest = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                if form["code"] != "bon-code" or digest != provider.challenge:
                    return self.reply({"error": "invalid_grant"}, 400)
                now = int(time.time())
                claims = {"iss": provider.url, "aud": "theia", "iat": now, "exp": now + 60, "nonce": provider.nonce, **provider.claims, **provider.tweak}
                token = (provider.sign or (lambda c: jwt.encode(c, provider.key, algorithm="RS256", headers={"kid": "k1"})))(claims)
                self.reply({"id_token": token, "access_token": "x"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def idp():
    p = Provider()
    oidc._metadata_cache.clear()
    yield p
    p.server.shutdown()
    p.server.server_close()


def configure(client, h, idp, **extra):
    r = client.put("/settings/oidc", headers=h, json={"enabled": True, "issuer": idp.url, "client_id": "theia", "client_secret": "s3cret", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def start(client, idp, next_="/library"):
    r = client.get("/auth/oidc/login", params={"next": next_}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"{idp.url}/auth?"), r.headers
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.headers["location"]).query))
    idp.challenge, idp.nonce = q["code_challenge"], q["nonce"]
    return q


def back(client, state, code="bon-code"):
    r = client.get("/auth/oidc/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"{PUBLIC}/ui/#/login?")
    return dict(urllib.parse.parse_qsl(r.headers["location"].split("?", 1)[1]))


def sso(client, idp):
    return back(client, start(client, idp)["state"])


def test_sso_creates_account_then_recognises_it(app, idp):
    client, Session, _ = app
    chef = auth(login(client, "chef"))
    out = configure(client, chef, idp, label="Compte chaîne")
    assert out["secret_set"] and "s3cret" not in json.dumps(out) and out["redirect_uri"] == f"{PUBLIC}/auth/oidc/callback"
    assert client.get("/auth/methods").json() == {"oidc": "Compte chaîne"}
    p = sso(client, idp)
    assert p["next"] == "/library" and idp.forms[-1][1].startswith("Basic ") and "client_secret" not in idp.forms[-1][0]
    r = client.post("/auth/oidc/session", json={"ticket": p["ticket"]})
    me = client.get("/auth/me", headers=auth(r)).json()
    assert (me["username"], me["auth_source"], me["is_admin"]) == ("carole", "oidc", False)
    assert client.post("/auth/oidc/session", json={"ticket": p["ticket"]}).status_code == 401      # ticket à usage unique
    assert login(client, "carole", pw="!oidc").status_code == 401
    idp.claims["preferred_username"] = "carole.dupont"                                             # renommée chez le fournisseur
    again = client.get("/auth/me", headers=auth(client.post("/auth/oidc/session", json={"ticket": sso(client, idp)["ticket"]}))).json()
    assert again["id"] == me["id"]
    policy(client, chef, "all")                                                                     # second facteur : chez le fournisseur
    h = auth(client.post("/auth/oidc/session", json={"ticket": sso(client, idp)["ticket"]}))
    assert client.get("/auth/me", headers=h).json()["two_factor_required"] is False
    client.patch(f"/users/{me['id']}", json={"is_active": False}, headers=chef)
    assert sso(client, idp) == {"sso": "disabled"}


def test_sso_never_takes_over_an_existing_account(app, idp):
    client, _, _ = app
    chef = auth(login(client, "chef"))
    configure(client, chef, idp)
    idp.claims["preferred_username"] = "alice"
    assert sso(client, idp) == {"sso": "exists"}
    configure(client, chef, idp, link_existing=True)
    h = auth(client.post("/auth/oidc/session", json={"ticket": sso(client, idp)["ticket"]}))
    assert client.get("/auth/me", headers=h).json()["username"] == "alice"
    auth(login(client, "alice"))                                                                   # son mot de passe marche toujours
    idp.claims["sub"] = "u-2"
    assert sso(client, idp) == {"sso": "exists"}                                                   # déjà rattachée à quelqu'un d'autre
    idp.claims["preferred_username"] = "chef"
    assert sso(client, idp) == {"sso": "exists"}                                                   # jamais un administrateur
    idp.claims["preferred_username"] = "nouveau"
    configure(client, chef, idp, auto_create=False)
    assert sso(client, idp) == {"sso": "unknown"}


def test_sso_groups_follow_the_provider(app, idp):
    client, Session, _ = app
    with Session() as s:
        s.add_all([Group(name="JT"), Group(name="Sport"), Group(name="Main")])
        s.commit()
        gid = {g.name: g.id for g in s.query(Group)}
    maps = [{"value": "jt", "group_id": str(gid["JT"])}, {"value": "sport", "group_id": str(gid["Sport"])}]
    configure(client, auth(login(client, "chef")), idp, group_mappings=maps)
    idp.claims["groups"] = ["jt", "autre"]
    sso(client, idp)
    with Session() as s:
        uid = s.query(User).filter_by(username="carole").one().id
        s.add(GroupMember(group_id=gid["Main"], user_id=uid))
        s.commit()
    idp.claims["groups"] = ["sport"]
    sso(client, idp)
    with Session() as s:
        assert {m.group_id for m in s.query(GroupMember).filter_by(user_id=uid)} == {gid["Sport"], gid["Main"]}


@pytest.mark.parametrize("tweak", [{"aud": "autre"}, {"iss": "https://ailleurs.example"}, {"exp": 1}, {"nonce": "x"},
                                   {"aud": ["theia", "autre"], "azp": "autre"}, {"sub": ""}])
def test_sso_refuses_bad_tokens(app, idp, tweak):
    client, Session, _ = app
    configure(client, auth(login(client, "chef")), idp)
    idp.tweak = tweak
    assert sso(client, idp) == {"sso": "token"}
    with Session() as s:
        assert s.query(User).filter_by(username="carole").count() == 0


def test_sso_refuses_unsigned_or_foreign_signature(app, idp):
    client, _, _ = app
    configure(client, auth(login(client, "chef")), idp)
    idp.sign = lambda c: jwt.encode(c, None, algorithm="none")
    assert sso(client, idp) == {"sso": "token"}
    idp.sign = lambda c: jwt.encode(c, "x" * 40, algorithm="HS256", headers={"kid": "k1"})
    assert sso(client, idp) == {"sso": "token"}
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    idp.sign = lambda c: jwt.encode(c, foreign, algorithm="RS256", headers={"kid": "k1"})
    assert sso(client, idp) == {"sso": "token"}


def test_sso_state_cookie_and_next(app, idp):
    client, _, _ = app
    configure(client, auth(login(client, "chef")), idp)
    start(client, idp)
    assert back(client, "autre-state") == {"sso": "expired"}
    q = start(client, idp)
    client.cookies.clear()                                                                          # autre navigateur : refusé
    assert back(client, q["state"]) == {"sso": "expired"}
    assert back(client, start(client, idp)["state"], code="faux") == {"sso": "provider"}
    assert back(client, start(client, idp, "//pirate.example")["state"])["next"] == "/"
    r = client.get("/auth/oidc/login", headers={"host": "10.0.0.7"}, follow_redirects=False)         # par l'IP : adresse publique d'abord
    assert r.headers["location"].startswith(f"{PUBLIC}/auth/oidc/login?")


def test_sso_settings_are_checked(app, idp):
    client, _, _ = app
    h = auth(login(client, "chef"))
    put = lambda **b: client.put("/settings/oidc", headers=h, json=b)  # noqa: E731
    assert put(enabled=True, issuer="http://exemple.org", client_id="x").status_code == 422
    assert put(enabled=True, issuer="", client_id="x").status_code == 422
    assert put(enabled=True, issuer=idp.url + "/absent", client_id="x").status_code == 422
    assert put(enabled=False, issuer=idp.url, client_id="x", ca_cert="pas un certificat").status_code == 422
    configure(client, h, idp)
    r = put(enabled=True, issuer="https://autre.example", client_id="theia")
    assert r.status_code == 422 and "ressaisissez le secret" in r.text
    assert put(enabled=False, issuer=idp.url, client_id="theia").status_code == 200
    r = client.get("/auth/oidc/login", follow_redirects=False)
    assert r.headers["location"].endswith("sso=off")
