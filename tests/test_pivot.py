"""Format pivot : profils (commande FFmpeg, cadence, estimation, détection « déjà au format »), paramètres
(administrateurs, audit), génération automatique ou à la demande, garde-fou disque, réutilisation de
l'original, changement de format, téléchargement ; puis un vrai transcodage MXF XDCAM HD422."""
import logging
import shutil
import subprocess
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.auth import hash_password
from mam.db import Base
from mam.models import AppSetting, Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, User
from mam.permissions import create_folder
from mam.pivot import DEFAULT_PROFILE, PROFILES, get_pivot_settings, request_pivot
from mam.queue import TaskQueue
from mam.transcoder.ffmpeg import Profile
from mam.transcoder.worker import Transcoder

PASSWORD = "mot de passe solide"
GB = 1024 ** 3
# Fichier réellement au format MXF OP1a XDCAM HD422 (valeurs relevées par ffprobe sur une sortie du profil).
XDCAM_PROBE = {"format": {"format_name": "mxf", "duration": "60.0", "tags": {"operational_pattern_ul": "060e2b34.04010101.0d010201.01010900"}},
               "streams": [{"codec_type": "video", "codec_name": "mpeg2video", "profile": "4:2:2", "pix_fmt": "yuv422p",
                            "width": 1920, "height": 1080, "r_frame_rate": "25/1", "field_order": "progressive", "bit_rate": "50000000"},
                           {"codec_type": "audio", "codec_name": "pcm_s24le", "sample_rate": "48000", "channels": 2}]}


# --- Profils ---------------------------------------------------------------------------------------

def test_default_is_mxf_xdcam():
    p = PROFILES[DEFAULT_PROFILE]
    assert p.container == "mxf" and p.extension == "mxf" and p.mime == "application/mxf"


@pytest.mark.parametrize("pid", list(PROFILES))
def test_args_fit_launcher_and_are_fixed(pid):
    args = PROFILES[pid].args("/work/j/source", "/work/j/pivot.x", "30/1", 2, 10 * GB)
    assert len(args) <= 64 - 8                     # limite du lanceur (64), préfixe compris
    assert args[:2] == ["-i", "/work/j/source"] and args[-1] == "/work/j/pivot.x"
    assert "fps=25" in args[args.index("-vf") + 1]  # 30 i/s : pas une cadence de diffusion → 25
    assert args[args.index("-c:a") + 1] == "pcm_s24le" and args[args.index("-ar") + 1] == "48000"
    assert "1920:1080" in args[args.index("-vf") + 1]


def test_broadcast_rates_kept():
    p = PROFILES[DEFAULT_PROFILE]
    vf = lambda rate: p.args("s", "d", rate, 1, GB)[p.args("s", "d", rate, 1, GB).index("-vf") + 1]  # noqa: E731
    assert vf("50/1").endswith("fps=50") and vf("30000/1001").endswith("fps=30000/1001") and vf(None).endswith("fps=25")


def test_estimate_and_signature():
    p = PROFILES[DEFAULT_PROFILE]
    assert 360e6 < p.estimate_bytes(60) < 420e6                     # ~375 Mo par minute
    xdcam = XDCAM_PROBE
    assert p.matches(xdcam)
    assert not p.matches({**xdcam, "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}})
    assert not p.matches({**xdcam, "streams": [{**xdcam["streams"][0], "width": 1280, "height": 720}]})
    assert not PROFILES["mov_prores_422"].matches(xdcam)


# --- Transcoder --------------------------------------------------------------------------------------

class Store:
    def __init__(self, source=b"src"):
        self.source, self.objects, self.deleted = source, {}, []

    def download(self, key, f):
        f.write(self.source)

    def put(self, key, f, ct):
        self.objects[key] = (f.read(), ct)

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    return Session, TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)


def asset(Session, kind="video", duration=60.0, size=100):
    aid = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=aid, title="t", filename="plateau.mp4", mime_type="video/mp4", size_bytes=size,
                    storage_key=f"originals/{aid}", duration_seconds=duration, status=AssetStatus.INDEXED,
                    media_metadata={"detected_kind": kind}))
        s.commit()
    return aid


def set_pivot(Session, profile, auto=True):
    with Session() as s:
        s.merge(AppSetting(key="pivot", value={"profile": profile, "auto": auto}))
        s.commit()


def probe_mp4(path, timeout):
    return {"format": {"format_name": "mov,mp4"}, "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                                                              "width": 1280, "height": 720, "r_frame_rate": "50/1"}]}


def transcoder(env, store, calls, probe=probe_mp4, free=1000 * GB):
    Session, queue = env

    def ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None):
        calls.append((args, timeout))
        if on_progress:
            on_progress(0.5)
        with open(args[-1], "wb") as f:
            f.write(b"MXF" * 100)
    return Transcoder(Session, store, queue, Profile(threads=1), timeout=5, ffmpeg=ffmpeg, probe=probe,
                      long_timeout=3600, pivot_max_bytes=20 * GB, pivot_min_free_bytes=5 * GB, free_bytes=lambda p: free)


def pivot(Session, aid):
    with Session() as s:
        return s.scalar(select(Derivative).where(Derivative.asset_id == aid, Derivative.kind == DerivativeKind.PIVOT))


def test_pivot_generated_in_default_format(env):
    Session, _ = env
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi
    aid, store, calls = asset(Session), Store(), []
    transcoder(env, store, calls).process(str(aid), DerivativeKind.PIVOT)
    d = pivot(Session, aid)
    assert d.status is DerivativeStatus.READY and d.profile == DEFAULT_PROFILE and d.format == "mxf" and not d.uses_original
    assert store.objects[f"derivatives/{aid}/pivot.mxf"][1] == "application/mxf"
    args, timeout = calls[0]
    assert timeout == 3600 and "fps=50" in args[args.index("-vf") + 1] and args[args.index("-c:v") + 1] == "mpeg2video"


def test_source_already_in_pivot_format_reuses_original(env):
    Session, _ = env
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi
    aid, store, calls = asset(Session), Store(), []
    transcoder(env, store, calls, probe=lambda p, t: XDCAM_PROBE).process(str(aid), DerivativeKind.PIVOT)
    d = pivot(Session, aid)
    assert d.status is DerivativeStatus.READY and d.uses_original and calls == [] and store.objects == {}


def test_disk_guard_refuses_before_transcoding(env):
    Session, _ = env
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi
    aid, store, calls = asset(Session, duration=3600), Store(), []            # 1 h ≈ 22 Go en XDCAM
    transcoder(env, store, calls, free=10 * GB).process(str(aid), DerivativeKind.PIVOT)
    d = pivot(Session, aid)
    assert d.status is DerivativeStatus.FAILED and "espace disque insuffisant" in d.error and calls == []


def test_profile_change_replaces_old_file(env):
    Session, _ = env
    aid, store, calls = asset(Session), Store(), []
    set_pivot(Session, "mov_prores_422")
    t = transcoder(env, store, calls)
    t.process(str(aid), DerivativeKind.PIVOT)
    assert f"derivatives/{aid}/pivot.mov" in store.objects and pivot(Session, aid).profile == "mov_prores_422"
    set_pivot(Session, DEFAULT_PROFILE)
    t.process(str(aid), DerivativeKind.PIVOT)
    assert set(store.objects) == {f"derivatives/{aid}/pivot.mxf"} and store.deleted == [f"derivatives/{aid}/pivot.mov"]
    with Session() as s:
        assert s.query(Derivative).filter_by(kind=DerivativeKind.PIVOT).count() == 1    # pas de doublon


def test_no_pivot_when_disabled_or_not_video(env):
    Session, _ = env
    store, calls = Store(), []
    set_pivot(Session, "none")
    aid = asset(Session)
    transcoder(env, store, calls).process(str(aid), DerivativeKind.PIVOT)
    assert pivot(Session, aid) is None
    set_pivot(Session, DEFAULT_PROFILE)
    img = asset(Session, kind="image")
    transcoder(env, store, calls).process(str(img), DerivativeKind.PIVOT)
    assert pivot(Session, img) is None and calls == []


def test_indexer_requests_pivot_only_when_automatic(env):
    from mam.indexer.worker import Indexer
    Session, queue = env
    idx = Indexer(Session, Store(), queue)
    z = asset(Session)
    idx._enqueue_derivatives(str(z), "video")
    assert pivot(Session, z) is None                                                # par défaut : aucun format pivot
    set_pivot(Session, DEFAULT_PROFILE)
    a = asset(Session)
    idx._enqueue_derivatives(str(a), "video")
    assert pivot(Session, a).status is DerivativeStatus.PENDING                     # rattrapable depuis PostgreSQL
    assert any('"pivot"' in x for x in queue.r.lrange("mam:q:derive", 0, -1))
    set_pivot(Session, DEFAULT_PROFILE, auto=False)
    b = asset(Session)
    idx._enqueue_derivatives(str(b), "video")
    assert pivot(Session, b) is None
    set_pivot(Session, DEFAULT_PROFILE)
    c = asset(Session, kind="image")
    idx._enqueue_derivatives(str(c), "image")
    assert pivot(Session, c) is None


def test_request_pivot_not_while_processing(env):
    Session, queue = env
    a = asset(Session)
    prof = PROFILES[DEFAULT_PROFILE]
    with Session() as s:
        assert request_pivot(s, queue, a, prof) is True
        d = pivot(Session, a)
        s.get(Derivative, d.id).status = DerivativeStatus.PROCESSING
        s.commit()
        assert request_pivot(s, queue, a, prof) is False


def test_settings_default(env):
    Session, _ = env
    with Session() as s:
        assert get_pivot_settings(s) == {"profile": "none", "auto": True}        # par défaut : aucun format pivot
        s.add(AppSetting(key="pivot", value={"profile": "inconnu", "auto": False}))
        s.commit()
        assert get_pivot_settings(s) == {"profile": "none", "auto": False}       # valeur invalide ignorée


# --- API ---------------------------------------------------------------------------------------------

@pytest.fixture
def api(ctx):
    client, storage, Session, queue = ctx
    with Session() as s:
        users = {}
        for n, admin in (("admin", True), ("editeur", False), ("lecteur", False)):
            users[n] = User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_admin=admin)
            s.add(users[n])
        s.flush()
        f = create_folder(s, "Vidéos", None)
        s.add_all([FolderGrant(folder_id=f.id, user_id=users["editeur"].id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=f.id, user_id=users["lecteur"].id, role=FolderRole.READER)])
        s.commit()
        fid = f.id

    def login(n):
        r = client.post("/auth/login", json={"email": f"{n}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    def video(kind="video"):
        aid = uuid.uuid4()
        with Session() as s:
            s.add(Asset(id=aid, title="v", filename="plateau.mp4", mime_type="video/mp4", size_bytes=3,
                        storage_key=f"originals/{aid}", folder_id=fid, status=AssetStatus.INDEXED,
                        media_metadata={"detected_kind": kind}))
            s.commit()
        storage.objects[f"originals/{aid}"] = (b"ORI", "video/mp4")
        return aid
    return client, Session, queue, storage, login, video


def test_settings_api_rights_validation_audit(api, caplog):
    client, _, _, _, login, _ = api
    r = client.get("/settings/pivot", headers=login("lecteur")).json()
    assert r["profile"] == "none" and r["default_profile"] == "none" and r["auto"] is True
    assert {p["id"] for p in r["profiles"]} == set(PROFILES)
    assert next(p for p in r["profiles"] if p["id"] == "mxf_xdcam_hd422")["mb_per_minute"] in range(370, 400)
    assert client.put("/settings/pivot", headers=login("editeur"), json={"profile": "none"}).status_code == 403
    assert client.put("/settings/pivot", json={"profile": "none"}).status_code == 401
    r = client.put("/settings/pivot", headers=login("admin"), json={"profile": "h264"})
    assert r.status_code == 422 and "profile" in r.json()["detail"][0]["loc"]
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = client.put("/settings/pivot", headers=login("admin"), json={"profile": "mov_prores_422", "auto": False})
    assert r.status_code == 200 and (r.json()["profile"], r.json()["auto"]) == ("mov_prores_422", False)
    audit = [x for x in caplog.records if getattr(x, "action", None) == "settings_updated"]
    assert audit and audit[0].after == {"profile": "mov_prores_422", "auto": False}
    ha = login("admin")
    token = client.post("/tokens", headers=ha, json={"name": "t", "scopes": ["read", "edit"], "expires_in_days": 1}).json()["token"]
    assert client.put("/settings/pivot", headers={"Authorization": f"Bearer {token}"}, json={"profile": "none"}).status_code == 403


def test_request_pivot_api(api):
    client, Session, queue, _, login, video = api
    aid = video()
    assert client.post(f"/assets/{aid}/pivot", headers=login("editeur")).status_code == 409   # aucun format pivot par défaut
    set_pivot(Session, DEFAULT_PROFILE)
    assert client.post(f"/assets/{aid}/pivot", headers=login("lecteur")).status_code == 403
    r = client.post(f"/assets/{aid}/pivot", headers=login("editeur"))
    assert r.status_code == 202 and r.json()["profile"] == "mxf_xdcam_hd422"
    with Session() as s:
        d = s.scalar(select(Derivative).where(Derivative.asset_id == aid))
        d.status = DerivativeStatus.PROCESSING
        s.commit()
    assert client.post(f"/assets/{aid}/pivot", headers=login("editeur")).status_code == 409   # déjà en cours
    assert client.post(f"/assets/{video('image')}/pivot", headers=login("editeur")).status_code == 409
    client.put("/settings/pivot", headers=login("admin"), json={"profile": "none"})
    r = client.post(f"/assets/{video()}/pivot", headers=login("editeur"))
    assert r.status_code == 409 and "aucun format pivot" in r.json()["detail"]


def test_pivot_download_and_delete(api):
    client, Session, _, storage, login, video = api
    a, b = video(), video()
    with Session() as s:
        s.add(Derivative(asset_id=a, kind=DerivativeKind.PIVOT, status=DerivativeStatus.READY, format="mxf",
                         profile="mxf_xdcam_hd422", storage_key=f"derivatives/{a}/pivot.mxf"))
        s.add(Derivative(asset_id=b, kind=DerivativeKind.PIVOT, status=DerivativeStatus.READY, format="mxf",
                         profile="mxf_xdcam_hd422", uses_original=True, storage_key=f"derivatives/{b}/pivot.mxf"))
        s.commit()
    storage.objects[f"derivatives/{a}/pivot.mxf"] = (b"PIVOT", "application/mxf")
    hl = login("lecteur")
    tok = client.post("/auth/media-token", headers=hl).json()["token"]
    r = client.get(f"/assets/{a}/pivot", params={"access": tok})
    assert r.status_code == 200 and r.content == b"PIVOT" and "plateau_pivot.mxf" in r.headers["content-disposition"]
    r = client.get(f"/assets/{b}/pivot", params={"access": tok})
    assert r.content == b"ORI"                                                       # l'original sert de pivot
    detail = client.get(f"/assets/{b}", headers=hl).json()["derivatives"][0]
    assert detail["uses_original"] is True and detail["profile"] == "mxf_xdcam_hd422"


# --- Vrai transcodage ---------------------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")
def test_real_xdcam_pivot(env, tmp_path):
    from mam.indexer.probe import run_ffprobe
    from mam.transcoder.ffmpeg import run_ffmpeg
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=duration=2:sample_rate=44100", "-shortest", "-pix_fmt", "yuv420p", str(src)],
                   check=True, timeout=60)
    Session, queue = env
    set_pivot(Session, DEFAULT_PROFILE)                   # aucun format pivot par défaut : MXF choisi
    aid = asset(Session, duration=2.0)
    store = Store(src.read_bytes())
    seen = []
    t = Transcoder(Session, store, queue, Profile(threads=2), timeout=60, probe=run_ffprobe,
                   ffmpeg=lambda a, tmo, on_progress=None, duration=None, idle_timeout=None: (seen.append(1), run_ffmpeg(a, tmo, on_progress, duration, idle_timeout))[1],
                   long_timeout=120, pivot_max_bytes=GB, pivot_min_free_bytes=0, free_bytes=lambda p: 1000 * GB)
    t.process(str(aid), DerivativeKind.PIVOT)
    d = pivot(Session, aid)
    assert d.status is DerivativeStatus.READY, d.error
    out = tmp_path / "pivot.mxf"
    out.write_bytes(store.objects[f"derivatives/{aid}/pivot.mxf"][0])
    info = run_ffprobe(str(out), 30)
    v = next(x for x in info["streams"] if x["codec_type"] == "video")
    a = next(x for x in info["streams"] if x["codec_type"] == "audio")
    assert "mxf" in info["format"]["format_name"] and (v["codec_name"], v["pix_fmt"], v["width"], v["height"]) == ("mpeg2video", "yuv422p", 1920, 1080)
    assert v["r_frame_rate"] == "25/1" and (a["codec_name"], a["sample_rate"]) == ("pcm_s24le", "48000")
    assert PROFILES[DEFAULT_PROFILE].matches(info)                                   # un pivot est reconnu comme tel
