"""Priorité d'un job (workflow, vignette, proxy, format pivot, envoi) : urgent, high, medium, ou aucune (null).

Un job plus prioritaire est pris avant ceux qui ATTENDENT ; il n'interrompt jamais un traitement en cours. En base : 0 (aucune)
à 3 (urgent), pour trier directement."""
from typing import Literal

from pydantic import BaseModel, Field

Priority = Literal["urgent", "high", "medium"]
LEVELS: dict[str | None, int] = {None: 0, "medium": 1, "high": 2, "urgent": 3}
NAMES = {level: name for name, level in LEVELS.items()}


class PriorityIn(BaseModel):
    priority: Priority | None = Field(description="urgent | high (élevée) | medium (moyenne) | null (aucune)")


def name_of(level: int | None) -> str | None:
    return NAMES.get(level or 0)
