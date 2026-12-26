"""Paramètres → Connexions → « HTTPS » : imposer HTTPS (défaut), ou accepter aussi HTTP, sans redéployer.

Traefik (production, deploy/swarm/stack.prod.yml) relit GET /internal/traefik toutes les 5 secondes. HTTPS imposé : réponse
vide, la redirection de secours de traefik-dynamic.yml envoie tout le port 80 vers HTTPS. HTTPS non imposé : une route de plus sert
Theia sur le port 80. HTTPS continue de répondre dans les deux cas : personne ne peut s'enfermer dehors. API injoignable : Traefik
garde la dernière réponse, ou la redirection s'il vient de démarrer."""
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_admin
from mam.auth import Principal
from mam.config import get_settings
from mam.models import AppSetting

SETTING_KEY = "https"
settings_router = APIRouter(prefix="/settings", tags=["settings"])
internal_router = APIRouter(prefix="/internal", include_in_schema=False)


class HttpsIn(BaseModel):
    required: bool = Field(description="true : HTTP est redirigé vers HTTPS ; false : Theia répond aussi en HTTP")


class HttpsOut(HttpsIn):
    available: bool = Field(description="HTTPS installé (Traefik) ; false : Theia est servi en HTTP direct, réglage sans objet")
    host: str | None = Field(None, description="nom public de Theia")


def is_required(db: Session) -> bool:
    row = db.get(AppSetting, SETTING_KEY)
    return ((row.value or {}) if row else {}).get("required") is not False


def _out(db: Session) -> HttpsOut:
    s = get_settings()
    available = bool(s.https_router_rule)
    return HttpsOut(required=available and is_required(db), available=available,
                    host=urlsplit(s.public_url).hostname if available else None)


@settings_router.get("/https", response_model=HttpsOut)
def get_https(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_admin)]) -> HttpsOut:
    """HTTPS imposé, ou HTTP accepté aussi."""
    return _out(db)


@settings_router.put("/https", response_model=HttpsOut)
def put_https(body: HttpsIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> HttpsOut:
    """Impose HTTPS ou accepte aussi HTTP ; pris en compte par Traefik en quelques secondes."""
    if not get_settings().https_router_rule:
        raise HTTPException(status.HTTP_409_CONFLICT, "HTTPS n'est pas installé : relancer scripts/install.sh --https NOM sur le serveur")
    row = db.get(AppSetting, SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTING_KEY, **body.model_dump())
    return _out(db)


@internal_router.get("/traefik")
def traefik_config(request: Request, db: Annotated[Session, Depends(get_db)]) -> dict:
    """Configuration lue par Traefik sur le réseau interne ; introuvable de l'extérieur (requête passée par le proxy)."""
    rule = get_settings().https_router_rule
    if not rule or "x-forwarded-host" in request.headers:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if is_required(db):
        return {}
    return {"http": {"routers": {"mam-http": {"rule": rule, "entryPoints": ["web"], "service": "mam@swarm", "priority": 1000}}}}
