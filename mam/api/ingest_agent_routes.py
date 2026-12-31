"""Postes d'ingest (/ingest/agents) : l'agent (ingest-agent/) s'annonce et dit ce qu'il fait ; les administrateurs voient les postes et peuvent
couper leur connexion. Chaque changement est inscrit au journal d'audit, donc aussi dans les logs."""
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, client_ip, get_db, require_admin, require_scope
from mam.auth import Principal, as_utc, utcnow
from mam.models import ApiToken, IngestAgent, User

router = APIRouter(prefix="/ingest/agents", tags=["ingest"])
Db = Annotated[Session, Depends(get_db)]
Admin = Annotated[Principal, Depends(require_admin)]
OFFLINE_AFTER = timedelta(seconds=90)          # trois annonces manquées
MAX_PER_USER = 50

# Étape d'un déchargement → événement du journal. « sending » : la copie est vérifiée, l'envoi commence.
EVENTS = {"copying": "ingest_offload_started", "copied": "ingest_offload_copied", "sending": "ingest_offload_copied", "sent": "ingest_offload_sent",
          "failed": "ingest_offload_failed", "cancelled": "ingest_offload_cancelled"}


class OffloadIn(BaseModel):
    id: int = Field(ge=1, description="numéro du déchargement sur le poste")
    name: str = Field(max_length=120)
    kind: str | None = Field(None, max_length=64, description="type de carte")
    state: Literal["copying", "copied", "sending", "sent", "failed", "cancelled"]
    files: int = Field(ge=0)
    size: int = Field(ge=0, description="taille de la carte, en octets")
    clips: int = Field(0, ge=0, description="clips choisis pour Theia")
    clips_sent: int = Field(0, ge=0)
    percent: int = Field(0, ge=0, le=100, description="avancement de la copie ou de l'envoi en cours")
    error: str | None = Field(None, max_length=500)


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="nom du poste")
    platform: str = Field(max_length=100, description="système du poste")
    version: str = Field(max_length=32, description="version de l'agent")
    offloads: list[OffloadIn] = Field(default_factory=list, max_length=10, description="déchargements en cours, puis les derniers")


class AgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    platform: str
    version: str
    ip: str | None
    username: str
    state: Literal["online", "offline", "killed"]
    offloads: list[OffloadIn]
    last_seen_at: datetime
    killed_at: datetime | None
    created_at: datetime


def _out(row: IngestAgent, username: str) -> AgentOut:
    state = "killed" if row.killed_at else "online" if utcnow() - as_utc(row.last_seen_at) < OFFLINE_AFTER else "offline"
    return AgentOut(id=row.id, name=row.name, platform=row.platform, version=row.version, ip=row.ip, username=username, state=state,
                    offloads=row.offloads, last_seen_at=as_utc(row.last_seen_at), killed_at=as_utc(row.killed_at) if row.killed_at else None,
                    created_at=as_utc(row.created_at))


@router.put("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def announce(agent_id: uuid.UUID, body: AgentIn, request: Request, principal: Annotated[Principal, Depends(require_scope("upload"))], db: Db) -> Response:
    """Annonce de l'agent, toutes les 30 secondes et à chaque changement : poste, version, déchargements. L'identifiant est choisi par l'agent.
    409 : il appartient à un autre compte, l'agent doit en choisir un nouveau."""
    if not principal.is_token:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "token d'API de l'agent requis")
    row, now, news = db.get(IngestAgent, agent_id), utcnow(), []
    if row is not None and row.user_id != principal.user.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "ce poste est lié à un autre compte")
    offloads = [o.model_dump() for o in body.offloads]
    if row is None:
        if db.scalar(select(func.count()).select_from(IngestAgent).where(IngestAgent.user_id == principal.user.id)) >= MAX_PER_USER:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "trop de postes d'ingest pour ce compte")
        row = IngestAgent(id=agent_id, user_id=principal.user.id)
        db.add(row)
        news.append(("ingest_agent_added", {}))
    else:
        if row.killed_at and row.token_id != principal.token.id:       # reconnecté avec un nouvel accès ; une annonce partie avant la coupure ne compte pas
            row.killed_at = None
            news.append(("ingest_agent_connected", {}))
        elif not row.killed_at and now - as_utc(row.last_seen_at) >= OFFLINE_AFTER:
            news.append(("ingest_agent_connected", {}))
        before = {o["id"]: o["state"] for o in row.offloads}
        for o in reversed(offloads):
            event = EVENTS[o["state"]]
            if EVENTS.get(before.get(o["id"])) != event:
                news.append((event, {k: o[k] for k in ("name", "kind", "files", "size", "clips", "clips_sent", "error") if o[k] is not None}))
    if not row.killed_at:
        row.token_id = principal.token.id
    row.name, row.platform, row.version, row.ip = body.name.strip() or "poste", body.platform, body.version, client_ip(request)[:64]
    row.offloads, row.last_seen_at = offloads, now
    try:
        db.commit()
    except IntegrityError:                     # deux premières annonces à la fois : la suivante passera
        db.rollback()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    who = {"agent": row.name, "platform": row.platform, "version": row.version, "ip": row.ip}
    for action, details in news:
        audit_event(db, action, user_id=str(principal.user.id), token_id=str(principal.token.id), target_type="ingest_agent", target_id=str(agent_id),
                    **who, **({"offload": details.pop("name"), **details} if details else {}))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("", response_model=list[AgentOut])
def list_agents(principal: Admin, db: Db) -> list[AgentOut]:
    """Postes où l'agent d'ingest est installé : compte, version, dernière annonce, déchargements."""
    rows = db.execute(select(IngestAgent, User.username).join(User, User.id == IngestAgent.user_id).order_by(IngestAgent.name, IngestAgent.created_at))
    return [_out(row, username) for row, username in rows]


def _cut(db: Session, agent_id: uuid.UUID) -> IngestAgent:
    row = db.get(IngestAgent, agent_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "poste d'ingest introuvable")
    token = db.get(ApiToken, row.token_id) if row.token_id else None
    if token is not None and token.revoked_at is None:
        token.revoked_at = utcnow()
    return row


@router.post("/{agent_id}/kill", response_model=AgentOut)
def kill(agent_id: uuid.UUID, principal: Admin, db: Db) -> AgentOut:
    """Coupe la connexion d'un poste : son token est révoqué, l'envoi en cours s'arrête au morceau suivant. Les copies sur ses disques ne sont pas
    touchées. Pour revenir, il faut s'y reconnecter avec un compte Theia."""
    row = _cut(db, agent_id)
    first = row.killed_at is None
    row.killed_at = row.killed_at or utcnow()
    db.commit()
    if first:
        audit_event(db, "ingest_agent_killed", user_id=str(principal.user.id), target_type="ingest_agent", target_id=str(row.id), agent=row.name)
    return _out(row, db.get(User, row.user_id).username)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def forget(agent_id: uuid.UUID, principal: Admin, db: Db) -> Response:
    """Retire un poste de la liste et révoque son token."""
    row = _cut(db, agent_id)
    name = row.name
    db.delete(row)
    db.commit()
    audit_event(db, "ingest_agent_removed", user_id=str(principal.user.id), target_type="ingest_agent", target_id=str(agent_id), agent=name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
