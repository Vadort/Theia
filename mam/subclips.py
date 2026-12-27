"""Subclips : chaque extrait [IN, OUT[ d'une vidéo est aussi un média enfant (Asset.subclip_id) : fiche, ID, proxy, vignette
et métadonnées propres, cherchable. L'original n'est ni copié ni modifié : l'enfant désigne le fichier du parent, et tout ce
qui en lit le contenu se limite au segment (transcodeur, workflows, Send to).

Suppression : l'enfant supprimé emporte son segment ; le parent supprimé emporte ses enfants ; l'original n'est supprimé
qu'avec le parent (mam.storage_refs)."""
from __future__ import annotations

import logging

from sqlalchemy import and_, event, func, inspect, or_, select
from sqlalchemy.orm import Session

from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, Subclip

log = logging.getLogger("mam.subclips")
# Emplacement et état de l'original : l'enfant suit toujours son parent (nouvelle version, archivage, déplacement du fichier).
FOLLOWED = ("storage_key", "filename", "mime_type", "size_bytes", "archive", "restored_at", "missing_since", "file_version")


def clip_of(db: Session, asset: Asset | None) -> Subclip | None:
    """Segment d'un média enfant ; None pour un média ordinaire."""
    return db.get(Subclip, asset.subclip_id) if asset is not None and asset.subclip_id else None


def clip_range(db: Session, asset: Asset) -> tuple[float, float] | None:
    clip = clip_of(db, asset)
    return (float(clip.tc_in), float(clip.tc_out)) if clip else None


def children_of(db: Session, parent_id) -> list[Asset]:
    return list(db.scalars(select(Asset).join(Subclip, Subclip.id == Asset.subclip_id).where(Subclip.asset_id == parent_id)))


def _describe(child: Asset, parent: Asset, clip: Subclip) -> None:
    for name in FOLLOWED:
        setattr(child, name, getattr(parent, name))
    child.duration_seconds = round(clip.tc_out - clip.tc_in, 3)
    child.media_metadata = dict(parent.media_metadata) if parent.media_metadata else None


def create_child(db: Session, parent: Asset, clip: Subclip) -> Asset:
    """Média enfant d'un subclip déjà enregistré (flush fait), dans la transaction de l'appelant. Métadonnées recopiées du
    parent à la création, puis indépendantes. Proxy et vignette : à demander après validation (enqueue)."""
    child = Asset(title=clip.title, filename=parent.filename, mime_type=parent.mime_type, size_bytes=parent.size_bytes,
                  storage_key=parent.storage_key, folder_id=parent.folder_id, status=AssetStatus.INDEXED,
                  subclip_id=clip.id, origin_id=parent.id, fields=dict(parent.fields) if parent.fields else None,
                  custom_metadata=list(parent.custom_metadata) if parent.custom_metadata else None)
    _describe(child, parent, clip)
    db.add(child)
    db.flush()
    return child


def refresh_child(db: Session, parent: Asset, clip: Subclip) -> Asset:
    """Points du segment ou original changés : durée et fiche technique remises à jour (proxy et vignette à refaire)."""
    child = db.scalar(select(Asset).where(Asset.subclip_id == clip.id))
    if child is None:
        return create_child(db, parent, clip)
    _describe(child, parent, clip)
    return child


def refresh_all(db: Session, parent: Asset) -> None:
    """Parent (ré)indexé : fiche technique de ses enfants reprise. Nouvelle version du fichier : proxy, vignette et forme
    d'onde retirés de la base, la réconciliation les refait sur le nouvel original (mêmes clés, fichiers remplacés)."""
    if parent.subclip_id is not None:
        return
    db.flush()                                       # le parent d'abord (voir _follow_parent)
    for child in children_of(db, parent.id):
        clip = child.subclip
        stale = (child.media_metadata or {}) != (parent.media_metadata or {})
        _describe(child, parent, clip)
        if stale:
            for d in list(child.derivatives):
                db.delete(d)


def parent_proxy(db: Session, child: Asset) -> tuple[str, str | None]:
    """Proxy du média d'origine, dans lequel le proxy et la vignette d'un subclip sont découpés (bien plus léger que
    l'original) : (« ready », clé), (« pending », None) s'il va être produit, (« none », None) sinon : l'original est lu."""
    clip = db.get(Subclip, child.subclip_id)
    parent = db.get(Asset, clip.asset_id) if clip is not None else None
    if parent is None or parent.status is AssetStatus.FAILED:
        return "none", None
    d = db.scalar(select(Derivative).where(Derivative.asset_id == parent.id, Derivative.kind == DerivativeKind.PROXY))
    if d is None:                                    # tâche en file (la réconciliation la redemande si elle est perdue)
        return "pending", None
    if d.removed_at is not None or d.status is DerivativeStatus.FAILED:
        return "none", None
    return ("ready", d.storage_key) if d.status is DerivativeStatus.READY else ("pending", None)


def waits_for_parent():
    """Condition SQL : subclip dont le média d'origine n'a pas encore fini son proxy (rien n'est perdu, il attend)."""
    d, parent = Derivative.__table__.alias("parent_proxy"), Asset.__table__.alias("parent")
    unfinished = or_(d.c.id.is_(None), and_(d.c.removed_at.is_(None), d.c.status.in_((DerivativeStatus.PENDING, DerivativeStatus.PROCESSING))))
    return (select(1).select_from(Subclip.__table__.join(parent, parent.c.id == Subclip.asset_id)
                                  .outerjoin(d, and_(d.c.asset_id == parent.c.id, d.c.kind == DerivativeKind.PROXY)))
            .where(Subclip.id == Asset.subclip_id, parent.c.status != AssetStatus.FAILED, unfinished).correlate(Asset).exists())


def waiting_children(db: Session, parent: Asset) -> list:
    """Enfants sans proxy ou sans vignette, à demander quand le proxy du parent est prêt."""
    if parent.subclip_id is not None:
        return []
    done = select(Derivative.asset_id).where(Derivative.kind.in_((DerivativeKind.PROXY, DerivativeKind.THUMBNAIL)),
                                             Derivative.status == DerivativeStatus.READY).group_by(Derivative.asset_id).having(func.count() == 2)
    return list(db.scalars(select(Asset.id).join(Subclip, Subclip.id == Asset.subclip_id)
                           .where(Subclip.asset_id == parent.id, Asset.id.not_in(done)).order_by(Asset.created_at)))


def enqueue(queue, asset_ids) -> None:
    """Proxy et vignette des enfants (la forme d'onde suit le proxy), en tâches de fond : un subclip se lit déjà dans
    son média d'origine, et ils sont nombreux. Mêlés aux médias déposés, ils retardaient leur proxy de 2 h 30 (test de charge
    du 27/12/2026). File injoignable : la réconciliation les demandera."""
    for asset_id in asset_ids:
        for kind in ("thumbnail", "proxy"):
            try:
                queue.enqueue("derive", kind, str(asset_id), low=True)
            except Exception:
                log.warning("proxy ou vignette d'un subclip non demandés (file injoignable) : la réconciliation les relancera",
                            exc_info=True, extra={"event": "subclip_enqueue_failed", "asset_id": str(asset_id)})
                return


def backfill(db: Session, limit: int = 50) -> list:
    """Subclips créés avant les médias enfants : enfants ajoutés par petits lots (réconciliation). Renvoie leurs ids."""
    missing = db.execute(select(Subclip, Asset).join(Asset, Asset.id == Subclip.asset_id)
                         .where(Asset.status == AssetStatus.INDEXED, ~select(1).select_from(CHILD).where(CHILD.c.subclip_id == Subclip.id).exists())
                         .order_by(Subclip.created_at).limit(limit).with_for_update(of=Subclip, skip_locked=True)).all()
    ids = [create_child(db, parent, clip).id for clip, parent in missing]
    db.commit()
    return ids


CHILD = Asset.__table__.alias("child")


@event.listens_for(Session, "before_flush")
def _follow_parent(session: Session, _ctx, _instances) -> None:
    """L'original d'un parent change de place (version, archivage, restauration) ou le parent change de dossier : ses enfants
    suivent, dans la même transaction et quel que soit le code appelant. Un enfant déjà rangé ailleurs garde son dossier."""
    for child in [o for o in session.dirty if isinstance(o, Asset) and o.subclip_id is not None]:
        if inspect(child).attrs.title.history.has_changes():       # renommé depuis sa fiche : même titre dans la liste du parent
            with session.no_autoflush:
                clip = session.get(Subclip, child.subclip_id)
                if clip is not None and clip.title != child.title:
                    clip.title = child.title
    for parent in [o for o in session.dirty if isinstance(o, Asset) and o.subclip_id is None]:
        state = inspect(parent)
        changed = [n for n in FOLLOWED if state.attrs[n].history.has_changes()]
        moved = state.attrs.folder_id.history
        if not changed and not moved.has_changes():
            continue
        with session.no_autoflush:
            # Toujours le parent verrouillé avant ses enfants : dans l'ordre inverse, un déplacement et la fin d'une
            # indexation s'attendaient l'un l'autre (deadlock vu au test de charge).
            session.execute(select(Asset.id).where(Asset.id == parent.id).with_for_update())
            for child in children_of(session, parent.id):
                for name in changed:
                    setattr(child, name, getattr(parent, name))
                if moved.has_changes() and moved.deleted and child.folder_id == moved.deleted[0]:
                    child.folder_id = parent.folder_id


def own_files(asset: Asset) -> list[str]:
    """Fichiers propres à un enfant (jamais l'original, qui appartient au parent). Clés fixes ajoutées même sans ligne en
    base : après une nouvelle version du parent, les lignes sont retirées avant que les fichiers soient refaits (voir
    refresh_all), et une suppression à ce moment-là laissait ces fichiers orphelins."""
    from mam.transcoder.worker import SPECS, derivative_key
    keys = [d.storage_key for d in asset.derivatives if not d.uses_original] + [a.storage_key for a in asset.attachments]
    return list(dict.fromkeys(keys + [derivative_key(asset.id, kind) for kind in SPECS]))


def delete_child(db: Session, child: Asset) -> list[str]:
    """Retire un média enfant et son segment (transaction de l'appelant) ; renvoie ses fichiers, à supprimer du stockage
    objet après validation. Le parent et l'original ne sont pas touchés."""
    from mam.asset_files import release_files
    keys, clip_id = own_files(child), child.subclip_id
    release_files(db, child, network=False)
    db.delete(child)
    db.flush()
    clip = db.get(Subclip, clip_id)
    if clip is not None:
        db.delete(clip)
        db.flush()
    return keys


def delete_children(db: Session, parent: Asset) -> list[str]:
    """Avant la suppression d'un parent : tous ses enfants, quel que soit leur dossier."""
    return [key for child in children_of(db, parent.id) for key in delete_child(db, child)]
