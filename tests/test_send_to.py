"""« Send to » vers un stockage de playout (étiquette ply), au profil PAD CST-RT-040 :
- API : destinations ply seulement, profil annoncé, anti-écrasement (nom libre proposé, remplacement confirmé),
  envois en double refusés, noms invalides, relance unique, droits ;
- service d'envoi (outils simulés, rapides et déterministes) : copie sans transcodage d'un média déjà conforme,
  transcodage direct, non-conformité (fichier jamais publié), stockage indisponible, transfert interrompu, reprise
  après arrêt, place FFmpeg attendue, dossier temporaire toujours supprimé. Les mêmes scénarios avec les vrais outils
  (FFmpeg, bmx) : tests/test_send_pad.py ;
- stockages ply : jamais indexés ni surveillés (API, planificateur, scans, revérification), refusés comme cible d'ingest."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import (AppSetting, Asset, AssetStatus, FolderGrant, FolderRole, IngestSource, SendJob, Storage,
                        StoragePendingFile, StorageScan, User)
from mam.permissions import create_folder
from mam.send import Sender, ToolError, default_filename, suggest_name, validate_filename
from mam.storage import ObjectNotFound
from test_storages import FakeMounterClient, api, scan_env, smb  # noqa: F401  (fixtures)

PASSWORD = "mot de passe de test 42"
ORIGINAL = b"ORIGINAL" * 500


class Store:
    """Stockage objet en mémoire (originaux) ; `fail_after` : lecture interrompue après N octets."""

    def __init__(self, objects=None, fail_after: int | None = None):
        self.objects, self.fail_after = dict(objects or {}), fail_after

    def size(self, key):
        if key not in self.objects:
            raise ObjectNotFound(key)
        return len(self.objects[key])

    def download(self, key, fileobj):
        if key not in self.objects:
            raise ObjectNotFound(key)
        data = self.objects[key]
        if self.fail_after is not None:
            fileobj.write(data[: self.fail_after])
            raise OSError(5, "Input/output error")
        for i in range(0, len(data), 512):
            fileobj.write(data[i:i + 512])


def conform_probe(duration=60.0, fmt="mxf"):
    v = {"codec_type": "video", "codec_name": "mpeg2video", "profile": "4:2:2", "width": 1920, "height": 1080,
         "r_frame_rate": "25/1", "field_order": "tt", "pix_fmt": "yuv422p", "color_primaries": "bt709",
         "display_aspect_ratio": "16:9", "bit_rate": "50000000"}
    a = [{"codec_type": "audio", "codec_name": "pcm_s24le", "sample_rate": "48000", "channels": 1} for _ in range(8)]
    return {"format": {"format_name": fmt, "duration": str(duration)}, "streams": [v, *a]}


def mp4_probe(duration=60.0):
    return {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": str(duration)},
            "streams": [{"codec_type": "video", "codec_name": "h264", "profile": "High", "width": 1280, "height": 720,
                         "r_frame_rate": "50/1", "field_order": "progressive", "pix_fmt": "yuv420p"},
                        {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}]}


R128 = "lavfi.r128.S={s}\nlavfi.r128.I={i}\nlavfi.r128.LRA={lra}\nlavfi.r128.true_peak={tp}\n"


class FakeTools:
    """Outils simulés : écrivent les fichiers que produiraient FFmpeg, raw2bmx et mxf2raw."""

    def __init__(self, src_loudness=-23.0, src_tp=0.1, gamut=0.0, final_loudness=-23.0, shim="HIGH_HD_2014", fail=None):
        self.src_loudness, self.src_tp, self.gamut, self.final_loudness, self.shim = src_loudness, src_tp, gamut, final_loudness, shim
        self.fail = fail or {}
        self.calls: list[str] = []

    def prefix(self, work):
        return work

    def run(self, tool, args, work, timeout, on_progress=None, duration=None, idle_timeout=None):
        joined = " ".join(args)
        kind = ("loudness" if "src_r128" in joined else "qc" if "qc_gamut" in joined else "transcode") if tool == "ffmpeg" else tool
        self.calls.append(kind)
        if kind in self.fail:
            raise ToolError(self.fail[kind])
        w = lambda name, text: open(os.path.join(work, name), "w").write(text)
        if kind == "loudness":
            w("src_r128.txt", R128.format(s=self.src_loudness, i=self.src_loudness, lra=5, tp=self.src_tp))
        elif kind == "transcode" and os.path.basename(args[-1]).startswith("pivot."):   # format pivot produit
            self.calls[-1] = "pivot"
            open(args[-1], "wb").write(b"PIVOT-PRODUIT")
        elif kind == "transcode":
            for f in ["v.m2v", *[f"a{t}.wav" for t in range(1, 9)]]:
                w(f, "x")
        elif kind == "raw2bmx":
            open(os.path.join(work, "pad.mxf"), "wb").write(b"PAD-MXF-AS10")
        elif kind == "mxf2raw":
            w("qc_info.txt", f"op_label : OP1A (x)\nframe_wrapped : true\nmaterial : 10:00:00:00\nfile_source : 10:00:00:00\n"
                             f"shim_name : {self.shim}\n" + "essence_kind : Picture\n" + "essence_kind : Sound\n" * 8)
            w("qc_tc.txt", "# header\n00:00:00:00 10:00:00:00 10:00:00:00 a b c d e f 10:00:00:00\n")
        elif kind == "qc":
            w("qc_gamut.txt", f"frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG={self.gamut * 65535}\n")
            w("qc_r128.txt", R128.format(s=self.final_loudness, i=self.final_loudness, lra=5, tp=0.1))


@pytest.fixture
def env(api):
    client, Session, queue, fake, folders, login, root = api
    with Session() as s:
        ply_folder = create_folder(s, "Playout", None)
        op = User(email="operateur@example.org", password_hash=hash_password(PASSWORD), is_admin=False)
        s.add(op)
        s.flush()
        # opérateur : lecture du NAS (médias), dépôt dans le dossier du stockage de playout
        s.add_all([FolderGrant(folder_id=folders["nas"], user_id=op.id, role=FolderRole.READER),
                   FolderGrant(folder_id=ply_folder.id, user_id=op.id, role=FolderRole.CONTRIBUTOR)])
        ply = Storage(name="Playout A", protocol="smb", host="ply.local", share="air", options={}, read_only=False,
                      folder_id=ply_folder.id, state="mounted", tags=["ply"], scan_interval_minutes=0)
        nas = Storage(name="NAS rushes", protocol="nfs", host="nas", share="/v", options={}, read_only=False,
                      folder_id=folders["nas"], state="mounted")
        asset = Asset(title="JT 13h — ouverture", filename="jt.mxf", mime_type="application/mxf", size_bytes=len(ORIGINAL),
                      storage_key="originals/jt", folder_id=folders["nas"], status=AssetStatus.INDEXED,
                      media_metadata={"detected_kind": "video"}, duration_seconds=60.0)
        s.add_all([ply, nas, asset, AppSetting(key="pivot", value={"profile": "mxf_xdcam_hd422", "auto": True})])   # MXF choisi
        s.commit()
        ids = {"ply": ply.id, "nas": nas.id, "asset": asset.id, "ply_folder": ply_folder.id}
    (root / str(ids["ply"])).mkdir(parents=True)

    def login_op():
        r = client.post("/auth/login", json={"email": "operateur@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, queue, folders, login, login_op, root, ids


def sender(Session, queue, root, store=None, tools=None, probe=None, **kw):
    """Service d'envoi : source déjà conforme par défaut (sonde et outils simulés)."""
    store = store or Store({"originals/jt": ORIGINAL})
    probe = probe or (lambda path: conform_probe())
    return Sender(Session, store, queue, str(root), require_mount=False, tools=tools or FakeTools(), probe=probe, **kw)


def job(Session, send_id):
    with Session() as s:
        return s.get(SendJob, uuid.UUID(send_id))


def skip_wait(Session):
    """L'attente avant le nouvel essai est écoulée."""
    from datetime import timedelta

    from mam.send import utcnow
    with Session() as s:
        for j in s.query(SendJob).filter(SendJob.retry_at.is_not(None)):
            j.retry_at = utcnow() - timedelta(seconds=1)
        s.commit()


def ply_file(root, ids, rel):
    return root / str(ids["ply"]) / rel


def leftovers(root, ids):
    return [p for p in os.walk(root / str(ids["ply"])) for name in p[1] + p[2] if name.startswith(".theia-send-")]


# --- Profil annoncé, copie sans transcodage ------------------------------------------------------------

def test_conform_media_copied_without_transcoding_and_published_atomically(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login_op()
    opts = client.get(f"/assets/{ids['asset']}/send-options", headers=h).json()
    assert [t["name"] for t in opts["targets"]] == ["Playout A"]                 # ply seulement (pas le NAS indexé)
    assert opts["source"]["profile"] == "pad_cst_rt040" and "AS-10 HIGH_HD_2014" in opts["source"]["label"]
    assert opts["default_filename"] == "JT 13h - ouverture.mxf"
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "storage_subdir": "Antenne"})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert r.json()["status"] == "pending" and r.json()["path"] == "Antenne/JT 13h - ouverture.mxf"
    tools = FakeTools()
    assert sender(Session, queue, root, tools=tools).run_once() is True
    j = job(Session, sid)
    assert j.status == "done" and j.mode == "copy" and j.progress == 100 and j.qc["conform"] is True
    assert "transcode" not in tools.calls and "raw2bmx" not in tools.calls        # aucun transcodage
    assert ply_file(root, ids, "Antenne/JT 13h - ouverture.mxf").read_bytes() == ORIGINAL   # l'original tel quel
    assert leftovers(root, ids) == []                                             # dossier temporaire supprimé
    out = client.get(f"/assets/{ids['asset']}/sends", headers=h).json()
    assert out[0]["status"] == "done" and out[0]["mode"] == "copy" and out[0]["qc"]["conform"] is True


def test_non_conform_media_transcoded_directly_with_loudness_corrected(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    tools = FakeTools(src_loudness=-30.0, src_tp=0.05)                            # −30 LUFS, crêtes −26 dBTP
    probe = lambda path: conform_probe() if path.endswith("pad.mxf") else mp4_probe()
    sender(Session, queue, root, tools=tools, probe=probe).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done" and j.mode == "transcode" and j.qc["conform"] is True
    assert tools.calls == ["loudness", "transcode", "raw2bmx", "mxf2raw", "qc"]
    assert any("gain linéaire de +7.0 dB" in c for c in j.qc["corrections"])
    assert ply_file(root, ids, "JT 13h - ouverture.mxf").read_bytes() == b"PAD-MXF-AS10"
    assert leftovers(root, ids) == []


def test_non_conformity_detected_never_published(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    probe = lambda path: conform_probe() if path.endswith("pad.mxf") else mp4_probe()
    # niveaux vidéo hors tolérance après transcodage
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "a.mxf"})
    sender(Session, queue, root, tools=FakeTools(gamut=0.05), probe=probe).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "non conforme" in j.error and "Niveaux vidéo" in j.error
    assert [c["key"] for c in j.qc["checks"] if not c["ok"]] == ["levels"] and j.qc["conform"] is False
    assert not ply_file(root, ids, "a.mxf").exists() and leftovers(root, ids) == []
    # sonie non corrigeable sans limiteur (crêtes trop hautes) : refus avant tout transcodage
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "b.mxf"})
    tools = FakeTools(src_loudness=-30.0, src_tp=0.8)                             # −1,9 dBTP : +7 dB impossible
    sender(Session, queue, root, tools=tools, probe=probe).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "limiteur" in j.error and tools.calls == ["loudness"]
    assert not ply_file(root, ids, "b.mxf").exists()
    # source « presque » conforme mais niveaux vidéo hors tolérance : refus sans transcodage inutile
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "c.mxf"})
    tools = FakeTools(gamut=0.2)
    sender(Session, queue, root, tools=tools).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "EBU R 103" in j.error and "transcode" not in tools.calls


def test_conform_source_with_wrong_as10_metadata_is_rewrapped(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    tools = FakeTools(shim="Sample File")

    class Tools(FakeTools):                                                       # le fichier produit a le bon shim
        def run(self, tool, args, work, *a, **k):
            self.shim = "HIGH_HD_2014" if any("pad.mxf" in x for x in args) else "Sample File"
            return super().run(tool, args, work, *a, **k)
    tools = Tools()
    sender(Session, queue, root, tools=tools).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done" and j.mode == "transcode" and any("réencapsulée" in n for n in j.qc["notes"])
    assert "transcode" in tools.calls and any("vidéo recopiée" in n for n in j.qc["notes"])


# --- Anti-écrasement ---------------------------------------------------------------------------------

def test_existing_name_refused_with_suggestion_then_overwrite_on_confirmation(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    ply_file(root, ids, "JT.mxf").write_bytes(b"ancien")
    h = login_op()
    body = {"storage_id": str(ids["ply"]), "filename": "JT.mxf"}
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "exists" and r.json()["detail"]["suggestion"] == "JT (2).mxf"
    with Session() as s:
        assert s.scalar(select(SendJob)) is None                               # rien n'est lancé
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={**body, "overwrite": True})
    assert r.status_code == 201
    sender(Session, queue, root).run_once()
    assert ply_file(root, ids, "JT.mxf").read_bytes() == ORIGINAL


def test_file_appearing_before_copy_is_never_overwritten(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "x.mxf"})
    ply_file(root, ids, "x.mxf").write_bytes(b"pose par le playout")
    sender(Session, queue, root).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "existe déjà" in j.error
    assert ply_file(root, ids, "x.mxf").read_bytes() == b"pose par le playout"


def test_file_appearing_during_processing_is_never_overwritten(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "y.mxf"})

    class Tools(FakeTools):
        def run(self, tool, args, work, *a, **k):
            if tool == "mxf2raw":
                ply_file(root, ids, "y.mxf").write_bytes(b"concurrent")
            return super().run(tool, args, work, *a, **k)
    sender(Session, queue, root, tools=Tools()).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "apparu" in j.error and ply_file(root, ids, "y.mxf").read_bytes() == b"concurrent"
    assert leftovers(root, ids) == []


def test_duplicate_active_send_refused(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    body = {"storage_id": str(ids["ply"]), "filename": "a.mxf"}
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json=body).status_code == 201
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate"


@pytest.mark.parametrize("name", ["../evil.mxf", "a/b.mxf", ".cache", "", "x" * 201, "a\x00b"])
def test_invalid_filenames_refused(env, name):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": name or " "})
    assert r.status_code == 422 and "filename" in r.json()["detail"][0]["loc"]


def test_filename_helpers():
    assert default_filename("JT/13h: ouverture?", "mxf") == "JT_13h_ ouverture.mxf"
    assert validate_filename("  Sujet été (v2).mxf ") == "Sujet été (v2).mxf"
    with pytest.raises(ValueError):
        validate_filename("a/b")


def test_suggest_name(tmp_path):
    (tmp_path / "a.mxf").write_bytes(b"")
    (tmp_path / "a (2).mxf").write_bytes(b"")
    assert suggest_name(str(tmp_path), "a.mxf") == "a (3).mxf"


# --- Stockage indisponible, transfert interrompu, reprise ----------------------------------------------

def test_interrupted_transfer_retried_then_failed_and_nothing_left(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    s = sender(Session, queue, root, store=Store({"originals/jt": ORIGINAL}, fail_after=100))
    for attempt in (1, 2):
        s.run_once()
        j = job(Session, r.json()["id"])
        assert j.status == "pending" and j.attempts == attempt and "nouvel essai" in j.detail
        assert s.run_once() is False and job(Session, r.json()["id"]).attempts == attempt    # pas tout de suite
        skip_wait(Session)
    s.run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "3 tentatives" in j.error
    assert os.listdir(root / str(ids["ply"])) == []                            # ni fichier final ni temporaire


def test_retry_failed_send_once_with_new_name(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login_op()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "a.mxf"})
    sid = r.json()["id"]
    assert client.post(f"/sends/{sid}/retry", headers=h, json={}).status_code == 409   # pas en échec : refus
    with Session() as s:
        j = s.get(SendJob, uuid.UUID(sid))
        j.status, j.error, j.qc = "failed", "test", {"conform": False}
        s.commit()
    ply_file(root, ids, "a.mxf").write_bytes(b"x")
    r = client.post(f"/sends/{sid}/retry", headers=h, json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "exists"
    r = client.post(f"/sends/{sid}/retry", headers=h, json={"filename": "a (2).mxf"})
    assert r.status_code == 202 and r.json()["status"] == "pending" and r.json()["filename"] == "a (2).mxf"
    assert r.json()["qc"] is None                                                # ancien rapport effacé
    assert client.post(f"/sends/{sid}/retry", headers=h, json={}).status_code == 409   # double clic : une seule relance
    sender(Session, queue, root).run_once()
    assert ply_file(root, ids, "a (2).mxf").read_bytes() == ORIGINAL and ply_file(root, ids, "a.mxf").read_bytes() == b"x"


def test_interrupted_service_resumed_and_leftover_temp_removed(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    sid = r.json()["id"]
    stale = root / str(ids["ply"]) / f".theia-send-{sid}"
    stale.mkdir()
    (stale / "pad.mxf").write_bytes(b"partiel")                                  # reste d'un arrêt brutal
    with Session() as s:
        j = s.get(SendJob, uuid.UUID(sid))
        j.status, j.heartbeat_at = "processing", datetime.now(timezone.utc) - timedelta(minutes=10)
        s.commit()
    s = sender(Session, queue, root)
    assert s.recover_stale() == 1
    s.run_once()
    assert job(Session, sid).status == "done" and not stale.exists()
    assert ply_file(root, ids, "JT 13h - ouverture.mxf").read_bytes() == ORIGINAL


def test_unavailable_storage_waits_then_failures_are_explained(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    with Session() as s:
        s.get(Storage, ids["ply"]).state = "error"
        s.commit()
    sender(Session, queue, root).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "pending" and "non monté" in j.detail                     # attend la reconnexion
    with Session() as s:
        s.get(Storage, ids["ply"]).state = "mounted"
        s.commit()
    os.chmod(root / str(ids["ply"]), 0o500)                                       # partage en lecture seule côté serveur
    try:
        sender(Session, queue, root).run_once()
    finally:
        os.chmod(root / str(ids["ply"]), 0o700)
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "écriture refusée" in j.error
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "big.mxf"})
    sender(Session, queue, root, free_bytes=lambda p: 10 * 1024 ** 2).run_once()  # 10 Mo libres
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "espace insuffisant" in j.error and leftovers(root, ids) == []


def test_ffmpeg_slot_awaited_before_each_container(env, monkeypatch):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    monkeypatch.setattr("mam.send.time.sleep", lambda s: None)
    seen = []

    class Slots:
        def __init__(self):
            self.free = 0

        def try_acquire(self):
            self.free += 1
            if self.free % 2:                                                     # 1re demande : limite atteinte
                return None
            seen.append(job(Session, r.json()["id"]).detail)                      # étape affichée pendant l'attente
            return "jeton"

        def hold(self, token):
            from contextlib import nullcontext
            return nullcontext()
    sender(Session, queue, root, slots=Slots()).run_once()
    assert job(Session, r.json()["id"]).status == "done"
    assert seen and all("en attente d'une place FFmpeg (12 au plus)" in d for d in seen)   # chaque conteneur a attendu


def test_rights_checked_by_api(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    body = {"storage_id": str(ids["ply"])}
    # « lecteur » lit le média mais ne peut pas déposer dans le dossier du stockage de playout
    assert client.get(f"/assets/{ids['asset']}/send-options", headers=login("lecteur")).json()["targets"] == []
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login("lecteur"), json=body).status_code == 403
    # « autre » ne voit pas le média
    assert client.post(f"/assets/{ids['asset']}/sends", headers=login("autre"), json=body).status_code == 404
    # stockage non ply (indexé) : jamais une destination
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login("admin"), json={"storage_id": str(ids["nas"])})
    assert r.status_code == 422 and "playout" in r.json()["detail"][0]["msg"]


# --- Stockages ply : ni indexés ni surveillés ----------------------------------------------------------

def test_ply_storage_api_rules(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["PLY"]))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "read_only"          # doit être en écriture
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["ply"], read_only=False,
                                                   watch_enabled=True))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "watch_enabled"
    r = client.post("/storages", headers=h, json=smb(folders["nas"], name="Air", tags=["ply"], read_only=False,
                                                   scan_interval_minutes=60))
    assert r.status_code == 201 and r.json()["playout"] is True and r.json()["scan_interval_minutes"] == 0
    air = r.json()["id"]
    assert client.post(f"/storages/{air}/scan", headers=h).status_code == 409
    assert client.patch(f"/storages/{air}", headers=h, json={"watch_enabled": True}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"read_only": True}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"scan_interval_minutes": 30}).status_code == 422
    assert client.patch(f"/storages/{air}", headers=h, json={"tags": ["bad tag!"]}).status_code == 422


def test_tagging_existing_storage_ply_stops_watch_and_pending_work(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        nas = s.get(Storage, ids["nas"])
        nas.watch_enabled, nas.scan_interval_minutes = True, 60
        s.add(StorageScan(storage_id=nas.id, status="pending", trigger="watch"))
        s.add(StoragePendingFile(storage_id=nas.id, path="a.mxf", size=1, mtime=1.0, observed_at=datetime.now(timezone.utc)))
        s.commit()
    r = client.patch(f"/storages/{ids['nas']}", headers=login("admin"), json={"tags": ["ply"]})
    assert r.status_code == 200, r.text
    assert r.json()["playout"] and not r.json()["watch_enabled"] and r.json()["scan_interval_minutes"] == 0
    with Session() as s:
        assert s.scalar(select(StorageScan.status).where(StorageScan.storage_id == ids["nas"])) == "cancelled"
        assert s.scalar(select(StoragePendingFile)) is None


def test_ingest_storage_cannot_become_ply_and_ply_is_not_an_ingest_target(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        s.add(IngestSource(name="Plateau", protocol="srt", folder_id=folders["nas"], storage_id=ids["nas"], listen_port=9000,
                           config={}, max_duration_seconds=3600))
        s.commit()
    r = client.patch(f"/storages/{ids['nas']}", headers=login("admin"), json={"tags": ["ply"]})
    assert r.status_code == 409
    from mam.api.ingest_routes import _target_storage
    from fastapi import HTTPException
    with Session() as s, pytest.raises(HTTPException) as e:
        _target_storage(s, ids["ply"], None)
    assert e.value.status_code == 422 and "playout" in str(e.value.detail)


def test_scanner_never_indexes_ply_storage(scan_env):
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("deja-diffuse.mxf")
    with Session() as s:
        st = s.get(Storage, sid)
        st.tags, st.watch_enabled, st.scan_interval_minutes = ["ply"], True, 1   # même mal configuré en base
        s.add(StoragePendingFile(storage_id=sid, path="deja-diffuse.mxf", size=4, mtime=1.0,
                                 observed_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        s.commit()
    assert sc.schedule_due() == 0                                               # planificateur : aucun scan
    assert sc.confirm_pending() == 0                                            # revérification : rien d'indexé
    out = scan()                                                                # scan forcé : annulé
    assert out.status == "cancelled" and "playout" in out.error
    with Session() as s:
        assert s.scalar(select(Asset).where(Asset.storage_id == sid)) is None
    assert queue.r.llen("mam:q:index") == 0


# --- « Terminé » seulement si le fichier est à destination ; envois dans la page Jobs --------------------

def test_done_only_after_file_verified_at_destination(env, monkeypatch):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "storage_subdir": "tt"})
    sender(Session, queue, root).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done" and "tt/JT 13h - ouverture.mxf" in j.detail and "vérifié" in j.detail
    assert ply_file(root, ids, "tt/JT 13h - ouverture.mxf").stat().st_size == len(ORIGINAL)
    # renommage « réussi » mais fichier absent à destination (partage incohérent) : jamais « terminé »
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": "b.mxf"})
    monkeypatch.setattr("mam.send.os.replace", lambda src, dst: os.remove(src))
    s = sender(Session, queue, root)
    for _ in range(3):
        s.run_once()
        skip_wait(Session)
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "absent de la destination" in j.error and not ply_file(root, ids, "b.mxf").exists()


def test_sends_listed_for_jobs_page_with_rights(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login_op()
    ok = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "ok.mxf"}).json()
    ko = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "ko.mxf"}).json()
    sender(Session, queue, root).run_once()                                     # premier : terminé
    sender(Session, queue, root, tools=FakeTools(gamut=0.3)).run_once()         # second : non conforme
    out = client.get("/sends", headers=h).json()
    assert out["total"] == 2 and out["counts"] == {"pending": 0, "processing": 0, "done": 1, "failed": 1}
    assert [x["id"] for x in out["items"]] == [ko["id"], ok["id"]]               # échecs d'abord
    first = out["items"][0]
    assert first["asset_title"] == "JT 13h — ouverture" and first["qc"]["conform"] is False and first["can_retry"]
    assert client.get("/sends", headers=h, params={"status": "done"}).json()["total"] == 1
    assert client.get("/sends", headers=login("autre")).json()["total"] == 0     # média non lisible : invisible
    assert client.get("/sends", headers=login("admin")).json()["total"] == 2


# --- « Envoyer quand même (format pivot) » ----------------------------------------------------------------

def _pivot(Session, asset_id, data_key="derivatives/jt/pivot.mxf", uses_original=False, size=None):
    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    with Session() as s:
        s.add(Derivative(asset_id=asset_id, kind=DerivativeKind.PIVOT, format="mxf", profile="mxf_xdcam_hd422",
                         status=DerivativeStatus.READY, storage_key=data_key, uses_original=uses_original,
                         size_bytes=size if size is not None else len(b"PIVOT-MXF" * 100), attempts=1))
        s.commit()


def _failed_pad(client, Session, queue, root, ids, login_op, filename="a.mxf"):
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "filename": filename})
    sender(Session, queue, root, tools=FakeTools(gamut=0.3)).run_once()          # non conforme : échec
    return r.json()["id"]


def test_force_pivot_produces_pivot_when_missing_then_delivers(env):
    """Sans pivot déjà généré, « Envoyer quand même » ne bloque pas : la nouvelle tâche produit le format pivot des
    Paramètres dans le dossier temporaire du stockage, puis le livre ; l'envoi en échec est conservé."""
    client, Session, queue, folders, login, login_op, root, ids = env
    sid = _failed_pad(client, Session, queue, root, ids, login_op)
    h = login_op()
    failed = next(x for x in client.get("/sends", headers=h).json()["items"] if x["id"] == sid)
    assert failed["can_retry"] and failed["can_force_pivot"] and "produit pendant l'envoi" in failed["force_pivot_info"]
    r = client.post(f"/sends/{sid}/force-pivot", headers=h, json={})
    assert r.status_code == 201, r.text
    forced = r.json()
    assert forced["id"] != sid and forced["kind"] == "pivot" and forced["forced_from"] == sid and forced["filename"] == "a.mxf"
    tools = FakeTools()
    sender(Session, queue, root, tools=tools).run_once()
    j = job(Session, forced["id"])
    assert j.status == "done" and j.mode == "pivot" and "format pivot livré" in j.detail and "vérifié" in j.detail, j.error
    assert tools.calls == ["pivot"]                                              # production du pivot, aucun contrôle PAD
    assert ply_file(root, ids, "a.mxf").read_bytes() == b"PIVOT-PRODUIT" and leftovers(root, ids) == []
    assert job(Session, sid).status == "failed"                                  # l'envoi en échec est conservé
    listed = {x["id"]: x for x in client.get("/sends", headers=h).json()["items"]}
    assert listed[forced["id"]]["kind"] == "pivot" and listed[forced["id"]]["status"] == "done"


def test_force_pivot_copies_ready_pivot_without_transcoding(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    _pivot(Session, ids["asset"])
    sid = _failed_pad(client, Session, queue, root, ids, login_op, filename="r.mxf")
    failed = next(x for x in client.get("/sends", headers=login_op()).json()["items"] if x["id"] == sid)
    assert "déjà produit" in failed["force_pivot_info"]
    forced = client.post(f"/sends/{sid}/force-pivot", headers=login_op(), json={}).json()
    tools = FakeTools()
    store = Store({"originals/jt": ORIGINAL, "derivatives/jt/pivot.mxf": b"PIVOT-MXF" * 100})
    sender(Session, queue, root, store=store, tools=tools).run_once()
    assert job(Session, forced["id"]).status == "done" and tools.calls == []        # simple copie
    assert ply_file(root, ids, "r.mxf").read_bytes() == b"PIVOT-MXF" * 100


def test_force_pivot_failure_visible(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    sid = _failed_pad(client, Session, queue, root, ids, login_op, filename="e.mxf")
    forced = client.post(f"/sends/{sid}/force-pivot", headers=login_op(), json={}).json()
    sender(Session, queue, root, tools=FakeTools(fail={"transcode": "ffmpeg : Invalid data found"})).run_once()
    j = job(Session, forced["id"])
    assert j.status == "failed" and "production du format pivot impossible" in j.error and not ply_file(root, ids, "e.mxf").exists()
    listed = {x["id"]: x for x in client.get("/sends", headers=login_op()).json()["items"]}
    assert listed[forced["id"]]["can_retry"] and not listed[forced["id"]]["can_force_pivot"]   # relançable, pas re-forçable


def test_force_pivot_and_retry_stay_distinct(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    _pivot(Session, ids["asset"])
    sid = _failed_pad(client, Session, queue, root, ids, login_op)
    h = login_op()
    assert client.post(f"/sends/{sid}/force-pivot", headers=h, json={}).status_code == 201
    r = client.post(f"/sends/{sid}/force-pivot", headers=h, json={})              # même cible déjà active : refus
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate"
    # « Relancer » reste la livraison PAD normale de l'envoi en échec (même identifiant, type pad)
    with Session() as s:
        s.query(SendJob).filter(SendJob.kind == "pivot").delete()
        s.commit()
    r = client.post(f"/sends/{sid}/retry", headers=h, json={})
    assert r.status_code == 202 and r.json()["id"] == sid and r.json()["kind"] == "pad"


def test_force_pivot_rules(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    _pivot(Session, ids["asset"], uses_original=True, size=len(ORIGINAL))       # pivot = original conforme
    sid = _failed_pad(client, Session, queue, root, ids, login_op, filename="x.mxf")
    ply_file(root, ids, "x.mxf").write_bytes(b"existant")
    r = client.post(f"/sends/{sid}/force-pivot", headers=login_op(), json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "exists" and r.json()["detail"]["suggestion"] == "x (2).mxf"
    assert client.post(f"/sends/{sid}/force-pivot", headers=login("lecteur"), json={}).status_code == 403
    r = client.post(f"/sends/{sid}/force-pivot", headers=login_op(), json={"filename": "x (2).mxf"})
    assert r.status_code == 201
    sender(Session, queue, root).run_once()
    assert ply_file(root, ids, "x (2).mxf").read_bytes() == ORIGINAL and ply_file(root, ids, "x.mxf").read_bytes() == b"existant"
    # un envoi « pivot » ne se force pas lui-même
    assert client.post(f"/sends/{r.json()['id']}/force-pivot", headers=login_op(), json={}).status_code == 409


# --- Rapport de conformité téléchargeable ------------------------------------------------------------

def test_conformity_report_download_with_rights(env):
    import json as _json
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login_op()
    ok = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "storage_subdir": "Antenne",
                                                                      "filename": "jt.mxf"}).json()
    sender(Session, queue, root).run_once()
    assert job(Session, ok["id"]).status == "done"
    r = client.get(f"/sends/{ok['id']}/report", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "attachment" in r.headers["content-disposition"] and "rapport-conformite-jt.txt" in r.headers["content-disposition"]
    text = r.text
    assert "Résultat : CONFORME" in text and "Playout A › Antenne/jt.mxf" in text and "[OK] AMWA AS-10" in text
    assert "Non vérifié automatiquement" in text and "Terminé" in text
    data = _json.loads(client.get(f"/sends/{ok['id']}/report", headers=h, params={"format": "json"}).text)
    assert data["conform"] is True and data["path"] == "Antenne/jt.mxf" and data["checks"]
    assert client.get(f"/sends/{ok['id']}/report", headers=login("autre")).status_code == 404       # média non lisible
    assert client.get(f"/sends/{ok['id']}/report", headers=h, params={"format": "pdf"}).status_code == 422
    pending = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "b.mxf"}).json()
    assert client.get(f"/sends/{pending['id']}/report", headers=h).status_code == 404               # pas encore de rapport


# --- « Supprimer l'envoi » (page Jobs, clic droit) -------------------------------------------------------

def test_delete_send_rights_states_and_file_kept(env):
    """Mêmes droits que « Supprimer le job » ; le fichier livré reste sur le playout ; en cours : refusé ; audité."""
    from mam.models import AuditEvent
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login_op()
    done = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "ok.mxf"}).json()
    sender(Session, queue, root).run_once()
    assert job(Session, done["id"]).status == "done" and ply_file(root, ids, "ok.mxf").exists()
    # opérateur : lecture seule sur le dossier du média → ni bouton ni suppression
    listed = client.get("/sends", headers=h).json()["items"]
    assert [x["can_delete"] for x in listed] == [False]
    assert client.delete(f"/sends/{done['id']}", headers=h).status_code == 403
    assert client.delete(f"/sends/{done['id']}", headers=login("autre")).status_code == 404   # média non lisible
    # administrateur : supprimé de la liste et de la fiche, fichier livré conservé, trace dans l'audit
    assert client.get("/sends", headers=login("admin")).json()["items"][0]["can_delete"] is True
    assert client.delete(f"/sends/{done['id']}", headers=login("admin")).status_code == 204
    assert client.get("/sends", headers=login("admin")).json()["total"] == 0
    assert client.get(f"/assets/{ids['asset']}/sends", headers=login("admin")).json() == []
    assert ply_file(root, ids, "ok.mxf").exists()
    with Session() as s:
        ev = s.scalars(select(AuditEvent).where(AuditEvent.action == "send_deleted")).all()
        assert len(ev) == 1 and ev[0].details["previous_status"] == "done" and ev[0].details["send_filename"] == "ok.mxf"
    assert client.delete(f"/sends/{done['id']}", headers=login("admin")).status_code == 404   # déjà supprimé


def test_delete_send_processing_refused_pending_cancelled(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    admin = login("admin")
    running = client.post(f"/assets/{ids['asset']}/sends", headers=admin, json={"storage_id": str(ids["ply"]), "filename": "run.mxf"}).json()
    with Session() as s:
        s.get(SendJob, uuid.UUID(running["id"])).status = "processing"
        s.commit()
    assert client.get("/sends", headers=admin).json()["items"][0]["can_delete"] is False
    r = client.delete(f"/sends/{running['id']}", headers=admin)
    assert r.status_code == 409 and "en cours" in r.json()["detail"]
    assert job(Session, running["id"]) is not None
    with Session() as s:                              # fin de l'envoi (échec), puis un nouvel envoi en attente
        s.get(SendJob, uuid.UUID(running["id"])).status = "failed"
        s.commit()
    waiting = client.post(f"/assets/{ids['asset']}/sends", headers=admin, json={"storage_id": str(ids["ply"]), "filename": "wait.mxf"}).json()
    assert client.delete(f"/sends/{waiting['id']}", headers=admin).status_code == 204
    sender(Session, queue, root).run_once()           # annulé : rien ne démarre, rien n'est écrit
    assert job(Session, waiting["id"]) is None and not ply_file(root, ids, "wait.mxf").exists()
    assert client.delete(f"/sends/{running['id']}", headers=admin).status_code == 204   # échec : supprimable


def test_stopping_service_hands_its_sends_over(env, monkeypatch):
    from mam import send
    client, Session, queue, folders, login, login_op, root, ids = env
    sid = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])}).json()["id"]
    monkeypatch.setattr(send, "_ACTIVE", {uuid.UUID(sid)})
    assert send.hand_over(Session) == 0                                          # déjà rendu ou terminé : inchangé
    with Session() as s:
        s.get(SendJob, uuid.UUID(sid)).status = "processing"
        s.commit()
    assert send.hand_over(Session) == 1
    monkeypatch.setattr(send, "_ACTIVE", set())
    sender(Session, queue, root).run_once()
    assert job(Session, sid).status == "done" and not send._ACTIVE


def test_active_jobs_counts_only_what_needs_attention_and_is_readable(env):
    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        asset = s.get(Asset, ids["asset"])
        hidden = Asset(title="x", filename="x.mp4", mime_type="video/mp4", size_bytes=1, storage_key="o/x", folder_id=None)
        s.add(hidden)
        s.flush()
        for a in (asset, hidden):
            s.query(Derivative).filter_by(asset_id=a.id).delete()
            for kind, state in ((DerivativeKind.PROXY, DerivativeStatus.FAILED), (DerivativeKind.THUMBNAIL, DerivativeStatus.READY)):
                s.add(Derivative(asset_id=a.id, kind=kind, status=state, format="x", storage_key=f"d/{a.id}/{kind.value}"))
        s.commit()
    assert client.get("/jobs/active", headers=login("admin")).json() == {"failed": 2, "processing": 0, "pending": 0,
                                                                          "workflows": {"failed": 0, "processing": 0, "pending": 0}}
    out = client.get("/jobs/active", headers=login_op()).json()
    out.pop("workflows", None)
    assert out == {"failed": 1, "processing": 0, "pending": 0}
    assert client.get("/jobs/active").status_code == 401


def _produced(Session, ids, kind, **kw):
    with Session() as s:
        j = SendJob(asset_id=ids["asset"], storage_id=ids["ply"], filename=kw.pop("filename", "livre.mxf"), status="pending", kind=kind,
                    source_file={"key": "workflow/r/f.mp4", "size": 7, "name": "f.mp4", "ext": "mp4", "duration": 60.0, "label": "Incrustation"}, **kw)
        s.add(j)
        s.commit()
        return str(j.id)


def test_file_produced_by_a_workflow_is_sent_instead_of_the_original(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    store = Store({"originals/jt": ORIGINAL, "workflow/r/f.mp4": b"INCRUST"})
    plain = _produced(Session, ids, "pivot", filename="livre.mp4")                # sans PAD : tel quel, même avec un format pivot réglé
    sender(Session, queue, root, store=store).run_once()
    j = job(Session, plain)
    assert j.status == "done" and "fichier du workflow livré" in j.detail and ply_file(root, ids, "livre.mp4").read_bytes() == b"INCRUST"
    pad_id = _produced(Session, ids, "pad")
    sender(Session, queue, root, store=store).run_once()                          # avec PAD : ce fichier est contrôlé puis livré
    assert job(Session, pad_id).status == "done" and ply_file(root, ids, "livre.mxf").read_bytes() == b"INCRUST"


def test_produced_file_already_purged_fails_clearly_and_is_kept_while_sending(env):
    from mam.storage_refs import still_used
    client, Session, queue, folders, login, login_op, root, ids = env
    sid = _produced(Session, ids, "pad")
    with Session() as s:
        assert still_used(s, ["workflow/r/f.mp4", "workflow/r/autre.mp4"]) == {"workflow/r/f.mp4"}
    sender(Session, queue, root).run_once()
    assert job(Session, sid).status == "failed" and "relancez le workflow" in job(Session, sid).error
    assert not ply_file(root, ids, "livre.mxf").exists()                          # jamais l'original à la place
    with Session() as s:
        assert still_used(s, ["workflow/r/f.mp4"]) == set()
