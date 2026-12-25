"""Subclips virtuels et leur livraison physique par la fonction « Send to » existante :
- API : création, liste, modification, suppression ; validation des points IN/OUT ; anti-doublon ; droits du dossier
  du parent (lecture pour lister, modification pour écrire ; non lisible : 404) ;
- « Send to » avec `subclip_id` (même route que le média entier) : segment copié dans l'envoi, nom proposé, subclip
  d'un autre média refusé, « Envoyer quand même » et relance gardent le segment ;
- service d'envoi : extraction du segment (conteneur FFmpeg dédié, une place des 8) avant analyse et transcodage ;
- FFmpeg réel : segment extrait à l'image près ; job accepté par le lanceur de conteneurs."""
import json
import os
import shutil
import subprocess
import uuid

import pytest

from mam.models import Asset, AssetStatus, SendJob, Subclip
from mam.send import ToolError, clip_args
from test_send_to import FakeTools, conform_probe, env, job, leftovers, mp4_probe, ply_file, sender  # noqa: F401
from test_storages import FakeMounterClient, api, scan_env, smb  # noqa: F401  (fixtures)


def _clip(client, h, asset_id, title="Lancement", tc_in=10.0, tc_out=20.0):
    return client.post(f"/assets/{asset_id}/subclips", headers=h, json={"title": title, "tc_in": tc_in, "tc_out": tc_out})


def _grant_edit(Session, folder_id, email):
    from mam.models import FolderGrant, FolderRole, User
    from sqlalchemy import select
    with Session() as s:
        user = s.scalar(select(User).where(User.email == email))
        grant = s.scalar(select(FolderGrant).where(FolderGrant.folder_id == folder_id, FolderGrant.user_id == user.id))
        if grant is None:
            s.add(FolderGrant(folder_id=folder_id, user_id=user.id, role=FolderRole.EDITOR))
        else:
            grant.role = FolderRole.EDITOR
        s.commit()


# --- API des subclips ----------------------------------------------------------------------------------

def test_subclip_crud_is_virtual(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    r = _clip(client, h, ids["asset"], tc_in=10.0004, tc_out=20.5)
    assert r.status_code == 201, r.text
    c = r.json()
    assert (c["tc_in"], c["tc_out"], c["duration"]) == (10.0, 20.5, 10.5)        # arrondi à la milliseconde
    with Session() as s:                                    # média enfant : original partagé, rien de recopié ni d'envoyé
        parent, child = s.get(Asset, ids["asset"]), s.get(Asset, uuid.UUID(c["child_id"]))
        assert s.query(Asset).count() == 2 and s.query(SendJob).count() == 0
        assert child.storage_key == parent.storage_key and child.id != parent.id and child.code != parent.code
        assert (child.title, child.duration_seconds, child.folder_id) == ("Lancement", 10.5, parent.folder_id)
    _clip(client, h, ids["asset"], title="Début", tc_in=0, tc_out=5)
    listed = client.get(f"/assets/{ids['asset']}/subclips", headers=h).json()
    assert [x["title"] for x in listed] == ["Début", "Lancement"]                 # ordre du point d'entrée
    r = client.patch(f"/subclips/{c['id']}", headers=h, json={"title": "Lancement JT", "tc_out": 25})
    assert r.status_code == 200 and r.json()["title"] == "Lancement JT" and r.json()["tc_out"] == 25.0
    assert client.delete(f"/subclips/{c['id']}", headers=h).status_code == 204
    assert [x["title"] for x in client.get(f"/assets/{ids['asset']}/subclips", headers=h).json()] == ["Début"]
    assert client.delete(f"/subclips/{c['id']}", headers=h).status_code == 404


@pytest.mark.parametrize("tc_in, tc_out, field", [(20, 10, "tc_out"), (10, 10.01, "tc_out"), (50, 61, "tc_out")])
def test_invalid_ranges_refused(env, tc_in, tc_out, field):
    client, Session, queue, folders, login, login_op, root, ids = env
    r = _clip(client, login("admin"), ids["asset"], tc_in=tc_in, tc_out=tc_out)
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == field


def test_negative_or_missing_points_refused(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    assert _clip(client, h, ids["asset"], tc_in=-1, tc_out=5).status_code == 422
    assert client.post(f"/assets/{ids['asset']}/subclips", headers=h, json={"title": "x", "tc_in": 1}).status_code == 422
    assert _clip(client, h, ids["asset"], title="").status_code == 422


def test_only_videos_have_subclips(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        img = Asset(title="photo", filename="p.jpg", mime_type="image/jpeg", size_bytes=10, storage_key="originals/p",
                    folder_id=folders["nas"], status=AssetStatus.INDEXED, media_metadata={"detected_kind": "image"})
        s.add(img)
        s.commit()
        img_id = img.id
    r = _clip(client, login("admin"), img_id, tc_in=0, tc_out=1)
    assert r.status_code == 422 and "vidéos" in r.json()["detail"][0]["msg"]


def test_duplicate_segment_refused(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    first = _clip(client, h, ids["asset"]).json()
    r = _clip(client, h, ids["asset"], title="Autre nom")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate"
    other = _clip(client, h, ids["asset"], tc_in=30, tc_out=40).json()
    r = client.patch(f"/subclips/{other['id']}", headers=h, json={"tc_in": 10, "tc_out": 20})
    assert r.status_code == 409 and r.json()["detail"]["subclip_id"] == first["id"]
    assert client.patch(f"/subclips/{first['id']}", headers=h, json={"title": "Renommé"}).status_code == 200   # lui-même


def test_rights_follow_parent_folder(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"]).json()
    # « lecteur » (lecture seule sur le NAS) : liste, mais ni création, ni modification, ni suppression
    lecteur = login("lecteur")
    assert len(client.get(f"/assets/{ids['asset']}/subclips", headers=lecteur).json()) == 1
    assert _clip(client, lecteur, ids["asset"], tc_in=1, tc_out=2).status_code == 403
    assert client.patch(f"/subclips/{c['id']}", headers=lecteur, json={"title": "x"}).status_code == 403
    assert client.delete(f"/subclips/{c['id']}", headers=lecteur).status_code == 403
    # « autre » (aucun droit) : ni le média ni ses subclips n'existent pour lui
    autre = login("autre")
    assert client.get(f"/assets/{ids['asset']}/subclips", headers=autre).status_code == 404
    assert client.patch(f"/subclips/{c['id']}", headers=autre, json={"title": "x"}).status_code == 404
    assert client.delete(f"/subclips/{c['id']}", headers=autre).status_code == 404
    # droit de modification accordé : création possible
    _grant_edit(Session, folders["nas"], "lecteur@example.org")
    assert _clip(client, login("lecteur"), ids["asset"], tc_in=1, tc_out=2).status_code == 201


# --- « Send to » d'un subclip : la même fonction ------------------------------------------------------

def test_send_to_with_subclip_uses_same_route_and_snapshots_segment(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"], title="Lancement JT", tc_in=12.5, tc_out=42.0).json()
    h = login_op()                                                                # lecture du média + dépôt sur le ply
    opts = client.get(f"/assets/{ids['asset']}/send-options", headers=h, params={"subclip_id": c["id"]}).json()
    assert opts["default_filename"] == "Lancement JT.mxf"
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "subclip_id": c["id"]})
    assert r.status_code == 201, r.text
    out = r.json()
    assert (out["clip_in"], out["clip_out"], out["clip_title"], out["subclip_id"]) == (12.5, 42.0, "Lancement JT", c["id"])
    assert out["filename"] == "Lancement JT.mxf"
    # le subclip modifié ensuite ne change pas l'envoi demandé
    client.patch(f"/subclips/{c['id']}", headers=login("admin"), json={"tc_out": 50})
    j = job(Session, out["id"])
    assert (j.clip_in, j.clip_out) == (12.5, 42.0)
    # sans subclip : média entier, comme avant
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "filename": "entier.mxf"})
    assert r.json()["clip_in"] is None and r.json()["subclip_id"] is None


def test_send_to_refuses_subclip_of_another_asset(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        other = Asset(title="autre", filename="o.mxf", mime_type="application/mxf", size_bytes=10, storage_key="originals/o",
                      folder_id=folders["nas"], status=AssetStatus.INDEXED, media_metadata={"detected_kind": "video"},
                      duration_seconds=30.0)
        s.add(other)
        s.flush()
        clip = Subclip(asset_id=other.id, title="x", tc_in=0, tc_out=5)
        s.add(clip)
        s.commit()
        clip_id = clip.id
    h = login_op()
    for sid in (clip_id, uuid.uuid4()):
        r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "subclip_id": str(sid)})
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "subclip_id"
    # média non lisible : 404 avant tout (le subclip ne révèle rien)
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login("autre"),
                    json={"storage_id": str(ids["ply"]), "subclip_id": str(clip_id)})
    assert r.status_code == 404


class ClipTools(FakeTools):
    """Outils simulés + extraction du segment (clip.mkv) ; garde les arguments de chaque appel."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.args: list[list[str]] = []

    def run(self, tool, args, work, timeout, on_progress=None, duration=None, idle_timeout=None):
        self.args.append(list(args))
        if tool == "ffmpeg" and args[-1].endswith("/clip.mkv"):
            self.calls.append("clip")
            if "clip" in self.fail:
                raise ToolError(self.fail["clip"])
            open(args[-1], "wb").write(b"SEGMENT")
            return
        super().run(tool, args, work, timeout, on_progress, duration, idle_timeout)


def _probe_for_clip(duration=29.5):
    def probe(path):
        if path.endswith("pad.mxf"):
            return conform_probe(duration)
        if path.endswith("clip.mkv"):
            return mp4_probe(duration)
        return conform_probe()
    return probe


def test_sender_extracts_segment_then_delivers_it(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"], title="Lancement", tc_in=12.5, tc_out=42.0).json()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "subclip_id": c["id"]})
    tools = ClipTools()
    sender(Session, queue, root, tools=tools, probe=_probe_for_clip()).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done", j.error
    # segment extrait d'abord, puis le parcours habituel (jamais une copie de l'original entier)
    assert tools.calls == ["clip", "loudness", "transcode", "raw2bmx", "mxf2raw", "qc"] and j.mode == "transcode"
    args = tools.args[0]
    assert args[args.index("-ss") + 1] == "12.499" and args[args.index("-t") + 1] == "29.500"
    assert all("source." not in a for call in tools.args[1:] for a in call)       # la suite porte sur le segment
    assert ply_file(root, ids, "Lancement.mxf").read_bytes() == b"PAD-MXF-AS10"
    assert leftovers(root, ids) == []


def test_segment_extraction_failure_is_explained_and_nothing_published(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"]).json()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"]), "subclip_id": c["id"]})
    sender(Session, queue, root, tools=ClipTools(fail={"clip": "Invalid data"}), probe=_probe_for_clip()).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "extraction du subclip impossible" in j.error
    assert not ply_file(root, ids, "Lancement.mxf").exists() and leftovers(root, ids) == []
    # segment trop court (média plus court que prévu) : refusé
    r2 = client.post(f"/sends/{j.id}/retry", headers=login_op(), json={})
    assert r2.status_code == 202
    sender(Session, queue, root, tools=ClipTools(), probe=_probe_for_clip(duration=3.0)).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "failed" and "incomplet" in j.error
    assert (j.clip_in, j.clip_out) == (10.0, 20.0)                                # la relance garde le segment


def test_force_pivot_of_subclip_produces_segment_never_copies_whole_pivot(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    from test_send_to import _pivot
    _pivot(Session, ids["asset"])                                                 # pivot entier déjà prêt
    c = _clip(client, login("admin"), ids["asset"], title="Seg", tc_in=1, tc_out=4).json()
    h = login_op()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "subclip_id": c["id"]})
    sender(Session, queue, root, tools=ClipTools(fail={"loudness": "x"}), probe=_probe_for_clip(3.0)).run_once()
    failed = r.json()["id"]
    assert job(Session, failed).status == "failed"
    out = client.get(f"/assets/{ids['asset']}/sends", headers=h).json()[0]
    assert out["can_force_pivot"] and "produit pendant l'envoi" in out["force_pivot_info"]
    r = client.post(f"/sends/{failed}/force-pivot", headers=h, json={})
    assert r.status_code == 201 and (r.json()["clip_in"], r.json()["clip_out"]) == (1.0, 4.0)
    tools = ClipTools()
    sender(Session, queue, root, tools=tools, probe=_probe_for_clip(3.0)).run_once()
    j = job(Session, r.json()["id"])
    assert j.status == "done", j.error
    assert tools.calls == ["clip", "pivot"]                                       # segment produit, pas le pivot entier
    assert ply_file(root, ids, "Seg.mxf").read_bytes() == b"PIVOT-PRODUIT"


# --- FFmpeg réel et lanceur de conteneurs ----------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")
def test_real_ffmpeg_extracts_frame_accurate_segment(tmp_path):
    """Source 25 i/s, GOP de 50 images, compteur d'images incrusté : le segment [1,24 s ; 2,48 s[ contient exactement
    31 images, la première est l'image n° 31 (et non l'image clé précédente), tout l'audio est conservé en PCM."""
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=4",
                    "-f", "lavfi", "-i", "sine=f=440:duration=4:sample_rate=48000", "-c:v", "libx264", "-g", "50",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
    dst = tmp_path / "clip.mkv"
    from mam.transcoder.ffmpeg import run_ffmpeg
    run_ffmpeg(clip_args(str(src), str(dst), 1.24, 2.48, threads=1), 120)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json",
                                       str(dst)], capture_output=True, text=True, check=True).stdout)
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert v["codec_name"] == "ffv1" and int(v["nb_read_frames"]) == 31
    assert a["codec_name"] == "pcm_s24le" and abs(float(probe["format"]["duration"]) - 1.24) < 0.05
    # première image du segment = image 31 de la source (comparaison pixel à pixel)
    def frame(path, ss=None, select=None):
        args = ["ffmpeg", "-nostdin", "-v", "error"] + (["-ss", ss] if ss else []) + ["-i", str(path)]
        args += (["-vf", select] if select else []) + ["-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        return subprocess.run(args, capture_output=True, check=True).stdout
    assert frame(dst) == frame(src, select="select=eq(n\\,31)")
    assert frame(dst) != frame(src, select="select=eq(n\\,30)")


def test_clip_job_accepted_by_the_launcher(monkeypatch):
    from mam.launcher.main import JobIn, Launcher, Settings
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    launcher = Launcher(FakeBackend(), Settings())
    launcher.s.storage_host_root = "/srv/mam/storages"
    launcher.validate(JobIn(job_id=uuid.uuid4(), tool="ffmpeg", args=clip_args("/output/source.mxf", "/output/clip.mkv", 12.5, 42),
                            timeout_s=600, output_dir={"storage_id": str(uuid.uuid4()), "path": f"A/.theia-send-{uuid.uuid4()}"}))


def test_force_pivot_of_subclip_refused_without_pivot_format(env):
    """Aucun format pivot configuré : « Envoyer quand même » livrerait l'original entier — refusé pour un subclip."""
    client, Session, queue, folders, login, login_op, root, ids = env
    assert client.put("/settings/pivot", headers=login("admin"), json={"profile": "none"}).status_code == 200
    c = _clip(client, login("admin"), ids["asset"], title="Seg", tc_in=1, tc_out=4).json()
    h = login_op()
    r = client.post(f"/assets/{ids['asset']}/sends", headers=h, json={"storage_id": str(ids["ply"]), "subclip_id": c["id"]})
    sender(Session, queue, root, tools=ClipTools(fail={"loudness": "x"}), probe=_probe_for_clip(3.0)).run_once()
    failed = r.json()["id"]
    assert client.get(f"/assets/{ids['asset']}/sends", headers=h).json()[0]["can_force_pivot"] is False
    r = client.post(f"/sends/{failed}/force-pivot", headers=h, json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "no_pivot"
    # un envoi « pivot » de subclip déjà en base (créé avant le changement de réglage) échoue sans rien livrer
    with Session() as s:
        j = SendJob(asset_id=ids["asset"], storage_id=ids["ply"], filename="seg.bin", status="pending", kind="pivot",
                    clip_in=1.0, clip_out=4.0)
        s.add(j)
        s.commit()
        jid = j.id
    sender(Session, queue, root, tools=ClipTools(), probe=_probe_for_clip(3.0)).run_once()
    j = job(Session, str(jid))
    assert j.status == "failed" and "jamais l'original entier" in j.error
    assert not ply_file(root, ids, "seg.bin").exists() and leftovers(root, ids) == []


# --- Média enfant ---------------------------------------------------------------------------------------------------

def test_child_page_metadata_and_link_to_parent(env):
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    c = _clip(client, h, ids["asset"]).json()
    page = client.get(f"/assets/{c['child_id']}", headers=h).json()
    assert page["clip"] == {"id": c["id"], "parent_id": str(ids["asset"]), "tc_in": 10.0, "tc_out": 20.0}
    assert client.get(f"/assets/{ids['asset']}", headers=h).json()["clip"] is None
    # métadonnées indépendantes de celles du parent
    r = client.put(f"/assets/{c['child_id']}/metadata", headers=h, json={"items": [{"key": "Sujet", "value": "x"}]})
    assert r.status_code == 200 and client.get(f"/assets/{ids['asset']}", headers=h).json()["custom_metadata"] == []
    # points déplacés : la durée suit ; pas de subclip d'un subclip
    client.patch(f"/subclips/{c['id']}", headers=h, json={"tc_out": 30})
    assert client.get(f"/assets/{c['child_id']}", headers=h).json()["duration_seconds"] == 20.0
    assert _clip(client, h, c["child_id"], tc_in=0, tc_out=1).status_code == 422


def test_child_deletion_never_touches_the_original(env):
    from mam import subclips
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"]).json()
    with Session() as s:
        parent = s.get(Asset, ids["asset"])
        child = s.get(Asset, uuid.UUID(c["child_id"]))
        keys = subclips.delete_child(s, child)
        assert parent.storage_key not in keys
        # aucune ligne « dérivé » (recalcul en attente après une nouvelle version) : les fichiers en place partent quand même
        assert {f"derivatives/{c['child_id']}/{n}" for n in ("proxy.mp4", "thumbnail.jpg", "waveform.json")} <= set(keys)
        s.commit()
        assert s.query(Asset).count() == 1 and s.query(Subclip).count() == 0


def test_parent_changes_are_followed_and_shared_check_ignores_children(env):
    from mam.storage_refs import shared_by_others
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"]).json()
    with Session() as s:
        parent = s.get(Asset, ids["asset"])
        assert not shared_by_others(s, parent)                   # l'archivage du parent reste possible
        parent.storage_key = "originals/nouvelle"
        s.commit()
        child = s.get(Asset, uuid.UUID(c["child_id"]))
        assert child.storage_key == "originals/nouvelle"
        child.title = "Renommé"
        s.commit()
        assert s.get(Subclip, uuid.UUID(c["id"])).title == "Renommé"


def test_send_and_workflow_of_child_are_limited_to_its_segment(env):
    from mam.models import Workflow
    from mam.workflows.engine import create_run
    client, Session, queue, folders, login, login_op, root, ids = env
    c = _clip(client, login("admin"), ids["asset"], tc_in=12.5, tc_out=42.0).json()
    r = client.post(f"/assets/{c['child_id']}/sends", headers=login_op(), json={"storage_id": str(ids["ply"])})
    assert r.status_code == 201, r.text
    assert (r.json()["clip_in"], r.json()["clip_out"]) == (12.5, 42.0)
    with Session() as s:
        wf = Workflow(name="w", graph={"nodes": [], "edges": []}, trigger={})
        s.add(wf)
        s.flush()
        run = create_run(s, wf, s.get(Asset, uuid.UUID(c["child_id"])), "k", "manual")
        assert (run.clip_in, run.clip_out) == (12.5, 42.0)


def test_old_subclips_get_their_child(env):
    from mam.subclips import backfill
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        s.add(Subclip(asset_id=ids["asset"], title="Ancien", tc_in=1, tc_out=3))
        s.commit()
        assert len(backfill(s)) == 1 and backfill(s) == []


def test_transcript_saved_and_cut_for_the_child(env):
    from mam.transcripts import save
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    c = _clip(client, h, ids["asset"], tc_in=10, tc_out=20).json()
    assert client.get(f"/assets/{ids['asset']}/transcript", headers=h).json() is None
    with Session() as s:
        save(s, s.get(Asset, ids["asset"]), [[0, 5, "avant"], [9, 12, "début"], [15, 25, "fin"]], "fr")
        s.commit()
    assert len(client.get(f"/assets/{ids['asset']}/transcript", headers=h).json()["segments"]) == 3
    own = client.get(f"/assets/{c['child_id']}/transcript", headers=h).json()
    assert own["from_parent"] and own["segments"] == [[0.0, 2.0, "début"], [5.0, 10.0, "fin"]]
    assert client.get(f"/assets/{ids['asset']}/transcript", headers=login("autre")).status_code == 404


def test_search_filter_on_subclips(env):
    """Type « Subclip » : seulement les subclips, qui gardent aussi la famille de leur fichier (PostgreSQL comme Elasticsearch)."""
    from mam.search.index import build_document
    from mam.search.query import SearchParams, build_es_query
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    child = _clip(client, h, ids["asset"]).json()["child_id"]
    found = client.get("/assets", params={"type": "subclip"}, headers=h).json()
    assert [a["id"] for a in found["items"]] == [child]
    family = client.get(f"/assets/{child}", headers=h).json()["mime_type"].split("/")[0]
    same = client.get("/assets", params={"type": family}, headers=h).json()["items"]
    assert {child, str(ids["asset"])} <= {a["id"] for a in same}
    assert {"term": {"media_type": "subclip"}} in build_es_query(SearchParams(type="subclip"), None)["query"]["bool"]["filter"]
    with Session() as s:
        types = {bool(a.subclip_id): build_document(a, None, [])["media_type"] for a in s.query(Asset)}
    assert types[True] == [family, "subclip"] and types[False] == family
