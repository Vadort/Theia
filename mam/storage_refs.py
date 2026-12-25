"""Fichiers partagés entre assets : une copie virtuelle (brique de workflow « Copie virtuelle ») désigne le même
fichier original que sa source. Avant de supprimer un fichier, vérifier qu'aucun asset, version ni dérivé ne le
désigne encore — à appeler APRÈS la suppression des lignes en base (flush), dans la même transaction."""
from sqlalchemy import select
from sqlalchemy.orm import Session


def still_used(db: Session, keys) -> set[str]:
    """Clés encore désignées par un asset, une version, un dérivé ou un envoi « Send to » pas encore terminé."""
    from mam.models import Asset, AssetVersion, Derivative, SendJob
    keys = [k for k in set(keys) if k]
    if not keys:
        return set()
    used: set[str] = set()
    if any(k.startswith("workflow/") for k in keys):
        sending = db.scalars(select(SendJob.source_file).where(SendJob.status.in_(("pending", "processing")), SendJob.source_file.is_not(None)))
        used.update({(f or {}).get("key") for f in sending} & set(keys))
    for i in range(0, len(keys), 500):
        part = keys[i:i + 500]
        used.update(db.scalars(select(Asset.storage_key).where(Asset.storage_key.in_(part))))
        used.update(db.scalars(select(AssetVersion.storage_key).where(AssetVersion.storage_key.in_(part))))
        used.update(db.scalars(select(Derivative.storage_key).where(Derivative.storage_key.in_(part))))
    return used


def removable(db: Session, keys) -> list[str]:
    """Clés à supprimer réellement : celles que plus rien ne désigne (ordre conservé, sans doublon)."""
    used = still_used(db, keys)
    out, seen = [], set()
    for k in keys:
        if k and k not in used and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def shared_by_others(db: Session, asset) -> bool:
    """Une copie virtuelle ou une version désigne-t-elle le même original ? (Les subclips de ce média suivent leur parent :
    ils ne comptent pas.)"""
    from mam.models import Asset, AssetVersion, Subclip
    own = select(Subclip.id).where(Subclip.asset_id == asset.id)
    return db.scalar(select(Asset.id).where(Asset.storage_key == asset.storage_key, Asset.id != asset.id,
                                            Asset.subclip_id.is_(None) | Asset.subclip_id.not_in(own)).limit(1)) is not None \
        or db.scalar(select(AssetVersion.id).where(AssetVersion.storage_key == asset.storage_key).limit(1)) is not None


def archived_reason(asset) -> str | None:
    """Original retiré de Theia par la brique « Archiver » (archive distante) : raison lisible, sinon None."""
    a = getattr(asset, "archive", None) or {}
    if a.get("kind") != "remote":
        return None
    return (f"original archivé sur « {a.get('target')} » ({a.get('path')}) : restaurez-le d'abord "
            "(bouton « Restaurer » de sa fiche, ou brique « Restaurer »)")
