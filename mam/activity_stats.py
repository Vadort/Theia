"""Statistiques d'activité : heures ingérées, livrées et stockées, par mois et par service (dossier de premier niveau).

Le service workflow recopie toutes les 10 minutes les médias indexés et les livraisons terminées dans `activity_events`, et relève
une fois par jour ce qui est stocké (`storage_days`). Premier passage : tout l'historique encore présent en base.
Ingéré : médias déposés ou enregistrés, pas ceux qu'un workflow a tirés d'un autre média, ni les subclips."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.models import ActivityEvent, Asset, AssetStatus, Folder, SendJob, StorageDay, WorkflowMediaJob

log = logging.getLogger("mam.activity")
LOCK_KEY = "mam:activity:lock"
INTERVAL = 600
BATCH = 1000
DELIVERED = ("send", "delivery")
NO_FOLDER_LABEL = "Sans dossier"


def local_zone(db: Session) -> ZoneInfo:
    """Fuseau de l'installation : celui des sauvegardes de la base (Paramètres)."""
    from mam.dbbackup import get_config
    return ZoneInfo(get_config(db)["timezone"])


def _roots(db: Session) -> dict:
    """{dossier : (identifiant, nom) de son dossier de premier niveau}."""
    rows = db.execute(select(Folder.id, Folder.name, Folder.path)).all()
    names = {str(i): n for i, n, _ in rows}
    out = {}
    for fid, name, path in rows:
        root = path.strip("/").split("/")[0]
        out[fid] = (root, names.get(root, name))
    return out


def _missing(kind: str, ref):
    return ~select(ActivityEvent.ref_id).where(ActivityEvent.kind == kind, ActivityEvent.ref_id == ref).exists()


def _clip(start, end, full) -> float:
    return max(0.0, (end - start) if start is not None and end is not None else (full or 0.0))


def _new(db: Session, kind: str) -> list[tuple]:
    """(identifiant, date, dossier, secondes, octets) pas encore recopiés."""
    if kind == "ingest":
        return db.execute(select(Asset.id, Asset.created_at, Asset.folder_id, func.coalesce(Asset.duration_seconds, 0.0), Asset.size_bytes)
                          .where(Asset.status == AssetStatus.INDEXED, Asset.subclip_id.is_(None), Asset.origin_id.is_(None), _missing(kind, Asset.id))
                          .limit(BATCH)).all()
    if kind == "send":
        rows = db.execute(select(SendJob, Asset.folder_id, Asset.duration_seconds).join(Asset, Asset.id == SendJob.asset_id)
                          .where(SendJob.status == "done", _missing(kind, SendJob.id)).limit(BATCH)).all()
        return [(j.id, j.finished_at or j.updated_at, f, _clip(j.clip_in, j.clip_out, (j.source_file or {}).get("duration") or d), j.bytes_total or 0)
                for j, f, d in rows]
    rows = db.execute(select(WorkflowMediaJob, Asset.folder_id, Asset.duration_seconds).join(Asset, Asset.id == WorkflowMediaJob.asset_id, isouter=True)
                      .where(WorkflowMediaJob.kind == "deliver", WorkflowMediaJob.status == "done", _missing(kind, WorkflowMediaJob.id)).limit(BATCH)).all()
    return [(j.id, j.finished_at or j.created_at, f, d or 0.0, (j.result or {}).get("size") or 0) for j, f, d in rows]


def collect(db: Session, now: datetime | None = None) -> int:
    """Recopie ce qui est nouveau, et relève le stock du jour si ce n'est pas fait. Renvoie le nombre de lignes ajoutées."""
    now = now or datetime.now(timezone.utc)
    zone, roots, added = local_zone(db), _roots(db), 0
    for kind in ("ingest", *DELIVERED):
        while rows := _new(db, kind):
            for ref, at, folder, seconds, size in rows:
                at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
                root = roots.get(folder)
                db.add(ActivityEvent(kind=kind, ref_id=ref, at=at, month=at.astimezone(zone).strftime("%Y-%m"), folder_id=folder,
                                     folder=root[1] if root else NO_FOLDER_LABEL, seconds=float(seconds or 0), bytes=int(size or 0)))
            db.commit()
            added += len(rows)
    return added + _stock(db, now.astimezone(zone).date(), roots)


def _stock(db: Session, day: date, roots: dict) -> int:
    if db.scalar(select(StorageDay.day).where(StorageDay.day == day).limit(1)):
        return 0
    # Copies virtuelles et subclips : même fichier, compté une fois.
    totals: dict[str, list] = {}
    for folder, n, seconds, size in db.execute(
            select(Asset.folder_id, func.count(), func.sum(func.coalesce(Asset.duration_seconds, 0.0)), func.sum(Asset.size_bytes))
            .where(and_(Asset.subclip_id.is_(None), Asset.origin_id.is_(None) | ~Asset.storage_key.in_(
                select(Asset.storage_key).group_by(Asset.storage_key).having(func.count() > 1)))).group_by(Asset.folder_id)):
        t = totals.setdefault(roots[folder][1] if folder in roots else NO_FOLDER_LABEL, [0, 0.0, 0])
        t[0], t[1], t[2] = t[0] + n, t[1] + float(seconds or 0), t[2] + int(size or 0)
    for name, (n, seconds, size) in totals.items():
        db.add(StorageDay(day=day, folder=name, assets=n, seconds=seconds, bytes=size))
    try:
        db.commit()
    except IntegrityError:                       # relevé au même instant par une autre instance
        db.rollback()
        return 0
    return len(totals)


def months_back(last: date, count: int) -> list[str]:
    y, m = last.year, last.month
    out = []
    for _ in range(count):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def report(db: Session, months: int = 12, today: date | None = None) -> dict:
    """{months, folders, rows: [{month, folder, ingested, delivered, stored}]} ; chaque valeur : {count, seconds, bytes}."""
    today = today or datetime.now(local_zone(db)).date()
    wanted = months_back(today, months)
    rows: dict[tuple, dict] = {}

    def cell(month: str, folder: str) -> dict:
        return rows.setdefault((month, folder), {"month": month, "folder": folder, **{k: {"count": 0, "seconds": 0.0, "bytes": 0}
                                                                                   for k in ("ingested", "delivered", "stored")}})
    for month, folder, kind, n, seconds, size in db.execute(
            select(ActivityEvent.month, ActivityEvent.folder, ActivityEvent.kind, func.count(), func.sum(ActivityEvent.seconds), func.sum(ActivityEvent.bytes))
            .where(ActivityEvent.month >= wanted[0]).group_by(ActivityEvent.month, ActivityEvent.folder, ActivityEvent.kind)):
        c = cell(month, folder)["ingested" if kind == "ingest" else "delivered"]
        c["count"], c["seconds"], c["bytes"] = c["count"] + n, c["seconds"] + float(seconds or 0), c["bytes"] + int(size or 0)
    first = date(int(wanted[0][:4]), int(wanted[0][5:]), 1)
    last_day: dict[str, date] = {}
    days = db.scalars(select(StorageDay.day).where(StorageDay.day >= first).distinct()).all()
    for d in days:                               # stock d'un mois : son dernier relevé
        key = d.strftime("%Y-%m")
        last_day[key] = max(last_day.get(key, d), d)
    for s in db.scalars(select(StorageDay).where(StorageDay.day.in_(last_day.values()))):
        cell(s.day.strftime("%Y-%m"), s.folder)["stored"] = {"count": s.assets, "seconds": s.seconds, "bytes": s.bytes}
    out = [r for k, r in sorted(rows.items()) if k[0] in wanted]
    return {"months": wanted, "folders": sorted({r["folder"] for r in out}), "rows": out, "stock_since": min(days).isoformat() if days else None}


def run_forever(session, redis, stop, interval: int = INTERVAL) -> None:
    """Fil du service workflow ; un verrou Redis évite deux passages en même temps."""
    while not stop.is_set():
        try:
            if redis.set(LOCK_KEY, "1", nx=True, ex=max(1, interval - 30)):
                with session() as db:
                    collect(db)
        except Exception:
            log.exception("statistiques d'activité : relevé impossible (nouvel essai au prochain passage)", extra={"event": "activity_stats_error"})
        stop.wait(interval)
