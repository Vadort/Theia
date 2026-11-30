"""Annuaire OpenLDAP réel pour l'e2e : `start DOSSIER` écrit DOSSIER/ldap.json (ports, autorité, comptes) ;
`stop NOM` le retire. Sans Docker ou sans l'image : ldap.json n'est pas créé (le parcours e2e réel est ignoré)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ldap_container as lc  # noqa: E402

if sys.argv[1] == "start":
    work = Path(sys.argv[2])
    if not lc.available():
        print("annuaire d'essai indisponible (Docker ou image absents) : parcours AD/LDAP réel ignoré")
        sys.exit(0)
    certs = work / "ldapcerts"
    certs.mkdir(parents=True, exist_ok=True)
    d = lc.start(certs)
    d["admin"].unbind()
    (work / "ldap.json").write_text(json.dumps({"name": d["name"], "ldaps": d["ldaps"], "plain": d["plain"], "ca": d["ca"],
                                                "bind_password": lc.RO_PW,
                                                "alice_password": lc.USERS[0][3]}))
    print(d["name"])
else:
    lc.stop(sys.argv[2])
