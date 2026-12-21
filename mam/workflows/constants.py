"""Variables globales des workflows (Paramètres → Variables) : valeurs fixes réutilisables dans toutes les briques,
sous la forme {const.<nom>} (client, chemin de livraison, adresse d'un service…). Modifier une valeur s'applique aux
exécutions suivantes, sans retoucher les workflows. Pas de secret ici : les valeurs sont lisibles par les gestionnaires
des workflows et visibles dans l'historique des exécutions (mots de passe et jetons : hôtes d'API, destinations)."""
import re

from sqlalchemy.orm import Session

SETTING_KEY = "workflow_constants"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_CONSTANTS = 200
MAX_VALUE = 2000


def get_constants(db: Session) -> list[dict]:
    """[{name, value, description}], dans l'ordre enregistré."""
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTING_KEY)
    return list(((row.value or {}) if row else {}).get("items") or [])


def constant_values(db: Session) -> dict[str, str]:
    return {c["name"]: c.get("value") or "" for c in get_constants(db)}


def used_constants(texts) -> set[str]:
    """Noms {const.<nom>} employés dans des textes."""
    from mam.workflows.bricks import PLACEHOLDER_RE
    return {name.split(".", 1)[1] for text in texts for name in PLACEHOLDER_RE.findall(text or "")
            if name.startswith("const.") and name.count(".") == 1}
