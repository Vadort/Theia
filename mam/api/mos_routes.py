"""Conduites de la rédaction (MOS) : page « Conduites », vidéos attendues, réglages du lien (mam.mos, mam.mos_gateway)."""
import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from mam import mos, mos_gateway
from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, get_db, require_capability
from mam.auth import Principal
from mam.models import AppSetting, Asset, AssetStatus, Folder, MosPlaceholder, Rundown
from mam.permissions import Right, in_folders, readable_folder_ids
from mam.queue import TaskQueue, get_queue

router = APIRouter(tags=["rundowns"])
View = Annotated[Principal, Depends(require_capability("rundowns.view"))]
Edit = Annotated[Principal, Depends(require_capability("rundowns.edit"))]
Admin = Annotated[Principal, Depends(require_capability("settings.manage"))]
Db = Annotated[Session, Depends(get_db)]
State = Literal["ready", "processing", "archived", "missing", "waiting", "unknown", "other"]


class RundownCard(BaseModel):
    id: uuid.UUID
    ncs: str
    slug: str
    channel: str | None
    starts_at: str | None = Field(description="heure donnée par la rédaction, telle quelle")
    ready: bool = Field(description="conduite validée par la rédaction (roReadyToAir)")
    stories: int
    videos: int = Field(description="éléments vidéo de Theia")
    waiting: int = Field(description="éléments de Theia pas encore prêts")
    updated_at: datetime


class RundownItem(BaseModel):
    id: str
    slug: str
    object: str
    state: State
    asset_id: uuid.UUID | None = Field(description="seulement si le média est lisible par ce compte")
    title: str | None
    duration: float | None


class RundownStory(BaseModel):
    id: str
    slug: str
    num: str
    text: str | None
    items: list[RundownItem]


class RundownOut(RundownCard):
    duration: str | None
    rows: list[RundownStory]


class PlaceholderOut(BaseModel):
    id: str
    slug: str
    duration: float | None
    description: str | None
    created_by: str | None
    created_at: datetime
    asset_id: uuid.UUID | None
    asset_title: str | None
    used_in: list[str] = Field(description="conduites qui l'attendent")


class RundownsOut(BaseModel):
    enabled: bool
    items: list[RundownCard]
    wanted: list[PlaceholderOut] = Field(description="vidéos demandées par la rédaction : celles qui manquent d'abord")


class MediaRef(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    duration: float | None
    state: State
    reference: str = Field(description="référence MOS (ncsItem) à glisser ou coller dans un sujet")


class LinkIn(BaseModel):
    asset_id: uuid.UUID


def _cards(db: Session, rows: list[Rundown], mos_id: str) -> tuple[list[RundownCard], dict]:
    names = {n["id"]: n["name"] for n in mos.get_config(db)["ncs"]}
    own = {r.id: mos.own_items(r, mos_id) for r in rows}
    states = mos.resolve(db, {i["obj"] for items in own.values() for _, i in items})
    out = [RundownCard(id=r.id, ncs=names.get(r.ncs_id, r.ncs_id), slug=r.slug or r.ro_id, channel=r.channel, starts_at=r.starts_at, ready=r.ready,
                       stories=len(r.stories or []), videos=len(own[r.id]), waiting=sum(states[i["obj"]]["state"] != mos.READY if i["obj"] else 1 for _, i in own[r.id]),
                       updated_at=r.updated_at) for r in rows]
    return out, states


@router.get("/rundowns", response_model=RundownsOut)
def rundowns(db: Db, principal: View) -> RundownsOut:
    """Conduites reçues de la rédaction, et vidéos qu'elle attend."""
    cfg = mos.get_config(db)
    rows = list(db.scalars(select(Rundown).order_by(Rundown.starts_at.desc(), Rundown.updated_at.desc()).limit(200)))
    cards, _ = _cards(db, rows, cfg["mos_id"])
    used: dict[str, list[str]] = {}
    for r in rows:
        for _, i in mos.own_items(r, cfg["mos_id"]):
            used.setdefault(i["obj"], []).append(r.slug or r.ro_id)
    readable = readable_folder_ids(db, principal)
    wanted = [PlaceholderOut(id=p.obj_id, slug=p.slug, duration=p.duration, description=p.description, created_by=p.created_by, created_at=p.created_at,
                             asset_id=p.asset_id if a and a.folder_id in readable else None, asset_title=a.title if a and a.folder_id in readable else "un média" if a else None,
                             used_in=sorted(set(used.get(p.obj_id, []))))
              for p, a in db.execute(select(MosPlaceholder, Asset).join(Asset, Asset.id == MosPlaceholder.asset_id, isouter=True)
                                     .order_by(MosPlaceholder.asset_id.is_not(None), MosPlaceholder.created_at.desc()).limit(200)).tuples()]
    return RundownsOut(enabled=cfg["enabled"], items=cards, wanted=wanted)


@router.get("/rundowns/media", response_model=list[MediaRef])
def rundown_media(db: Db, principal: View, q: Annotated[str, Query(max_length=100)] = "") -> list[MediaRef]:
    """Médias proposés à la rédaction et lisibles par ce compte, avec leur référence MOS ; 20 au plus, les plus récents d'abord."""
    cfg = mos.get_config(db)
    folders = mos.exposed_folders(db, cfg) & readable_folder_ids(db, principal)
    if not cfg["enabled"] or not folders:
        return []
    query = select(Asset).where(in_folders(db, Asset.folder_id, folders), Asset.status == AssetStatus.INDEXED)
    for word in q.split()[:8]:
        safe = re.sub(r"([\\%_])", r"\\\1", word)
        query = query.where(or_(Asset.title.ilike(f"%{safe}%", escape="\\"), Asset.code == word.upper()))
    return [MediaRef(id=a.id, code=a.code, title=a.title, duration=a.duration_seconds, state=mos.asset_state(a), reference=mos.item_reference(cfg["mos_id"], a))
            for a in db.scalars(query.order_by(Asset.created_at.desc()).limit(20))]


@router.get("/rundowns/{rundown_id}", response_model=RundownOut)
def rundown(rundown_id: uuid.UUID, db: Db, principal: View) -> RundownOut:
    """Une conduite : ses sujets dans l'ordre, et l'état de chaque vidéo."""
    row = db.get(Rundown, rundown_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conduite introuvable : la rédaction l'a peut-être supprimée")
    mos_id = mos.get_config(db)["mos_id"]
    cards, states = _cards(db, [row], mos_id)
    readable = readable_folder_ids(db, principal)

    def item(i: dict) -> RundownItem:
        if i["mos"].lower() != mos_id.lower():
            return RundownItem(id=i["id"], slug=i["slug"], object=i["obj"], state="other", asset_id=None, title=None, duration=None)
        found = states.get(i["obj"]) or {"state": "unknown", "asset": None, "placeholder": None}
        a = found["asset"] if found["asset"] is not None and found["asset"].folder_id in readable else None
        return RundownItem(id=i["id"], slug=i["slug"], object=i["obj"], state=found["state"], asset_id=a.id if a else None, title=a.title if a else None,
                           duration=a.duration_seconds if a else found["placeholder"].duration if found["placeholder"] else None)
    return RundownOut(**cards[0].model_dump(), duration=row.duration,
                      rows=[RundownStory(id=s["id"], slug=s["slug"], num=s["num"], text=s.get("text"), items=[item(i) for i in s["items"]]) for s in row.stories or []])


@router.put("/rundowns/wanted/{obj_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def link_wanted(obj_id: str, body: LinkIn, db: Db, principal: Edit) -> Response:
    """Associe un média à une vidéo attendue : la rédaction est prévenue dès qu'il est prêt."""
    row = db.get(MosPlaceholder, obj_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "vidéo attendue introuvable")
    asset = _asset_for(db, principal, body.asset_id, Right.READ)
    row.asset_id = asset.id
    mos.announce(db, mos.get_config(db))
    db.commit()
    audit_event(db, "rundown_video_linked", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id), wanted=row.slug)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/rundowns/wanted/{obj_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def drop_wanted(obj_id: str, db: Db, principal: Edit) -> Response:
    """Retire une vidéo attendue (jamais le média associé). La rédaction reçoit la suppression."""
    row = db.get(MosPlaceholder, obj_id)
    if row is not None:
        slug = row.slug
        db.delete(row)
        db.commit()
        audit_event(db, "rundown_video_removed", user_id=str(principal.user.id), target_type="rundown", target_id=obj_id, wanted=slug)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Réglages ------------------------------------------------------------------------------------------------------

NAME = re.compile(r"[A-Za-z0-9._\-]{1,128}")
HOST = re.compile(r"[A-Za-z0-9.\-:]{1,253}")


class NcsIn(BaseModel):
    id: str = Field(description="ncsID, tel que réglé dans la rédaction")
    name: str = Field(min_length=1, max_length=100)
    host: str
    lower: int = Field(mos.LOWER, ge=1, le=65535)
    upper: int = Field(mos.UPPER, ge=1, le=65535)
    encoding: Literal["utf-16-be", "utf-8"] = "utf-16-be"

    @field_validator("id", "host")
    @classmethod
    def _clean(cls, v: str, info) -> str:
        v = v.strip()
        if not (NAME if info.field_name == "id" else HOST).fullmatch(v):
            raise ValueError("lettres, chiffres, points et tirets seulement")
        return v


class MosIn(BaseModel):
    enabled: bool = False
    mos_id: str = "theia.mos"
    folder_ids: list[uuid.UUID] = Field([], max_length=200, description="dossiers proposés à la rédaction, sous-dossiers compris")
    ncs: list[NcsIn] = Field([], max_length=8)

    @field_validator("mos_id")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME.fullmatch(v.strip()):
            raise ValueError("lettres, chiffres, points et tirets seulement")
        return v.strip()


class NcsState(BaseModel):
    id: str
    connected: bool
    pending: int = Field(description="messages en attente d'envoi")
    last_seen_seconds: float | None
    error: str | None


class MosFolder(BaseModel):
    id: uuid.UUID
    label: str


class MosOut(MosIn):
    online: bool = Field(description="service mos-gateway en marche")
    states: list[NcsState]
    folders: list[MosFolder]


def ncs_states(state: dict | None) -> list[NcsState]:
    import time
    if not mos_gateway.online(state):
        return []
    now = time.time()
    out = []
    for n in state["ncs"]:
        last = max((x for x in (n.get("in"), n.get("out")) if x), default=None)
        out.append(NcsState(id=n["id"], connected=n["open"] > 0, pending=n["pending"], last_seen_seconds=round(max(0.0, now - last), 1) if last else None,
                            error=n.get("error")))
    return out


def _out(db: Session, queue: TaskQueue) -> MosOut:
    state = mos_gateway.read_status(queue.r)
    rows = {str(i): (name, path) for i, name, path in db.execute(select(Folder.id, Folder.name, Folder.path))}
    label = lambda path: " / ".join(rows[p][0] for p in path.strip("/").split("/") if p in rows)  # noqa: E731
    folders = sorted((MosFolder(id=uuid.UUID(i), label=label(path)) for i, (_, path) in rows.items()), key=lambda f: f.label.casefold())
    cfg = mos.get_config(db)
    cfg["folder_ids"] = [f for f in cfg["folder_ids"] if f in rows]
    return MosOut(**cfg, online=mos_gateway.online(state), states=ncs_states(state), folders=folders)


@router.get("/settings/mos", response_model=MosOut)
def get_mos(db: Db, principal: Admin, queue: Annotated[TaskQueue, Depends(get_queue)]) -> MosOut:
    """Lien MOS avec la conduite de la rédaction."""
    return _out(db, queue)


@router.put("/settings/mos", response_model=MosOut)
def put_mos(body: MosIn, db: Db, principal: Admin, queue: Annotated[TaskQueue, Depends(get_queue)]) -> MosOut:
    """Enregistre les rédactions reliées par MOS ; la passerelle les prend en compte en quelques secondes."""
    def bad(field: str, msg: str) -> HTTPException:
        return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, [{"loc": ["body", field], "type": "value_error", "msg": msg}])
    names = [n.id.lower() for n in body.ncs]
    if len(set(names)) != len(names):
        raise bad("ncs", "deux rédactions portent le même identifiant")
    if body.enabled and not body.ncs:
        raise bad("ncs", "ajoutez au moins une rédaction")
    if (db.scalar(select(func.count()).select_from(Folder).where(Folder.id.in_(body.folder_ids))) or 0) != len(set(body.folder_ids)):
        raise bad("folder_ids", "dossier inconnu")
    value, row = body.model_dump(mode="json"), db.get(AppSetting, mos.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=mos.SETTING_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    # Passerelle arrêtée au moment de l'activation : la page Activité doit pouvoir le dire.
    state = mos_gateway.read_status(queue.r) or {"at": 0, "ncs": []}
    try:
        queue.r.set(mos_gateway.STATUS_KEY, json.dumps({**state, "enabled": body.enabled}))
    except Exception:  # noqa: S110 (Redis arrêté : la passerelle republie son état toute seule)
        pass
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=mos.SETTING_KEY, enabled=body.enabled)
    return _out(db, queue)
