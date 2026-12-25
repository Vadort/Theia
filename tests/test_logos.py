"""Paramètres → Logos : droits, contrôle de l'image d'après son contenu, remplacement sans toucher aux workflows, suppression
refusée tant qu'un workflow l'emploie ; choix dans la brique « Incrustation », et anciennes briques (ID d'un média)."""
import base64
import struct
import uuid

import pytest
from sqlalchemy import select

from mam import logos
from mam.models import AppSetting, AssetStatus, WorkflowMediaJob, WorkflowRun
from mam.workflows import media_ops
from tests.test_workflows import add_asset, drain, grant, link, node, world  # noqa: F401

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def png(w, h, color=6):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", w, h, 8, color, 0, 0, 0) + b"\0" * 8 + b"IDAT"


def jpeg(w, h):
    return b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc2\x00\x11\x08" + struct.pack(">HH", h, w) + b"\0" * 10


def test_image_is_recognised_by_content():
    assert logos.image_info(PNG) == {"ext": "png", "width": 1, "height": 1, "alpha": True}
    assert logos.image_info(png(300, 120, 2)) == {"ext": "png", "width": 300, "height": 120, "alpha": False}
    assert logos.image_info(jpeg(640, 200)) == {"ext": "jpg", "width": 640, "height": 200, "alpha": False}
    for bad in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"GIF89a" + b"\0" * 40, b"\xff\xd8\xff", b"\xff\xd8\xff\xe0\xff\xff", png(0, 5), jpeg(0, 0)):
        assert logos.image_info(bad) is None


def _add(client, h, name="Chaîne", data=PNG, filename="logo.png", who="alice"):
    return client.post("/settings/logos", headers=h[who], data={"name": name} if name else {}, files={"file": (filename, data, "image/png")})


@pytest.fixture
def admin(world):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    return client, Session, h, ids


def test_rights_and_refusals(world):
    client, Session, h, ids = world
    assert client.get("/settings/logos", headers=h["bob"]).status_code == 403
    assert client.get("/settings/logos", headers=h["alice"]).json() == {"items": []}      # gère les workflows : lecture seule
    assert _add(client, h).status_code == 403
    assert client.post("/settings/logos", files={"file": ("l.png", PNG)}).status_code == 401
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    assert _add(client, h, data=b"<svg/>").status_code == 422
    assert _add(client, h, data=png(9000, 10)).status_code == 422
    assert _add(client, h, data=PNG + b"\0" * logos.MAX_BYTES).status_code == 413
    a = _add(client, h, name=None, filename="Habillage.png")
    assert a.status_code == 201 and a.json()["name"] == "Habillage", a.text
    assert _add(client, h, name="habillage").status_code == 409                            # nom déjà pris
    logo = a.json()["id"]
    r = client.get(f"/settings/logos/{logo}/image", headers=h["alice"])
    assert r.content == PNG and r.headers["content-type"] == "image/png"
    assert client.get(f"/settings/logos/{logo}/image", headers=h["bob"]).status_code == 403
    assert client.get(f"/settings/logos/{logo}/image").status_code == 401
    assert client.patch(f"/settings/logos/{logo}", headers=h["alice"], json={"name": "  Soir  "}).json()["name"] == "Soir"
    assert client.patch("/settings/logos/absent", headers=h["alice"], json={"name": "x"}).status_code == 404
    assert client.delete(f"/settings/logos/{logo}", headers=h["alice"]).status_code == 204
    assert client.get("/settings/logos", headers=h["alice"]).json() == {"items": []}


def _workflow(client, h, **params):
    return client.post("/workflows", headers=h["alice"], json={"name": "Habillage", "graph": {
        "nodes": [node("t", "manual"), node("o", "media.overlay", logo=True, **params)], "edges": [link("t", "o")]}})


def test_brick_uses_the_library_and_follows_a_replaced_image(admin):
    client, Session, h, ids = admin
    assert "Paramètres → Logos" in _workflow(client, h).text                               # aucun choix
    assert _workflow(client, h, logo_id="inconnu").status_code == 422
    logo = _add(client, h).json()["id"]
    assert client.get("/workflows/options", headers=h["alice"]).json()["logos"] == [{"id": logo, "name": "Chaîne"}]
    wf = _workflow(client, h, logo_id=logo)
    assert wf.status_code == 201, wf.text
    listed = client.get("/settings/logos", headers=h["alice"]).json()["items"][0]
    assert listed["used_by"] == ["Habillage"]
    refused = client.delete(f"/settings/logos/{logo}", headers=h["alice"])
    assert refused.status_code == 409 and "Habillage" in refused.text

    def key():
        with Session() as s:
            return logos.get_logo(s, logo)["key"]

    def trash():
        with Session() as s:
            return s.get(AppSetting, logos.SETTING_KEY).value["trash"]
    run = client.post(f"/workflows/{wf.json()['id']}/runs", headers=h["alice"], json={"asset_id": str(add_asset(Session, ids["rushes"], status=AssetStatus.INDEXED))})
    assert run.status_code in (200, 201, 202), run.text
    drain(Session)
    with Session() as s:
        job = s.scalar(select(WorkflowMediaJob))
        assert job.params["logo_key"] == key() and job.params["logo_ext"] == "png"
    first = key()
    # Job en cours : l'ancienne image reste lisible jusqu'à sa fin, puis est effacée à la modification suivante.
    r = client.put(f"/settings/logos/{logo}/image", headers=h["alice"], files={"file": ("n.jpg", jpeg(64, 32), "image/jpeg")})
    assert r.status_code == 200 and (r.json()["width"], r.json()["alpha"]) == (64, False) and r.json()["version"] != listed["version"]
    assert key() != first and trash() == {first: logo}
    with Session() as s:
        s.scalar(select(WorkflowRun)).status = "succeeded"
        s.commit()
    client.patch(f"/settings/logos/{logo}", headers=h["alice"], json={"name": "Soir"})
    assert trash() == {}


def test_older_bricks_with_a_media_id_still_work(admin):
    client, _, h, _ = admin
    assert media_ops.clean_op("overlay", {"logo": True, "logo_asset": "A1B2C3"})["logo_id"] == "asset"
    wf = _workflow(client, h, logo_asset="A1B2C3")
    assert wf.status_code == 201, wf.text
    with pytest.raises(media_ops.OptionError):
        media_ops.clean_op("overlay", {"logo": True, "logo_id": "asset"})
    assert uuid.UUID(wf.json()["id"])
