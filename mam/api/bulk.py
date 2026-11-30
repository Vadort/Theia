"""Opérations groupées (suppression de plusieurs médias ou comptes) : chaque élément est traité par la même fonction
que l'opération seule (droits, garde-fous, audit), indépendamment des autres ; la réponse détaille les réussites et,
pour chaque échec, le code HTTP et la raison."""
import logging
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

log = logging.getLogger("mam.api.bulk")
MAX_ITEMS = 200


class BulkIdsIn(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_ITEMS, description="identifiants (200 au plus, doublons ignorés)")


class BulkFailure(BaseModel):
    id: uuid.UUID
    status: int = Field(description="code HTTP qu'aurait renvoyé l'opération seule (403, 404, 409…)")
    detail: str


class BulkResultOut(BaseModel):
    requested: int
    succeeded: list[uuid.UUID]
    failed: list[BulkFailure] = Field(description="éléments non traités, avec la raison ; vide si tout a réussi")


def run_bulk(db: Session, ids: list[uuid.UUID], one) -> BulkResultOut:
    """Applique `one(id)` à chaque élément, indépendamment : un échec n'annule pas les autres et est rapporté."""
    ids = list(dict.fromkeys(ids))
    done, failed = [], []
    for item in ids:
        try:
            one(item)
            done.append(item)
        except HTTPException as exc:
            db.rollback()
            failed.append(BulkFailure(id=item, status=exc.status_code, detail=str(exc.detail)))
        except Exception:
            db.rollback()
            log.exception("échec inattendu d'une opération groupée", extra={"event": "bulk_item_failed", "item_id": str(item)})
            failed.append(BulkFailure(id=item, status=500, detail="erreur interne : voir les logs de l'API"))
    return BulkResultOut(requested=len(ids), succeeded=done, failed=failed)
