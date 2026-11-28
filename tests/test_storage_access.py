"""Droits réels des stockages et choix de la destination d'un ingest SRT :
- le service de montage mesure les droits (liste, écriture, relecture, suppression d'un fichier témoin) au montage,
  puis toutes les heures ; non monté ou désactivé : droits non confirmés ;
- destination d'un ingest : jamais un stockage de playout (ply), ni en lecture seule, écriture seule, sans accès ou
  aux droits non confirmés — refusé par l'API même par requête directe ; le stockage déjà affecté reste conservable ;
- « Send to » inchangé : les stockages ply restent des destinations, quels que soient ces filtres."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from mam.models import IngestSource, Storage
from mam.storages.mounter import Mounter, probe_access
from test_storages import FakeMounterClient, api, smb  # noqa: F401  (fixtures)

SRC = {"name": "Plateau", "protocol": "srt", "config": {"port": 9000, "passphrase": "phrase-secrete-42"}}


# --- Mesure des droits ---------------------------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="les droits POSIX ne limitent pas root")
def test_probe_access_measures_real_rights(tmp_path):
    rw, ro, wo, none = (tmp_path / n for n in ("rw", "ro", "wo", "none"))
    for d, mode in ((rw, 0o700), (ro, 0o500), (wo, 0o300), (none, 0o000)):
        d.mkdir()
        os.chmod(d, mode)
    try:
        assert probe_access(str(rw), read_only=False) == "rw"
        assert probe_access(str(ro), read_only=False) == "ro"
        assert probe_access(str(wo), read_only=False) == "wo"
        assert probe_access(str(none), read_only=False) == "none"
        assert probe_access(str(rw), read_only=True) == "ro"            # monté en lecture seule : aucune écriture tentée
        assert os.listdir(rw) == []                                     # fichier témoin supprimé
    finally:
        for d in (rw, ro, wo, none):
            os.chmod(d, 0o700)


def test_mounter_checks_access_at_mount_then_hourly(ctx, tmp_path):
    from mam.permissions import create_folder
    _, _, Session, _ = ctx
    with Session() as s:
        folder = create_folder(s, "NAS", None)
        st = Storage(name="NAS", protocol="nfs", host="nas", share="/v", options={"version": "4.1"}, read_only=False,
                     folder_id=folder.id)
        s.add(st)
        s.commit()
        sid = st.id
    mounted: set[str] = set()
    probes: list[str] = []
    clock = [1_000_000.0]

    def runner(args, timeout):                                           # mount -t <type> <source> <cible> -o …
        if args[0] == "mount":
            mounted.add(args[4])
        else:                                                            # umount <cible>
            mounted.discard(args[-1])
        return 0, ""
    stat = lambda p: os.statvfs(str(tmp_path))
    m = Mounter(Session, str(tmp_path / "root"), str(tmp_path / "creds"), runner=runner, is_mount=lambda p: p in mounted,
                stat=stat, access_probe=lambda p, ro: probes.append(p) or "rw", clock=lambda: clock[0])
    m.reconcile()                                                        # montage : droits mesurés
    with Session() as s:
        st = s.get(Storage, sid)
        assert st.state == "mounted" and st.access == "rw" and st.access_checked_at is not None
    m.reconcile()                                                        # moins d'une heure : pas de nouvelle mesure
    assert len(probes) == 1
    with Session() as s:
        s.get(Storage, sid).access_checked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        s.commit()
    clock[0] = datetime.now(timezone.utc).timestamp()
    m.reconcile()
    assert len(probes) == 2                                              # revérifié toutes les heures
    mounted.clear()                                                      # montage perdu : droits non confirmés
    m.access_probe = lambda p, ro: None
    m.reconcile()
    with Session() as s:
        assert s.get(Storage, sid).access is None
    with Session() as s:
        s.get(Storage, sid).enabled = False
        s.get(Storage, sid).access = "rw"
        s.commit()
    m.reconcile()                                                        # désactivé : non confirmés
    with Session() as s:
        assert s.get(Storage, sid).access is None and s.get(Storage, sid).state == "unmounted"


# --- Destination d'un ingest ----------------------------------------------------------------------------

def make(Session, folders, name, **values):
    with Session() as s:
        st = Storage(name=name, protocol="smb", host="nas.local", share=name.lower(), options={}, folder_id=folders["nas"],
                     state="mounted", **values)
        s.add(st)
        s.commit()
        return st.id


@pytest.mark.parametrize("values, why", [
    ({"read_only": False, "access": "rw", "tags": ["ply"]}, "playout"),
    ({"read_only": True, "access": "ro"}, "lecture seule"),
    ({"read_only": False, "access": "ro"}, "lecture seule constatée"),
    ({"read_only": False, "access": "wo"}, "écriture sans lecture"),
    ({"read_only": False, "access": "none"}, "ni lecture ni écriture"),
    ({"read_only": False, "access": None}, "droits non confirmés"),
])
def test_ingest_target_refused_by_api_even_by_direct_request(api, values, why):
    client, Session, _, _, folders, login, _ = api
    sid = make(Session, folders, "Cible", **values)
    body = {**SRC, "folder_id": str(folders["nas"]), "storage_id": str(sid)}
    r = client.post("/ingest/sources", headers=login("admin"), json=body)
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "storage_id" and why in r.json()["detail"][0]["msg"]
    r = client.post("/ingest/sources/test", headers=login("admin"), json=body)
    assert r.status_code == 422                                          # test de configuration : même règle


def test_ingest_target_with_confirmed_read_write_accepted_and_listed(api):
    client, Session, _, _, folders, login, _ = api
    ok = make(Session, folders, "Rédaction", read_only=False, access="rw")
    ply = make(Session, folders, "Antenne", read_only=False, access="rw", tags=["ply"])
    unk = make(Session, folders, "Archives", read_only=False, access=None)
    h = login("admin")
    items = {s["name"]: s for s in client.get("/storages", headers=h).json()["items"]}
    assert items["Rédaction"]["ingest_target"] is True and items["Rédaction"]["access"] == "rw"
    assert items["Antenne"]["ingest_target"] is False and items["Archives"]["ingest_target"] is False
    r = client.post("/ingest/sources", headers=h, json={**SRC, "folder_id": str(folders["nas"]), "storage_id": str(ok)})
    assert r.status_code == 201
    src = r.json()["id"]
    # coupure passagère : le stockage déjà affecté reste conservable (renommer la source ne la fait pas basculer)…
    with Session() as s:
        s.get(Storage, ok).access = None
        s.commit()
    r = client.patch(f"/ingest/sources/{src}", headers=h, json={"name": "Plateau B", "storage_id": str(ok), "storage_subdir": "Direct"})
    assert r.status_code == 200 and r.json()["storage_id"] == str(ok)
    # … mais en choisir un autre exige lecture et écriture confirmées (jamais ply)
    for other in (unk, ply):
        r = client.patch(f"/ingest/sources/{src}", headers=h, json={"storage_id": str(other)})
        assert r.status_code == 422
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(src)).storage_id == ok


def test_send_to_still_offers_ply_storages(api):
    """« Send to » n'est pas concerné par la règle des ingests : les stockages ply restent des destinations."""
    from mam.auth import hash_password  # noqa: F401
    from mam.models import Asset, AssetStatus
    client, Session, _, _, folders, login, _ = api
    ply = make(Session, folders, "Antenne", read_only=False, access=None, tags=["ply"])
    with Session() as s:
        a = Asset(title="JT", filename="jt.mxf", mime_type="application/mxf", size_bytes=10, storage_key="originals/jt",
                  folder_id=folders["nas"], status=AssetStatus.INDEXED)
        s.add(a)
        s.commit()
        aid = a.id
    opts = client.get(f"/assets/{aid}/send-options", headers=login("admin")).json()
    assert [t["id"] for t in opts["targets"]] == [str(ply)]


def test_inherited_and_frozen_mounts_are_remounted(ctx, tmp_path):
    """Un montage CIFS/NFS reste lié à l'espace de noms réseau du conteneur qui l'a créé : après un redémarrage du
    service de montage, les montages hérités sont refaits ; un montage qui ne répond plus est refait au passage suivant."""
    from mam.permissions import create_folder
    _, _, Session, _ = ctx
    with Session() as s:
        folder = create_folder(s, "NAS", None)
        st = Storage(name="NAS", protocol="nfs", host="nas", share="/v", options={"version": "4.1"}, read_only=False,
                     folder_id=folder.id, state="mounted", revision=3, mounted_revision=3, access="rw")
        s.add(st)
        s.commit()
        sid = st.id
    target = str(tmp_path / "root" / str(sid))
    mounted = {target}                                                   # monté par l'instance précédente
    calls: list[str] = []

    def runner(args, timeout):
        calls.append(args[0])
        if args[0] == "mount":
            mounted.add(args[4])
        else:
            mounted.discard(args[-1])
        return 0, ""
    responding = [True]
    stat = lambda p: os.statvfs(str(tmp_path)) if responding[0] else None
    m = Mounter(Session, str(tmp_path / "root"), str(tmp_path / "creds"), runner=runner, is_mount=lambda p: p in mounted,
                stat=stat, access_probe=lambda p, ro: "rw")
    m.reconcile()
    assert calls == ["umount", "mount"]                                   # montage hérité : démonté puis remonté
    calls.clear()
    m.reconcile()
    assert calls == []                                                    # ensuite : simple vérification
    responding[0] = False                                                 # session perdue : le montage ne répond plus
    m.reconcile()
    with Session() as s:
        assert s.get(Storage, sid).state == "error" and s.get(Storage, sid).mounted_revision is None
    responding[0] = True
    m.reconcile()                                                         # passage suivant : remonté
    assert calls == ["umount", "mount"]
    with Session() as s:
        assert s.get(Storage, sid).state == "mounted" and s.get(Storage, sid).access == "rw"


def test_mount_table_detects_mounts_without_touching_the_share(monkeypatch, tmp_path):
    """Un montage figé ne répond pas à stat : la détection lit la table du noyau, jamais le partage."""
    from mam.storages import mounter
    table = tmp_path / "mounts"
    table.write_text("//nas/partage /storages/abc cifs rw 0 0\nnas:/v /storages/with\\040space nfs rw 0 0\n")
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(table, *a, **k) if p == "/proc/self/mounts" else real_open(p, *a, **k))
    monkeypatch.setattr(mounter.os.path, "ismount", lambda p: (_ for _ in ()).throw(AssertionError("stat interdit")))
    assert mounter.in_mount_table("/storages/abc") and mounter.in_mount_table("/storages/abc/")
    assert mounter.in_mount_table("/storages/with space") and not mounter.in_mount_table("/storages/autre")
