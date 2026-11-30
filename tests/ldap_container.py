"""Annuaire OpenLDAP réel dans un conteneur (osixia/openldap) pour les essais : autorité et certificat générés,
LDAPS (636) et StartTLS (389), compte de service en lecture seule, comptes alice / bob / admin (homonyme d'un
compte local), groupe « regie » (alice). Utilisé par tests/test_ldap_real.py et l'e2e (tests/e2e/ldap_fixture.py)."""
import datetime as dt
import os
import shutil
import ssl
import subprocess
import time
import uuid
from pathlib import Path

IMAGE = os.environ.get("MAM_LDAP_IMAGE", "osixia/openldap:1.5.0")
ADMIN_PW = "admin-ldap-essai-1"
RO_PW = "lecture-seule-essai-2"
USERS = (("alice", "Alice Martin", "alice@example.org", "Alice-mot-de-passe-1"),
         ("bob", "Bob Durand", "bob@example.org", "Bob-mot-de-passe-2"),
         ("admin", "Homonyme", None, "Homonyme-3"))


def available() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0


def certs(tmp: Path) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Autorité d'essai Theia")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
          .not_valid_after(now + dt.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                       key_encipherment=False, data_encipherment=False, key_agreement=False,
                                       encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)   # slapd (GnuTLS) de l'image : RSA
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    pem = lambda c: c.public_bytes(serialization.Encoding.PEM)  # noqa: E731
    (tmp / "ca.crt").write_bytes(pem(ca))
    (tmp / "server.crt").write_bytes(pem(cert))
    (tmp / "server.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                                       serialization.NoEncryption()))
    if shutil.which("openssl"):   # paramètres DH fournis : sinon OpenLDAP les génère (~1 min) au démarrage
        # Groupe standard ffdhe2048 (RFC 7919), au format PKCS#3 attendu par GnuTLS (pas X9.42).
        subprocess.run(["openssl", "genpkey", "-genparam", "-algorithm", "DH", "-pkeyopt", "dh_param:ffdhe2048",
                        "-out", str(tmp / "dhparam.pem")], check=True, capture_output=True)
    for f in tmp.iterdir():
        f.chmod(0o644)
    tmp.chmod(0o755)
    return pem(ca).decode()


def port(name, inner):
    out = subprocess.run(["docker", "port", name, f"{inner}/tcp"], capture_output=True, text=True, check=True).stdout
    return int(out.strip().splitlines()[0].rsplit(":", 1)[1])



def start(tmp: Path) -> dict:
    """Démarre et remplit l'annuaire ; renvoie {name, ldaps, plain, ca, admin (connexion ldap3)}. À arrêter : stop()."""
    from ldap3 import Connection, Server, Tls
    ca_pem = certs(tmp)
    name = f"mam-ldap-essai-{uuid.uuid4().hex[:6]}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", "127.0.0.1::636", "-p", "127.0.0.1::389",
                    "-e", "LDAP_DOMAIN=example.org", "-e", "LDAP_ORGANISATION=Essai", "-e", f"LDAP_ADMIN_PASSWORD={ADMIN_PW}",
                    "-e", "LDAP_READONLY_USER=true", "-e", f"LDAP_READONLY_USER_PASSWORD={RO_PW}",
                    "-e", "LDAP_TLS_CRT_FILENAME=server.crt", "-e", "LDAP_TLS_KEY_FILENAME=server.key",
                    "-e", "LDAP_TLS_CA_CRT_FILENAME=ca.crt", "-e", "LDAP_TLS_VERIFY_CLIENT=never",
                    "-e", "LDAP_TLS_DH_PARAM_FILENAME=dhparam.pem",
                    "-v", f"{tmp}:/container/service/slapd/assets/certs", IMAGE, "--copy-service"],
                   check=True, capture_output=True)
    try:
        ldaps, plain = port(name, 636), port(name, 389)
        server = Server("localhost", port=ldaps, use_ssl=True, tls=Tls(validate=ssl.CERT_REQUIRED, ca_certs_data=ca_pem))
        deadline = time.time() + 150
        admin = None
        while time.time() < deadline:
            try:
                admin = Connection(server, "cn=admin,dc=example,dc=org", ADMIN_PW, auto_bind=True)
                break
            except Exception:  # noqa: BLE001 - serveur en démarrage
                time.sleep(1)
        if admin is None:
            logs = subprocess.run(["docker", "logs", "--tail", "30", name], capture_output=True, text=True).stdout
            raise RuntimeError(f"annuaire d'essai non démarré :\n{logs}")
        admin.add("ou=people,dc=example,dc=org", "organizationalUnit")
        admin.add("ou=groups,dc=example,dc=org", "organizationalUnit")
        for uid, cn, mail, pw in USERS:
            attrs = {"uid": uid, "cn": cn, "sn": cn.split()[-1], "userPassword": pw}
            if mail:
                attrs["mail"] = mail
            if not admin.add(f"uid={uid},ou=people,dc=example,dc=org", ["inetOrgPerson"], attrs):
                raise RuntimeError(str(admin.result))
        if not admin.add("cn=regie,ou=groups,dc=example,dc=org", ["groupOfUniqueNames"],
                         {"cn": "regie", "uniqueMember": ["uid=alice,ou=people,dc=example,dc=org"]}):
            raise RuntimeError(str(admin.result))
        return {"name": name, "ldaps": ldaps, "plain": plain, "ca": ca_pem, "admin": admin}
    except BaseException:
        stop(name)
        raise


def stop(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
