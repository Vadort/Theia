"""Logos de la brique « Incrustation » (Paramètres → Logos) : liste dans app_settings, images dans le stockage objet
(`logos/`). Une image remplacée garde l'identifiant du logo : les workflows prennent la nouvelle sans être retouchés.
L'ancienne n'est effacée que lorsque plus aucun job ne peut la lire (`trash`)."""
import struct

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.models import AppSetting, Workflow, WorkflowRun

SETTING_KEY = "workflow_logos"
PREFIX = "logos/"
MAX_LOGOS = 100
MAX_BYTES = 10 * 1024 * 1024
MAX_SIDE = 8192
FROM_ASSET = "asset"                    # choix de la brique : l'image d'un média, désigné par son ID court
MIME = {"png": "image/png", "jpg": "image/jpeg"}


def get_logos(db: Session) -> list[dict]:
    row = db.get(AppSetting, SETTING_KEY)
    return list((row.value or {}).get("items") or []) if row else []


def get_logo(db: Session, logo_id: str) -> dict | None:
    return next((x for x in get_logos(db) if x["id"] == logo_id), None)


def image_info(data: bytes) -> dict | None:
    """{ext, width, height, alpha} d'un PNG ou d'un JPEG, d'après son contenu (jamais son nom) ; None sinon."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR" and len(data) >= 33:
        w, h = struct.unpack(">II", data[16:24])
        return {"ext": "png", "width": w, "height": h, "alpha": data[25] in (4, 6) or b"tRNS" in data[:data.find(b"IDAT")]} if w and h else None
    if data[:3] != b"\xff\xd8\xff":
        return None
    i = 2
    while i + 9 <= len(data):
        if data[i] != 0xFF:
            return None
        code = data[i + 1]
        if code == 0xFF:                                     # octet de remplissage
            i += 1
        elif 0xC0 <= code <= 0xCF and code not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return {"ext": "jpg", "width": w, "height": h, "alpha": False} if w and h else None
        else:
            i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    return None


def _uses(graph: dict | None) -> set[str]:
    return {str(p["logo_id"]) for n in (graph or {}).get("nodes") or []
            if (p := n.get("params") or {}).get("logo") and p.get("logo_id") not in (None, "", FROM_ASSET)}


def usage(db: Session) -> dict[str, list[str]]:
    """Workflows qui emploient chaque logo."""
    out: dict[str, list[str]] = {}
    for wf in db.scalars(select(Workflow).order_by(Workflow.name)):
        for logo_id in _uses(wf.graph):
            out.setdefault(logo_id, []).append(wf.name)
    return out


def running(db: Session) -> set[str]:
    """Logos employés par un job en attente ou en cours."""
    out: set[str] = set()
    for graph in db.scalars(select(WorkflowRun.graph).where(WorkflowRun.status.in_(("pending", "running")))):
        out |= _uses(graph)
    return out


def save(db: Session, change, user_id) -> list[str]:
    """Applique `change(items) → (items, fichiers retirés {clé: logo})` sous verrou. Rend les fichiers à effacer après validation."""
    row = db.scalar(select(AppSetting).where(AppSetting.key == SETTING_KEY).with_for_update().execution_options(populate_existing=True))
    value = (row.value if row else None) or {}
    items, retired = change([dict(x) for x in value.get("items") or []])
    trash = {**(value.get("trash") or {}), **retired}
    busy = running(db) if trash else set()
    gone = [key for key, logo_id in trash.items() if logo_id not in busy]
    value = {"items": items, "trash": {k: v for k, v in trash.items() if k not in gone}}
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value=value, updated_by=user_id))
    else:
        row.value, row.updated_by = value, user_id
    db.commit()
    return gone
