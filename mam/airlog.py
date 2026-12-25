"""Journal de diffusion (« as-run ») du playout : quand chaque média est passé à l'antenne, et combien de fois.

Aucun format n'est commun à tous les playouts. Theia lit un tableau (CSV, tabulations ou points-virgules) ou un XML dont les
colonnes portent un nom courant (ALIASES), complété au besoin par la correspondance de Paramètres → Journal de diffusion.
Un média est reconnu par son ID court, puis par le nom du fichier envoyé (« Send to »), puis par son propre nom de fichier.
Relire un journal, ou un journal qui grossit, n'ajoute que les nouveaux passages."""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam.models import AirEvent, AppSetting, Asset, SendJob, Storage

log = logging.getLogger("mam.airlog")
SETTING_KEY, STATE_KEY = "airlog", "airlog_state"
DEFAULTS = {"enabled": False, "storage_id": None, "path": "", "channel": "Antenne", "timezone": "Europe/Paris", "columns": {}}
EXTENSIONS = {"csv", "txt", "tsv", "log", "xml", "asrun"}
MAX_BYTES = 32 * 1024 * 1024
MAX_ROWS = 200_000
MAX_FILES = 2000
POLL_SECONDS = 60
ALIASES = {
    "date": ("date", "airdate", "broadcastdate", "jour", "datediffusion"),
    "start": ("start", "starttime", "actualstart", "actualstarttime", "actualtime", "time", "airtime", "ontime", "heure", "heuredebut", "debut", "startdatetime"),
    "end": ("end", "endtime", "actualend", "actualendtime", "stop", "stoptime", "offtime", "heurefin", "fin"),
    "duration": ("duration", "actualduration", "dur", "length", "duree", "dureereelle"),
    "house_id": ("houseid", "housenumber", "id", "mediaid", "clipid", "materialid", "assetid", "file", "filename", "clip", "clipname", "media", "fichier", "identifiant"),
    "title": ("title", "name", "description", "eventtitle", "titre", "nom", "programme", "slug"),
    "channel": ("channel", "service", "station", "chaine", "antenne"),
    "status": ("status", "state", "result", "etat", "statut"),
}
FAILED = re.compile(r"fail|error|err\b|missing|not.?aired|skip|cancel|absent|echec|échec|erreur|non.?diffus|annul", re.I)
PARTIAL = re.compile(r"partial|abort|stopped|truncat|interrupt|cut|partiel|interromp|coup", re.I)


class AirlogError(ValueError):
    """Journal illisible : message montré tel quel."""


def _norm(name: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFD", str(name or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def _seconds(text: str, fps: float = 25.0) -> float | None:
    """« HH:MM:SS », « HH:MM:SS:II », « HH:MM:SS.mmm » ou un nombre de secondes."""
    text = (text or "").strip()
    if re.fullmatch(r"\d+([.,]\d+)?", text):
        return float(text.replace(",", "."))
    m = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2})(?:([:;.,])(\d{1,6}))?", text)
    if not m:
        return None
    base = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
    if m[5]:
        base += int(m[5]) / fps if m[4] in ":;" else float(f"0.{m[5]}")
    return base


def _day(text: str):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d", "%Y%m%d", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _moment(day_text: str, time_text: str, zone: ZoneInfo, fallback):
    """Instant de début. Une heure ≥ 24 (journée de diffusion) tombe le lendemain."""
    time_text = (time_text or "").strip()
    m = re.fullmatch(r"(\S+?)[T ](\d{1,2}:\d{2}:\d{2}(?:[:;.,]\d+)?)\s*(Z|[+-]\d{2}:?\d{2})?", time_text)
    if m and _day(m[1]):
        day, clock, offset = _day(m[1]), _seconds(m[2]), m[3]
        if offset:
            raw = "+0000" if offset == "Z" else offset.replace(":", "")
            tz = datetime.strptime(raw, "%z").tzinfo
            return datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(seconds=clock)
    else:
        day, clock = _day(day_text) or fallback, _seconds(time_text)
    if day is None or clock is None or ":" not in time_text:
        return None
    return (datetime(day.year, day.month, day.day) + timedelta(seconds=clock)).replace(tzinfo=zone)


def _table(text: str) -> list[dict]:
    lines = [x for x in text.splitlines() if x.strip()]
    if not lines:
        return []
    known = {a for names in ALIASES.values() for a in names}
    # Certains playouts écrivent quelques lignes de titre avant l'en-tête : on cherche la ligne aux colonnes reconnues.
    for i, line in enumerate(lines[:20]):
        for sep in ("\t", ";", ",", "|"):
            cells = [c.strip().strip("#") for c in next(csv.reader([line], delimiter=sep))]
            if len(cells) >= 2 and sum(_norm(c) in known for c in cells) >= 2:
                rows = csv.reader(io.StringIO("\n".join(lines[i + 1:])), delimiter=sep)
                return [dict(zip(cells, r)) for r, _ in zip(rows, range(MAX_ROWS)) if any(x.strip() for x in r)]
    raise AirlogError("colonnes non reconnues : indiquez-les dans Paramètres → Journal de diffusion")


def _xml(text: str) -> list[dict]:
    """Éléments répétés d'un XML : leurs sous-éléments et attributs servent de colonnes."""
    import xml.etree.ElementTree as ET
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise AirlogError("XML refusé : il contient une définition de type (DOCTYPE)")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise AirlogError(f"XML illisible : {exc}") from None
    known, out = {a for names in ALIASES.values() for a in names}, []
    for el in root.iter():
        row = {k.rsplit("}", 1)[-1]: v for k, v in el.attrib.items()}
        row.update({c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el if len(c) == 0})
        if sum(_norm(k) in known for k in row) >= 3:
            out.append(row)
            if len(out) >= MAX_ROWS:
                break
    if not out:
        raise AirlogError("aucun passage reconnu dans ce XML")
    return out


def parse(data: bytes, name: str, cfg: dict) -> tuple[list[dict], int]:
    """(passages, lignes ignorées) d'un journal."""
    try:
        zone = ZoneInfo(cfg.get("timezone") or DEFAULTS["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        raise AirlogError("fuseau horaire inconnu") from None
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    text = text.replace("\0", "").strip()
    rows = _xml(text) if text.startswith("<") else _table(text) if not cfg.get("columns") else _mapped_table(text, cfg["columns"])
    mapped = {_norm(v): k for k, v in (cfg.get("columns") or {}).items() if v}
    m = re.search(r"(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})", name)          # date dans le nom du fichier : « asrun_2026-12-25.csv »
    fallback = _day("-".join(m.groups())) if m else None
    out, skipped, previous, shift = [], 0, None, 0
    for row in rows:
        got: dict[str, str] = {}
        for column, value in row.items():
            key = _norm(column)
            field = mapped.get(key) or next((f for f, names in ALIASES.items() if key in names and f not in mapped.values()), None)
            if field and value and field not in got:
                got[field] = str(value).strip()
        start = _moment(got.get("date", ""), got.get("start", ""), zone, fallback)
        if start is None or not (got.get("house_id") or got.get("title")):
            skipped += 1
            continue
        if not _day(got.get("date", "")) and "-" not in got.get("start", "") and "/" not in got.get("start", ""):
            # Journal d'une journée, sans date par ligne : après minuit, l'heure recule → lendemain.
            if previous and previous - (start + timedelta(days=shift)) > timedelta(hours=12):
                shift += 1
            start += timedelta(days=shift)
            previous = start
        duration = _seconds(got.get("duration", ""))
        if duration is None and got.get("end") and (end := _moment(got.get("date", ""), got["end"], zone, fallback)):
            duration = (end - start).total_seconds() % 86400
        state = got.get("status", "")
        out.append({"channel": (got.get("channel") or cfg.get("channel") or "Antenne")[:100], "house_id": got.get("house_id", "")[:255] or None,
                    "title": got.get("title", "")[:255] or None, "started_at": start.astimezone(timezone.utc), "duration": duration,
                    "status": "failed" if FAILED.search(state) else "partial" if PARTIAL.search(state) else "aired"})
    if skipped and not out:
        raise AirlogError("aucun passage daté dans ce journal : il faut une date (colonne, ou nom du fichier comme asrun_2026-12-25.csv), une heure et un identifiant ou un titre")
    return out, skipped


def _mapped_table(text: str, columns: dict) -> list[dict]:
    wanted = {_norm(v) for v in columns.values() if v}
    lines = [x for x in text.splitlines() if x.strip()]
    for i, line in enumerate(lines[:20]):
        for sep in ("\t", ";", ",", "|"):
            cells = [c.strip().strip("#") for c in next(csv.reader([line], delimiter=sep))]
            if len(cells) >= 2 and wanted <= {_norm(c) for c in cells}:
                rows = csv.reader(io.StringIO("\n".join(lines[i + 1:])), delimiter=sep)
                return [dict(zip(cells, r)) for r, _ in zip(rows, range(MAX_ROWS)) if any(x.strip() for x in r)]
    raise AirlogError("les colonnes indiquées dans Paramètres → Journal de diffusion sont absentes de ce journal")


def _key(e: dict) -> str:
    raw = "|".join((e["channel"], e["started_at"].isoformat(timespec="seconds"), e["house_id"] or "", e["title"] or ""))
    return hashlib.sha256(raw.encode()).hexdigest()


def find_asset(db: Session, house_id: str | None) -> uuid.UUID | None:
    """Média d'un identifiant de playout. Ambigu (plusieurs médias de ce nom) : aucun, plutôt qu'un faux."""
    base = re.split(r"[\\/]", (house_id or "").strip())[-1]
    if not base:
        return None
    stem = os.path.splitext(base)[0]
    if re.fullmatch(r"[A-Za-z0-9]{6}", stem) and (found := db.scalar(select(Asset.id).where(Asset.code == stem.upper()))):
        return found

    def same(column):
        low = base.lower()
        exact = func.lower(column) == low
        escaped = stem.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return exact if base != stem else exact | func.lower(column).like(f"{escaped}.%", escape="\\")
    for query in (select(SendJob.asset_id).where(SendJob.status == "done", same(SendJob.filename)),
                  select(Asset.id).where(same(Asset.filename), Asset.subclip_id.is_(None))):
        found = db.scalars(query.distinct().limit(2)).all()
        if found:
            return found[0] if len(found) == 1 else None
    return None


def import_log(db: Session, data: bytes, name: str, cfg: dict) -> dict:
    """Enregistre les nouveaux passages d'un journal : {read, added, matched, skipped}."""
    events, skipped = parse(data, name, cfg)
    unique = {_key(e): e for e in events}
    known: dict[str, AirEvent] = {}
    keys = list(unique)
    for i in range(0, len(keys), 500):
        known.update({r.key: r for r in db.scalars(select(AirEvent).where(AirEvent.key.in_(keys[i:i + 500])))})
    cache: dict[str, uuid.UUID | None] = {}
    added = matched = 0
    for key, e in unique.items():
        ref = e["house_id"] or ""
        if ref not in cache and (key not in known or known[key].asset_id is None):
            cache[ref] = find_asset(db, ref)
        if row := known.get(key):                    # déjà lu : média arrivé depuis, durée ou état corrigés
            row.asset_id, row.duration, row.status = row.asset_id or cache.get(ref), e["duration"], e["status"]
            continue
        db.add(AirEvent(key=key, asset_id=cache[ref], source=name[:400], **e))
        added += 1
        matched += cache[ref] is not None
    db.commit()
    return {"read": len(events), "added": added, "matched": matched, "skipped": skipped}


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def get_state(db: Session) -> dict:
    row = db.get(AppSetting, STATE_KEY)
    return dict((row.value or {}) if row else {})


class AirlogWatcher:
    """Lit les journaux déposés par le playout dans un dossier d'un stockage SMB/NFS (fil du service transcoder, qui a les
    montages). Rien n'y est écrit ni supprimé."""

    def __init__(self, session, mount_root: str, require_mount: bool = True):
        self.session, self.root, self.require_mount = session, mount_root, require_mount

    def poll(self) -> int:
        from mam.storages.files import is_mounted, mount_dir, resolve
        from mam.workflows.triggers import list_files
        with self.session() as db:
            cfg, state = get_config(db), get_state(db)
            if not cfg["enabled"] or not cfg["storage_id"]:
                return 0
            storage = db.get(Storage, uuid.UUID(cfg["storage_id"]))
            if storage is None or not storage.enabled:
                return self._note(db, state, error="stockage du journal absent ou désactivé")
            sid, seen = storage.id, dict(state.get("files") or {})
            db.commit()
            base = mount_dir(self.root, sid)
            if not is_mounted(self.root, sid, self.require_mount) or not os.path.isdir(os.path.join(base, cfg["path"])):
                return self._note(db, state, error="dossier du journal introuvable : stockage non monté ou dossier absent")
            files = list_files(base, cfg["path"], False, EXTENSIONS, MAX_FILES)
            added = 0                                         # journal illisible : [taille, date, raison], montrée tant qu'il est là
            for rel, (size, mtime) in sorted(files.items(), key=lambda x: x[1][1]):
                mark = [size, round(mtime, 3)]
                if (seen.get(rel) or [])[:2] == mark:
                    continue
                if size > MAX_BYTES:
                    seen[rel] = [*mark, f"{rel} : journal trop gros ({MAX_BYTES // 1024 ** 2} Mo au plus)"]
                    continue
                try:
                    with open(resolve(self.root, sid, rel, self.require_mount), "rb") as f:
                        added += import_log(db, f.read(MAX_BYTES), rel, cfg)["added"]
                except AirlogError as exc:
                    mark.append(f"{rel} : {exc}")
                except OSError as exc:                        # taille -1 : réessayé au prochain passage
                    mark = [-1, 0, f"{rel} : lecture impossible ({exc.strerror or exc})"]
                seen[rel] = mark
            kept = {k: v for k, v in seen.items() if k in files}
            self._note(db, state, error=next((v[2] for v in kept.values() if len(v) > 2), None), files=kept, added=added)
            return added

    @staticmethod
    def _note(db: Session, state: dict, error: str | None = None, files: dict | None = None, added: int = 0) -> int:
        new = {**state, "error": error, "files": files if files is not None else state.get("files") or {}}
        if added:
            new["last_added"], new["last_at"] = added, datetime.now(timezone.utc).isoformat(timespec="seconds")
        if new != state:
            row = db.get(AppSetting, STATE_KEY)
            if row is None:
                db.add(AppSetting(key=STATE_KEY, value=new))
            else:
                row.value = new
            db.commit()
        return 0

    def run_forever(self, stop, interval: float = POLL_SECONDS) -> None:
        while not stop.is_set():
            try:
                self.poll()
            except Exception:
                log.exception("journal de diffusion : lecture impossible (nouvel essai)", extra={"event": "airlog_error"})
            stop.wait(interval)
