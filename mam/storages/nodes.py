"""État des stockages SMB/NFS par nœud (Docker Swarm à plusieurs nœuds), écrit par le service de montage de chaque
nœud (`storage_node_states`). Un seul nœud : aucune ligne secondaire, règles inchangées."""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.models import Storage, StorageNodeState

# Un service de montage réécrit l'état de chaque stockage activé à chaque passage (STORAGE_POLL_SECONDS) : au-delà,
# l'état de ce nœud est inconnu (service arrêté, nœud éteint ou injoignable).
NODE_STALE_SECONDS = 180
ACCESS_WHY = {"ro": "lecture seule constatée", "wo": "écriture sans lecture constatée", "none": "ni lecture ni écriture constatées"}


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def is_fresh(row: StorageNodeState, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    seen = _aware(row.updated_at)
    return seen is not None and now - seen <= timedelta(seconds=NODE_STALE_SECONDS)


def states_by_storage(db: Session, storage_ids: list[uuid.UUID] | None = None) -> dict[uuid.UUID, list[StorageNodeState]]:
    q = select(StorageNodeState).order_by(StorageNodeState.primary.desc(), StorageNodeState.node)
    if storage_ids is not None:
        q = q.where(StorageNodeState.storage_id.in_(storage_ids))
    out: dict[uuid.UUID, list[StorageNodeState]] = {}
    for row in db.scalars(q):
        out.setdefault(row.storage_id, []).append(row)
    return out


def media_problem(rows: list[StorageNodeState], now: datetime | None = None) -> str | None:
    """Ingest vers ce stockage : il écrit depuis le nœud de l'ingest (rôle « ingest » ; ancien Swarm à deux nœuds :
    « media » seul). Hors nœud principal (déjà contrôlé par l'état global), ce nœud doit répondre et avoir la lecture ET
    l'écriture constatées. Les autres nœuds FFmpeg ne font que lire : ils ne bloquent pas un ingest."""
    roles = [set((r.role or "").split(",")) for r in rows]
    wanted = "ingest" if any("ingest" in x for x in roles) else "media"
    for row, role in zip(rows, roles):
        if row.primary or wanted not in role:
            continue
        if not is_fresh(row, now):
            return f"service de montage du nœud {row.node} sans nouvelles : droits non confirmés sur ce nœud"
        if row.state != "mounted":
            return f"non monté sur le nœud {row.node} ({row.state_message or row.state})"
        if row.access != "rw":
            return f"{ACCESS_WHY.get(row.access or '', 'droits non confirmés')} sur le nœud {row.node}"
    return None


def storage_media_problem(db: Session, storage: Storage) -> str | None:
    return media_problem(states_by_storage(db, [storage.id]).get(storage.id, []))
