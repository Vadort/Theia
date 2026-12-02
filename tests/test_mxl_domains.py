"""MXL (bêta) : domaines sous la racine, validation, domaine actif demandé puis appliqué par le service d'ingest,
retour arrière, états d'erreur (domaine supprimé, racine supprimée sur l'hôte), droits et journalisation."""
import json
import os
import uuid

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.config import get_settings
from mam.ingest import mxl
from mam.ingest.recorder import Recorder
from mam.models import AuditEvent, User

PW = "mot de passe administrateur 1"


def make_flow(domain, label="Caméra", kind="video", fid=None):
    fid = fid or str(uuid.uuid4())
    d = os.path.join(domain, f"{fid}.mxl-flow")
    os.makedirs(d)
    fmt = {"video": {"format": "urn:x-nmos:format:video", "media_type": "video/v210", "frame_width": 1920,
                     "frame_height": 1080, "grain_rate": {"numerator": 25, "denominator": 1}},
           "audio": {"format": "urn:x-nmos:format:audio", "media_type": "audio/float32", "channel_count": 2,
                     "sample_rate": {"numerator": 48000}}}[kind]
    with open(os.path.join(d, "flow_def.json"), "w") as f:
        json.dump({"id": fid, "label": label, **fmt}, f)
    open(os.path.join(d, "data"), "w").close()
    return fid


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "mxl"
    (r / "domain_1").mkdir(parents=True)
    (r / "domain_2").mkdir()
    (r / "domain_1" / "domain_def.json").write_text(json.dumps({"id": "d1", "label": "Régie 1", "description": "plateau"}))
    make_flow(str(r / "domain_1"), "Cam 1")
    make_flow(str(r / "domain_2"), "Cam 2")
    make_flow(str(r / "domain_2"), "Son 2", kind="audio")
    (r / "vide").mkdir()                               # ni flux ni domain_def.json : pas un domaine
    monkeypatch.setenv("MXL_DOMAINS", str(r))
    mxl.ACTIVE[:] = []
    yield r
    mxl.ACTIVE[:] = []


@pytest.fixture
def admin(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(PW), is_admin=True, is_active=True))
        s.add(User(username="lecteur", password_hash=hash_password(PW), is_active=True))
        s.commit()
    tok = client.post("/auth/login", json={"username": "admin", "password": PW}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def recorder(ctx):
    _, storage, Session, queue = ctx
    return Recorder(Session, storage, queue, get_settings(), free_bytes=lambda: 10 ** 12, require_mount=False)


# --- Domaines ------------------------------------------------------------------------------------------------------

def test_list_domains_and_definitions(root):
    doms = {d["domain"]: d for d in mxl.list_domains()}
    assert set(doms) == {"domain_1", "domain_2"}                      # racine vide et « vide » ignorées
    assert doms["domain_1"]["label"] == "Régie 1" and doms["domain_1"]["id"] == "d1" and doms["domain_1"]["has_definition"]
    assert doms["domain_2"]["label"] == "domain_2" and doms["domain_2"]["flows"] == 2 and doms["domain_2"]["active_flows"] == 0
    make_flow(str(root), "Direct")                                    # la racine contient des flux : c'est un domaine
    assert "" in {d["domain"] for d in mxl.list_domains()}


@pytest.mark.parametrize("bad,why", [("../etc", "1 ou 2 niveaux"), ("a/b/c", "1 ou 2 niveaux"), ("é", "1 ou 2 niveaux"),
                                     ("absent", "introuvable"), ("domain_1/x.mxl-flow", "flux")])
def test_domain_path_validation(root, bad, why):
    with pytest.raises(ValueError, match=why):
        mxl.domain_path(bad)


def test_domain_path_symlink_outside_refused(root, tmp_path):
    (tmp_path / "ailleurs").mkdir()
    os.symlink(tmp_path / "ailleurs", root / "lien")
    with pytest.raises(ValueError, match="sous la racine"):
        mxl.domain_path("lien")
    assert mxl.domain_path("") == str(root) and mxl.domain_path("/domain_1/") == str(root / "domain_1")


def test_deleted_mount_detected(tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text("1 2 0:5 / / rw - overlay overlay rw\n"
                    "512 500 0:24 /mxl//deleted /mxl ro,relatime - tmpfs tmpfs rw\n")
    assert mxl.mount_deleted("/mxl", str(info)) and not mxl.mount_deleted("/autre", str(info))
    info.write_text("512 500 0:24 /mxl /mxl ro,relatime - tmpfs tmpfs rw\n")
    assert not mxl.mount_deleted("/mxl", str(info))


def test_capabilities_report_deleted_domain(root, monkeypatch):
    monkeypatch.setattr(mxl, "mount_deleted", lambda path, mountinfo=None: True)
    caps = mxl.capabilities()
    assert not caps["available"] and "supprimé sur l'hôte" in caps["reason"] and "force-recreate" in caps["reason"]
    assert mxl.root_state(str(root))[0] == "deleted"


def test_parse_mxl_info():
    out = mxl.parse_mxl_info("\t Version: 1\n\t Head index: 42\n\t Latency (grains, ms): 2, [37.3 .. 77.3]\nbruit\n")
    assert out == {"Version": "1", "Head index": "42", "Latency (grains, ms)": "2, [37.3 .. 77.3]"}


# --- Domaine actif : demandé (API) puis appliqué (service d'ingest) ------------------------------------------------

def test_change_pending_then_applied_by_ingest_and_revert(ctx, root, admin):
    client, _, Session, queue = ctx
    st = client.get("/mxl", headers=admin).json()
    assert st["configured"] and st["requested"] == "" and st["status"] == "unknown"     # ingest injoignable
    rec = recorder(ctx)
    rec.sync_workers()                                                                # boucle du service d'ingest
    st = client.get("/mxl", headers=admin).json()
    assert st["status"] == "applied" and st["applied"] == "" and mxl.ACTIVE == [str(root)]
    r = client.put("/mxl/domain", headers=admin, json={"domain": "domain_1"})
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["applied"] == ""   # pas encore
    assert r.json()["requested"] == "domain_1" and r.json()["previous"] == ""
    rec.sync_workers()
    st = client.get("/mxl", headers=admin).json()
    assert st["status"] == "applied" and st["applied"] == "domain_1" and mxl.ACTIVE == [str(root / "domain_1")]
    flows = client.get("/mxl/flows", headers=admin).json()
    assert flows["domain"] == "domain_1" and [f["label"] for f in flows["flows"]] == ["Cam 1"]
    assert client.get("/mxl/flows", headers=admin, params={"domain": "/"}).json()["flows"] == []      # racine
    # l'enregistrement utilise le domaine appliqué, même pour une source enregistrée avec la racine
    from mam.ingest.connectors import get_connector
    spec = get_connector("mxl").capture_args(None, {"domain": str(root), "video_flow_id": str(uuid.uuid4())}, None, "/tmp/x.ts", 10, None)
    assert f"domain={root / 'domain_1'}" in spec.feeder
    r = client.post("/mxl/domain/revert", headers=admin)
    assert r.json()["requested"] == "" and r.json()["status"] == "pending"
    rec.sync_workers()
    assert client.get("/mxl", headers=admin).json()["status"] == "applied"
    with Session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent).order_by(AuditEvent.id))]
    assert actions.count("mxl_domain_change_requested") == 1 and "mxl_domain_reverted" in actions
    assert actions.count("mxl_domain_applied") == 3


def test_change_validated_and_failed_when_domain_disappears(ctx, root, admin):
    client, _, Session, _ = ctx
    r = client.put("/mxl/domain", headers=admin, json={"domain": "../etc"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "domain"
    r = client.put("/mxl/domain", headers=admin, json={"domain": "absent"})
    assert r.status_code == 422 and "introuvable" in r.json()["detail"][0]["msg"]
    assert client.put("/mxl/domain", headers=admin, json={"domain": "domain_2"}).json()["status"] in ("pending", "unknown")
    import shutil
    shutil.rmtree(root / "domain_2")                                                 # supprimé avant l'application
    rec = recorder(ctx)
    rec.sync_workers()
    st = client.get("/mxl", headers=admin).json()
    assert st["status"] == "failed" and "introuvable" in st["apply_error"] and st["applied"] is None
    assert next(s for s in st["services"] if s["name"] == "ingest")["state"] == "error"
    with Session() as s:
        ev = s.scalar(select(AuditEvent).where(AuditEvent.action == "mxl_domain_apply_failed"))
        assert ev is not None and "introuvable" in ev.details["error"]
    assert client.post("/mxl/domain/revert", headers=admin).json()["requested"] == ""    # retour possible


def test_not_configured(ctx, admin, monkeypatch):
    client, _, _, _ = ctx
    monkeypatch.setenv("MXL_DOMAINS", "")
    st = client.get("/mxl", headers=admin).json()
    assert not st["configured"] and st["status"] == "not_configured"
    assert client.put("/mxl/domain", headers=admin, json={"domain": "x"}).status_code == 409


def test_admin_only(ctx, root, admin):
    client, _, _, _ = ctx
    tok = client.post("/auth/login", json={"username": "lecteur", "password": PW}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    for method, path, kw in (("get", "/mxl", {}), ("get", "/mxl/flows", {}), ("put", "/mxl/domain", {"json": {"domain": "domain_1"}}),
                             ("post", "/mxl/domain/revert", {})):
        assert getattr(client, method)(path, headers=h, **kw).status_code == 403, path
        assert getattr(client, method)(path, **kw).status_code == 401, path


def test_source_under_root_stores_root(root):
    from mam.ingest.connectors import get_connector
    v = get_connector("mxl").validate({"domain": str(root / "domain_1"), "video_flow_id": str(uuid.uuid4())},
                                      current=None, has_secret=False, ports_in_use=set())
    assert v.config["domain"] == str(root)                     # la source suit le domaine actif


def test_demo_overlay_safe_defaults():
    """Démonstration (test seulement) : image figée, publiée sur 127.0.0.1, port TCP distinct des ports SRT (UDP),
    jamais ajoutée par scripts/install.sh."""
    import pathlib

    import yaml
    root_dir = pathlib.Path(__file__).resolve().parents[1]
    svc = yaml.safe_load((root_dir / "docker-compose.mxl-demo.yml").read_text())["services"]["mxl-demo-generator"]
    assert ":latest" not in svc["image"] and "@" in svc["image"] or "hands-on-" in svc["image"]
    assert svc["ports"] == ["${MXL_DEMO_BIND:-127.0.0.1}:${MXL_DEMO_PORT:-9600}:9600/tcp"]
    assert svc["restart"] == "no" and "healthcheck" in svc
    assert "mxl-demo" not in (root_dir / "scripts/install.sh").read_text()


# --- Caractéristiques du signal (flow_def.json réel, écrit par mxlsink du SDK MXL) --------------------------------

REAL_VIDEO_DEF = {"id": "11111111-1111-5111-8111-111111111111", "description": "MXL Video Flow, 360p25",
                  "tags": {"urn:x-nmos:tag:grouphint/v1.0": ["Media Function 7 pipeline0:Video rsmxlsink0"]},
                  "label": "Probe-video", "parents": [], "media_type": "video/v210", "format": "urn:x-nmos:format:video",
                  "grain_rate": {"numerator": 25, "denominator": 1}, "frame_width": 640, "frame_height": 360,
                  "interlace_mode": "progressive", "colorspace": "BT601", "transfer_characteristic": "SDR",
                  "component_range": "NARROW", "components": [{"name": "Y", "width": 640, "height": 360, "bit_depth": 10},
                                                              {"name": "Cb", "width": 320, "height": 360, "bit_depth": 10},
                                                              {"name": "Cr", "width": 320, "height": 360, "bit_depth": 10}]}


def test_signal_fields_from_real_flow_def():
    s = mxl.signal_fields(REAL_VIDEO_DEF)
    assert s == {"description": "MXL Video Flow, 360p25", "group": "Media Function 7 pipeline0", "group_role": "Video rsmxlsink0",
                 "interlace": "progressive", "colorspace": "BT601", "transfer": "SDR", "component_range": "NARROW",
                 "bit_depth": 10, "sampling": "4:2:2"}
    audio = mxl.signal_fields({"description": "MXL Audio Flow, 2 ch, 48 kHz", "bit_depth": 32, "channel_count": 2,
                               "tags": {"urn:x-nmos:tag:grouphint/v1.0": ["Media Function 7 pipeline0:Audio rsmxlsink1"]}})
    assert audio["bit_depth"] == 32 and audio["group"] == "Media Function 7 pipeline0" and audio["sampling"] is None
    assert mxl.signal_fields({"tags": "x", "components": "y"}) == {k: None for k in s}            # rien de deviné
    assert mxl.signal_fields({"tags": {"urn:x-nmos:tag:grouphint/v1.0": ["sans-role"]}})["group"] == "sans-role"


def test_flows_api_exposes_signal_fields(ctx, root, admin):
    client = ctx[0]
    d = os.path.join(str(root), f"{REAL_VIDEO_DEF['id']}.mxl-flow")
    os.makedirs(d)
    with open(os.path.join(d, "flow_def.json"), "w") as f:
        json.dump(REAL_VIDEO_DEF, f)
    open(os.path.join(d, "data"), "w").close()
    f = client.get("/mxl/flows", headers=admin, params={"domain": "/"}).json()["flows"][0]
    assert (f["group"], f["colorspace"], f["sampling"], f["bit_depth"], f["interlace"]) == ("Media Function 7 pipeline0", "BT601", "4:2:2", 10, "progressive")
