"""Active Directory réel et jetable : contrôleur de domaine Samba AD DC dans un conteneur (vrai schéma AD : objectGUID,
sAMAccountName, userAccountControl, memberOf…), LDAPS et StartTLS avec un certificat signé par une autorité générée.
Image locale : docker build -t theia-essai-samba-ad:local tests/fixtures/samba-ad"""
import os
import shutil
import ssl
import subprocess
import time
import uuid
from pathlib import Path

import ldap_container as lc

IMAGE = os.environ.get("MAM_AD_IMAGE", "theia-essai-samba-ad:local")
BASE = "DC=essai,DC=lan"
ADMIN = "administrator@essai.lan"
ADMIN_PW = "Admin-Essai-AD-1"
SVC_DN = f"CN=svc-theia,CN=Users,{BASE}"
SVC_PW = "Service-Theia-2"
START = f"""set -e
samba-tool domain provision --realm=ESSAI.LAN --domain=ESSAI --server-role=dc --dns-backend=NONE --adminpass='{ADMIN_PW}' \
  --option='acl_xattr:security_acl_name = user.NTACL' --option='tls enabled = yes' --option='tls keyfile = /tls/server.key' \
  --option='tls certfile = /tls/server.crt' --option='tls cafile = /tls/ca.crt' >/tmp/provision.log 2>&1 || {{ tail -20 /tmp/provision.log; exit 1; }}
mkdir -p /tls && cp /certs/* /tls/ && chmod 600 /tls/server.key
exec samba --foreground --no-process-group --debug-stdout --option='server services = ldap, cldap, kdc, winbindd'"""


def available() -> bool:
    return bool(shutil.which("docker")) and \
        subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0


def start(tmp: Path) -> dict:
    """Domaine ESSAI.LAN prêt ; renvoie {name, ldaps, plain, ca, admin (ldap3)}. À arrêter : stop()."""
    from ldap3 import Connection, Server, Tls
    ca = lc.certs(tmp)
    name = f"mam-ad-essai-{uuid.uuid4().hex[:6]}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--hostname", "dc1", "--memory", "1g", "--cpus", "2",
                    "-p", "127.0.0.1::636", "-p", "127.0.0.1::389", "-v", f"{tmp}:/certs:ro,z", IMAGE, "sh", "-c", START],
                   check=True, capture_output=True)
    try:
        server = Server("localhost", port=lc.port(name, 636), use_ssl=True, tls=Tls(validate=ssl.CERT_REQUIRED, ca_certs_data=ca))
        deadline, admin = time.time() + 90, None
        while admin is None and time.time() < deadline:
            try:
                admin = Connection(server, ADMIN, ADMIN_PW, auto_bind=True, raise_exceptions=True)
            except Exception:  # noqa: BLE001 - domaine en création
                time.sleep(1)
        if admin is None:
            p = subprocess.run(["docker", "logs", "--tail", "40", name], capture_output=True, text=True)
            raise RuntimeError(f"contrôleur AD d'essai non démarré :\n{p.stdout}{p.stderr}")
        return {"name": name, "ldaps": lc.port(name, 636), "plain": lc.port(name, 389), "ca": ca, "admin": admin}
    except BaseException:
        stop(name)
        raise


def tool(d: dict, script: str) -> str:
    """Commandes samba-tool dans le contrôleur (création de comptes et de groupes comme un administrateur AD)."""
    p = subprocess.run(["docker", "exec", "-i", d["name"], "sh", "-e"], input=script, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(p.stdout + p.stderr)
    return p.stdout


def stop(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
