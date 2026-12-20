"""Recherches enregistrées de la bibliothèque : critères nommés, personnels ou partagés avec tous les comptes.

Chacun voit ses recherches et celles partagées ; le résultat d'une recherche partagée reste limité aux médias que
la personne peut lire (les critères ne donnent aucun droit). Modification et suppression : l'auteur, ou un
administrateur. Une recherche utilisée comme déclencheur par un workflow ne peut pas être supprimée (409) : le
workflow ne se déclencherait plus sans que personne le voie."""
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, get_session_principal
from mam.auth import Principal
from mam.models import SavedSearch, User, Workflow
from mam.search.saved import SavedSearchInvalid, clean_params

router = APIRouter(tags=["assets"])


class SavedSearchIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    shared: bool = False
    params: dict = Field(description="critères de la bibliothèque : q, type, status, folder, tag, programme, author, "
                                     "location, shot_from, shot_to, field (« clé=valeur »)")


class SavedSearchPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    shared: bool | None = None
    params: dict | None = None


class SavedSearchOut(BaseModel):
    id: uuid.UUID
    name: str
    shared: bool
    params: dict
    owner: str | None = Field(description="adresse de l'auteur")
    mine: bool = Field(description="recherche de la personne connectée (modifiable)")
    used_by: list[str] = Field(default_factory=list, description="workflows déclenchés par cette recherche")
    updated_at: datetime | None


def _used_by(db: Session, search_id: uuid.UUID) -> list[str]:
    return [w.name for w in db.scalars(select(Workflow).order_by(Workflow.name))
            if (w.trigger or {}).get("brick") == "search.match"
            and ((w.trigger or {}).get("params") or {}).get("saved_search_id") == str(search_id)]


def _out(db: Session, s: SavedSearch, principal: Principal) -> SavedSearchOut:
    owner = db.get(User, s.owner_id)
    return SavedSearchOut(id=s.id, name=s.name, shared=s.shared, params=s.params, owner=owner.email if owner else None,
                          mine=s.owner_id == principal.user.id, used_by=_used_by(db, s.id), updated_at=s.updated_at)


def visible_searches(db: Session, principal: Principal):
    return select(SavedSearch).where(or_(SavedSearch.owner_id == principal.user.id, SavedSearch.shared.is_(True)))


def _invalid(exc: Exception) -> HTTPException:
    return HTTPException(422, [{"loc": ["body", "params"], "type": "value_error", "msg": str(exc)}])


def _editable(db: Session, principal: Principal, search_id: uuid.UUID) -> SavedSearch:
    s = db.scalar(visible_searches(db, principal).where(SavedSearch.id == search_id))
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recherche enregistrée introuvable")
    if s.owner_id != principal.user.id and not principal.user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "seul l'auteur (ou un administrateur) modifie cette recherche")
    return s


def _conflict() -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, "vous avez déjà une recherche enregistrée de ce nom")


@router.get("/saved-searches", response_model=list[SavedSearchOut])
def list_saved_searches(db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(get_session_principal)]) -> list[SavedSearchOut]:
    """Recherches enregistrées visibles : les siennes, puis celles partagées par d'autres (ordre alphabétique)."""
    items = db.scalars(visible_searches(db, principal).order_by(SavedSearch.name))
    out = [_out(db, s, principal) for s in items]
    return sorted(out, key=lambda o: (not o.mine, o.name.lower()))


@router.post("/saved-searches", response_model=SavedSearchOut, status_code=status.HTTP_201_CREATED)
def create_saved_search(body: SavedSearchIn, db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(get_session_principal)]) -> SavedSearchOut:
    """Enregistre les critères de la bibliothèque sous un nom (unique pour son auteur)."""
    try:
        params = clean_params(body.params)
    except SavedSearchInvalid as exc:
        raise _invalid(exc) from None
    s = SavedSearch(owner_id=principal.user.id, name=body.name.strip(), shared=body.shared, params=params)
    db.add(s)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _conflict() from None
    audit_event(db, "saved_search_created", user_id=str(principal.user.id), target_type="saved_search",
                target_id=str(s.id), shared=s.shared)
    return _out(db, s, principal)


@router.patch("/saved-searches/{search_id}", response_model=SavedSearchOut)
def update_saved_search(search_id: uuid.UUID, body: SavedSearchPatch, db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(get_session_principal)]) -> SavedSearchOut:
    """Renomme, partage ou remplace les critères (auteur ou administrateur). Les workflows qui l'utilisent suivent
    les nouveaux critères à leur prochaine évaluation."""
    s = _editable(db, principal, search_id)
    if body.params is not None:
        try:
            s.params = clean_params(body.params)
        except SavedSearchInvalid as exc:
            raise _invalid(exc) from None
    if body.name is not None:
        s.name = body.name.strip()
    if body.shared is not None:
        s.shared = body.shared
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _conflict() from None
    audit_event(db, "saved_search_updated", user_id=str(principal.user.id), target_type="saved_search", target_id=str(s.id))
    return _out(db, s, principal)


@router.delete("/saved-searches/{search_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_saved_search(search_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(get_session_principal)]) -> Response:
    """Supprime une recherche enregistrée (auteur ou administrateur) ; refusé (409) si un workflow l’utilise."""
    s = _editable(db, principal, search_id)
    used = _used_by(db, s.id)
    if used:
        raise HTTPException(status.HTTP_409_CONFLICT, f"utilisée comme déclencheur par : {', '.join(used)}")
    db.delete(s)
    db.commit()
    audit_event(db, "saved_search_deleted", user_id=str(principal.user.id), target_type="saved_search", target_id=str(search_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
