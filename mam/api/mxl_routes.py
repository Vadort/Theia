"""MXL (bêta) : domaines sous la racine montée, domaine actif, flux et mesures en direct (administrateurs).

Le changement de domaine n'est jamais présenté comme fait tant que le service d'ingest ne l'a pas appliqué : l'API
enregistre la demande (app_settings « mxl »), l'ingest l'applique à sa boucle suivante (sans redémarrage) et publie
le domaine réellement utilisé (Redis, mam.ingest.mxl.STATE_KEY). Aucun écrit dans les domaines : la racine est
montée en lecture seule ; Theia ne crée ni ne modifie de domaine ou de flux."""
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_admin
from mam.api.ingest_routes import field_error, ingest_capabilities, service_online
from mam.auth import Principal
from mam.ingest import mxl
from mam.models import AppSetting
from mam.queue import TaskQueue, get_queue

router = APIRouter(prefix="/mxl", tags=["MXL (bêta)"])


class DomainOut(BaseModel):
    domain: str = Field(description="chemin relatif à la racine (« » : la racine elle-même)")
    label: str
    id: str | None = Field(description="identifiant du domain_def.json")
    description: str | None
    flows: int
    active_flows: int
    has_definition: bool


class ServiceOut(BaseModel):
    name: str
    role: str
    state: Literal["ok", "warning", "error", "unknown"]
    message: str


class MxlStatusOut(BaseModel):
    configured: bool
    root_state: str = Field(description="ok | absent | deleted | unreadable | not_configured")
    root_message: str | None
    requested: str = Field(description="domaine demandé (enregistré)")
    previous: str | None = Field(description="domaine précédent (retour arrière)")
    applied: str | None = Field(description="domaine réellement utilisé par le service d'ingest (null : inconnu)")
    status: Literal["applied", "pending", "failed", "unknown", "not_configured"] = Field(
        description="applied : le service d'ingest utilise le domaine demandé ; pending : pas encore ; failed : refusé "
                    "par le service d'ingest (raison dans apply_error) ; unknown : service d'ingest injoignable")
    apply_error: str | None
    requested_at: str | None
    applied_at: str | None
    services: list[ServiceOut]
    domains: list[DomainOut]


class FlowOut(BaseModel):
    id: str
    label: str
    kind: str
    media_type: str | None
    active: bool
    rate: str | None
    width: int | None = None
    height: int | None = None
    channels: int | None = None
    error: str | None = None
    live: dict | None = Field(None, description="mesures en direct (mxl-info du SDK, publiées par le service d'ingest) : "
                                                "index de tête, latence, dernière écriture…")


class FlowsOut(BaseModel):
    domain: str
    readable: bool
    error: str | None
    flows: list[FlowOut]
    live_at: str | None = Field(description="date des mesures en direct (null : indisponibles)")


class DomainIn(BaseModel):
    domain: str = Field("", max_length=130, description="chemin relatif à la racine MXL (« » : la racine)")


def _state(q: TaskQueue) -> dict | None:
    try:
        raw = q.r.get(mxl.STATE_KEY)
        return json.loads(raw) if raw else None
    except (redis.RedisError, ValueError):
        return None


def _status(db: Session, q: TaskQueue) -> MxlStatusOut:
    base = mxl.root()
    rstate, rmsg = mxl.root_state(base)
    req = mxl.requested(db)
    if not base:
        return MxlStatusOut(configured=False, root_state=rstate, root_message=rmsg, requested=req["domain"],
                            previous=req["previous"], applied=None, status="not_configured", apply_error=None,
                            requested_at=req["requested_at"], applied_at=None, services=[], domains=[])
    online = service_online(q)
    st = _state(q) if online else None
    if st is None:
        status_, applied = "unknown", None
    elif st.get("domain") == req["domain"] and st.get("requested_at") == req["requested_at"]:
        status_ = "applied" if st.get("status") == "applied" else "failed"
        applied = st.get("domain") if status_ == "applied" else None
    else:
        status_, applied = "pending", (st.get("domain") if st.get("status") == "applied" else None)
    cap = ingest_capabilities(q).get("mxl") or {}
    services = [
        ServiceOut(name="api", role="découverte des domaines et des flux (lecture seule)",
                   state="ok" if rstate == "ok" else "error", message="racine lisible" if rstate == "ok" else (rmsg or rstate)),
        ServiceOut(name="ingest", role="enregistrement des flux du domaine actif",
                   state="unknown" if not online else ("error" if status_ == "failed" else
                                                       ("ok" if status_ == "applied" and cap.get("available") else "warning")),
                   message=("service d'ingest injoignable : changement de domaine non confirmé" if not online else
                            st.get("error") if status_ == "failed" else
                            "changement en cours d'application" if status_ == "pending" else
                            "domaine appliqué ; enregistrement possible" if cap.get("available") else
                            f"domaine appliqué ; enregistrement indisponible : {cap.get('reason') or 'SDK absent'}")),
    ]
    return MxlStatusOut(configured=True, root_state=rstate, root_message=rmsg, requested=req["domain"],
                        previous=req["previous"], applied=applied, status=status_,
                        apply_error=st.get("error") if st and status_ == "failed" else None,
                        requested_at=req["requested_at"], applied_at=st.get("at") if st else None, services=services,
                        domains=[DomainOut(**{k: v for k, v in d.items() if k != "path"}) for d in mxl.list_domains()])


@router.get("", response_model=MxlStatusOut)
def get_mxl(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
            _: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Racine, domaines, domaine demandé et domaine réellement appliqué par le service d'ingest, état des services."""
    return _status(db, q)


@router.get("/flows", response_model=FlowsOut)
def get_flows(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
              _: Annotated[Principal, Depends(require_admin)],
              domain: Annotated[str | None, Query(max_length=130, description="domaine (relatif) ; défaut : domaine demandé")] = None) -> FlowsOut:
    """Flux d'un domaine (définition NMOS, actif ou non) et, pour le domaine appliqué, mesures en direct."""
    rel = mxl.requested(db)["domain"] if domain is None else domain.strip().strip("/")   # « / » : la racine
    try:
        path = mxl.domain_path(rel)
    except ValueError as exc:
        return FlowsOut(domain=rel, readable=False, error=str(exc), flows=[], live_at=None)
    found = mxl.discover(path)
    live, live_at = {}, None
    try:
        raw = q.r.get(mxl.FLOWINFO_KEY)
        info = json.loads(raw) if raw else None
    except (redis.RedisError, ValueError):
        info = None
    if info and info.get("path") == path:
        live, live_at = info.get("flows") or {}, info.get("at")
    return FlowsOut(domain=rel, readable=found["readable"], error=found["error"], live_at=live_at,
                    flows=[FlowOut(**f, live=live.get(f["id"])) for f in found["flows"]])


def _change(db: Session, q: TaskQueue, admin: Principal, rel: str, action: str) -> MxlStatusOut:
    if not mxl.root():
        raise HTTPException(status.HTTP_409_CONFLICT, "MXL non configuré sur ce serveur")
    rel = (rel or "").strip().strip("/")
    try:
        mxl.domain_path(rel)
    except ValueError as exc:
        raise field_error(["domain"], str(exc)) from exc
    current = mxl.requested(db)
    if rel == current["domain"]:
        return _status(db, q)                    # déjà demandé : rien à faire
    value = {"domain": rel, "previous": current["domain"], "requested_by": str(admin.user.id),
             "requested_at": datetime.now(UTC).isoformat()}
    row = db.get(AppSetting, mxl.SETTINGS_KEY)
    if row is None:
        db.add(AppSetting(key=mxl.SETTINGS_KEY, value=value, updated_by=admin.user.id))
    else:
        row.value, row.updated_by = value, admin.user.id
    db.commit()
    audit_event(db, action, user_id=str(admin.user.id), target_type="mxl_domain", target_id=(rel or "racine")[:64],
                before=current["domain"] or "racine", after=rel or "racine")
    return _status(db, q)


@router.put("/domain", response_model=MxlStatusOut)
def change_domain(body: DomainIn, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                  admin: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Change le domaine actif (validé : sous la racine, existant, lisible). Statut « pending » jusqu'à ce que le
    service d'ingest l'applique (quelques secondes, sans redémarrage). Les enregistrements en cours gardent leur domaine."""
    return _change(db, q, admin, body.domain, "mxl_domain_change_requested")


@router.post("/domain/revert", response_model=MxlStatusOut)
def revert_domain(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                  admin: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Revient au domaine précédent (409 s'il n'y en a pas)."""
    prev = mxl.requested(db)["previous"]
    if prev is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "aucun domaine précédent")
    return _change(db, q, admin, prev, "mxl_domain_reverted")
