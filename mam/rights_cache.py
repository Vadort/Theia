"""Cache des droits par dossier (folder_rights_map) : résultats dans Valkey/Redis, partagés par tous les processus,
plus une copie en mémoire par processus.

Calculer les droits d'un compte sur chaque dossier coûte de plus en plus cher avec le nombre de dossiers (mesuré :
12 ms à 500 dossiers, 36 ms à 2 000) ; la recherche, les listes et l'arborescence le refaisaient à chaque appel.

Validité : numéro de version dans PostgreSQL (table rights_version, une ligne). Toute écriture dans une table qui
détermine les droits (dossiers, droits directs, droits de groupe, groupes, membres, comptes) l'incrémente DANS LA
MÊME TRANSACTION, juste avant sa validation : le changement et la nouvelle version deviennent visibles ensemble,
sans fenêtre où d'anciens droits seraient servis. La détection se fait sur la connexion à la base, pour toute
instruction INSERT / UPDATE / DELETE sur ces tables, quel que soit le code qui l'envoie (ORM, suppression en masse,
synchronisation LDAP, CLI) : un chemin d'écriture oublié ne peut pas laisser un droit retiré en cache.

Chaque résultat porte la version lue AVANT les droits : calculé pendant un changement, il porte l'ancienne version,
qu'aucune lecture n'accepte plus.

Mémoire de Valkey bornée : UNE entrée par compte (`mam:rights:{compte}`, la version est dans la valeur), réécrite à
chaque recalcul, et jamais d'entrée plus grosse que MAX_VALUE_BYTES. Une clé par version (première conception)
accumulait des entrées mortes à chaque changement : 1 259 dossiers créés en 40 min ont rempli les 256 Mo de Valkey
(politique noeviction), ce qui bloquait aussi les files de tâches (test de charge du 2026-12-19). Valkey ne fait que stocker : injoignable, le calcul est refait (la
copie en mémoire, liée elle aussi à la version de PostgreSQL, reste sûre). Seules les sessions utilisent le cache :
un token d'API a ses propres limites (dossier racine, permissions) et garde le calcul direct.
"""
import json
import logging
import re
import threading
import time
import uuid

import redis
from sqlalchemy import Engine, event, select, update
from sqlalchemy.orm import Session

log = logging.getLogger("mam.rights_cache")

TTL_SECONDS = 900
MAX_VALUE_BYTES = 1 << 20     # au-delà (dizaines de milliers de dossiers) : copie en mémoire seulement
MEMO_MAX_USERS = 2048
RETRY_AFTER_SECONDS = 30          # Valkey injoignable : ignoré pendant ce délai (pas d'attente à chaque appel)
RIGHTS_TABLES = frozenset({"folders", "folder_grants", "group_folder_grants", "groups", "group_members", "users"})
_USER_RIGHTS_COLUMNS = re.compile(r"\b(is_admin|is_active)\b", re.IGNORECASE)
_WRITE = re.compile(r"^\s*(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+[\"`]?(\w+)", re.IGNORECASE)

_client: redis.Redis | None = None
_client_set = False
_down_until = 0.0
_memo: dict[uuid.UUID, tuple[int, dict]] = {}
_lock = threading.Lock()


def set_client(client: redis.Redis | None) -> None:
    """Client à utiliser (tests : fakeredis ; None : pas de stockage partagé). Vide aussi la copie en mémoire."""
    global _client, _client_set, _down_until
    _client, _client_set, _down_until = client, True, 0.0
    _memo.clear()


def _get_client() -> redis.Redis | None:
    global _client, _client_set
    if time.monotonic() < _down_until:
        return None
    if not _client_set:
        from mam.config import get_settings
        # Délais courts : le cache ne doit jamais ralentir une requête plus que le calcul qu'il remplace.
        _client = redis.Redis.from_url(get_settings().redis_url, decode_responses=True,
                                       socket_connect_timeout=0.5, socket_timeout=0.5)
        _client_set = True
    return _client


def _unavailable(exc: Exception) -> None:
    global _down_until
    _down_until = time.monotonic() + RETRY_AFTER_SECONDS
    log.warning("cache des droits : Valkey injoignable, calcul direct pendant %s s (%s)", RETRY_AFTER_SECONDS, exc,
                extra={"event": "rights_cache_unavailable", "action_required": False})


def current_version(db: Session) -> int | None:
    """Version des droits (PostgreSQL, migration 0037), ou None sans ligne de version (calcul direct)."""
    from mam.models import RightsVersion
    return db.scalar(select(RightsVersion.version).where(RightsVersion.id == 1))


def _key(user_id: uuid.UUID) -> str:
    return f"mam:rights:{user_id}"


def _encode(version: int, rights_map: dict) -> str:
    sets: list[list[str]] = []
    index: dict[frozenset, int] = {}
    entries = {}
    for folder_id, rights in rights_map.items():
        if rights not in index:
            index[rights] = len(sets)
            sets.append(sorted(r.value for r in rights))
        entries[str(folder_id)] = index[rights]
    return json.dumps({"v": version, "s": sets, "f": entries}, separators=(",", ":"))


def _decode(raw: str, version: int) -> dict | None:
    """Droits de la valeur si elle porte cette version, sinon None (entrée d'une autre version : recalcul)."""
    from mam.permissions import Right
    data = json.loads(raw)
    if data.get("v") != version:
        return None
    sets = [frozenset(Right(v) for v in values) for values in data["s"]]
    return {uuid.UUID(folder_id): sets[i] for folder_id, i in data["f"].items()}


def get(user_id: uuid.UUID, version: int) -> dict | None:
    """Droits en cache de ce compte pour cette version (copie modifiable), sinon None."""
    hit = _memo.get(user_id)
    if hit is not None and hit[0] == version:
        return dict(hit[1])
    client = _get_client()
    if client is None:
        return None
    try:
        raw = client.get(_key(user_id))
    except redis.RedisError as exc:
        _unavailable(exc)
        return None
    rights_map = _decode(raw, version) if raw is not None else None
    if rights_map is None:
        return None
    _remember(user_id, version, rights_map)
    return dict(rights_map)


def put(user_id: uuid.UUID, version: int, rights_map: dict) -> None:
    _remember(user_id, version, dict(rights_map))
    client = _get_client()
    if client is None:
        return
    value = _encode(version, rights_map)
    if len(value) > MAX_VALUE_BYTES:
        return
    try:
        client.set(_key(user_id), value, ex=TTL_SECONDS)
    except redis.RedisError as exc:
        _unavailable(exc)


def _remember(user_id: uuid.UUID, version: int, rights_map: dict) -> None:
    with _lock:
        if len(_memo) >= MEMO_MAX_USERS and user_id not in _memo:
            _memo.clear()
        _memo[user_id] = (version, rights_map)


# --- Nouvelle version à chaque changement, dans la transaction qui le valide ------------------------------------

@event.listens_for(Engine, "before_cursor_execute")
def _track_writes(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
    match = _WRITE.match(statement)
    if not match or (table := match.group(1).lower()) not in RIGHTS_TABLES:
        return
    # Comptes : seuls is_admin et is_active changent des droits (pas la date de connexion, écrite à chaque login).
    if table == "users" and statement.lstrip()[:6].upper() == "UPDATE" \
            and not _USER_RIGHTS_COLUMNS.search(re.split(r"\bWHERE\b", statement, maxsplit=1, flags=re.I)[0]):
        return
    conn.info["rights_changed"] = True


@event.listens_for(Engine, "commit")
@event.listens_for(Engine, "rollback")
def _clear(conn):
    conn.info.pop("rights_changed", None)


@event.listens_for(Session, "before_commit")
def _bump_version(session: Session) -> None:
    from mam.models import RightsVersion
    session.flush()                      # écritures en attente : envoyées maintenant pour être détectées
    conn = session.connection()
    if conn.info.pop("rights_changed", False):
        session.execute(update(RightsVersion).where(RightsVersion.id == 1).values(version=RightsVersion.version + 1))
