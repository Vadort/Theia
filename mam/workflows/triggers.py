"""Déclencheurs « Webhook » et « Watch folder » des workflows.

**Webhook** (`webhook.receive`) : un système extérieur appelle `POST /workflow-triggers/<workflow>/webhook?sig=…`.
- Adresse secrète : signée par MAM_SECRET_KEY, propre au workflow et à une clé tirée au hasard (« Nouvelle adresse »
  la change : l'ancienne ne marche plus). Signature HMAC-SHA256 du corps en plus, facultative (secret partagé,
  en-tête `X-Theia-Signature: sha256=<hex>`).
- Corps JSON, 64 Kio au plus : ses champs deviennent des variables (`{var.webhook.<clé>}`). Asset facultatif :
  `asset_id` ou `asset_code` dans le corps (lisible par le propriétaire du workflow) ; sans asset, refusé (422) si le
  workflow contient des briques qui agissent sur un média.
- En-tête `Idempotency-Key` : un même appel rejoué ne lance qu'une exécution. Au plus `per_minute` appels par minute.

**Watch folder** (`folder.watch`) : un dossier d'un stockage SMB ou NFS (déclaré dans Theia, monté par le service de
montage) est surveillé par le service transcoder (nœud media, qui a les montages) :
- toutes les `interval_seconds` (30 s au moins), fichiers listés (sous-dossiers compris si demandé, fichiers cachés et
  temporaires ignorés, extensions filtrées) ; un fichier est pris quand sa taille et sa date n'ont pas changé depuis
  `stable_seconds` (copie terminée) ;
- puis importé : copié dans le stockage objet de Theia (asset dans le dossier choisi), ou déposé sur un stockage
  SMB/NFS en lecture et écriture (asset indexé en place, dans le dossier de ce stockage) ; l'asset est indexé, et le
  workflow lancé sur lui (variables `{var.watch.path}`, `name`, `size`, `storage`) ;
- le fichier d'origine reste en place (par défaut) ou est supprimé après l'import (stockage surveillé en écriture) ;
- un fichier déjà importé n'est jamais relancé, sauf s'il change (taille ou date) ;
- fichier XML ou JSON du même nom livré à côté (`sidecar`) : ses données remplissent les métadonnées de l'asset à sa
  création (mam.workflows.watch_sidecar) ; il n'est pas importé comme média ;
- **aucune interférence avec l'indexation du stockage** : le dossier surveillé est exclu des scans et du watch folder
  du stockage (comme les dossiers des ingests), un fichier n'est donc jamais pris deux fois.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import stat as stat_mod
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import ASSET_CODE_RE, Asset, AssetStatus, Folder, Storage, Workflow, WorkflowRun, WorkflowStep, WorkflowWatchFile
from mam.permissions import Right, effective_rights
from mam.workflows import watch_sidecar
from mam.workflows.bricks import TRIGGERS, Brick, BrickError, BrickInvalid, Param, _folder

log = logging.getLogger("mam.workflows.triggers")

WEBHOOK_MAX_BYTES = 64 * 1024
WEBHOOK_PER_MINUTE_MAX = 600
WATCH_MIN_INTERVAL = 30
WATCH_MAX_FILES = 10000                 # fichiers listés au plus par passage et par workflow
WATCH_IMPORTS_PER_PASS = 5              # imports au plus par passage et par workflow (les autres au passage suivant)
WATCH_MAX_ATTEMPTS = 3
WATCH_IMPORTING_STALE = timedelta(hours=1)
WATCH_TMP_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", "~")
WATCH_TARGETS = {"object": "Dans Theia (stockage objet)", "storage": "Sur un stockage SMB/NFS en écriture"}
WATCH_SOURCE = {"keep": "Laissé en place", "delete": "Supprimé après l'import (stockage en écriture)"}
WATCH_PLACES = {"storage": "Un stockage SMB/NFS", "remote": "Un serveur SFTP, FTP ou S3 (Paramètres → Destinations)"}
CONFLICTS = {"rename": "Renommer (« nom (2) »)", "fail": "Échec (ne rien écraser)", "overwrite": "Remplacer"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


# --- Webhook --------------------------------------------------------------------------------------------------------

def webhook_signature(workflow_id: str, key: str) -> str:
    from mam.workflows.events import _secret
    return hmac.new(_secret(), f"trigger:{workflow_id}:{key}".encode(), hashlib.sha256).hexdigest()


def webhook_url(workflow: Workflow) -> str | None:
    """Adresse du déclencheur Webhook du workflow (None : autre déclencheur, ou clé secrète absente)."""
    from mam.config import get_settings
    trig = workflow.trigger or {}
    key = (trig.get("params") or {}).get("key")
    if trig.get("brick") != "webhook.receive" or not key:
        return None
    try:
        sig = webhook_signature(str(workflow.id), key)
    except BrickError:
        return None
    # « workflow » : nom lisible pour reconnaître l'adresse dans l'outil appelant (ignoré par le serveur)
    return f"{get_settings().public_url}/workflow-triggers/{workflow.id}/webhook?sig={sig}&workflow={workflow_slug(workflow.name)}"


def workflow_slug(name: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:60] or "workflow"


def check_webhook(workflow: Workflow, sig: str) -> bool:
    key = ((workflow.trigger or {}).get("params") or {}).get("key")
    if (workflow.trigger or {}).get("brick") != "webhook.receive" or not key:
        return False
    try:
        return hmac.compare_digest(webhook_signature(str(workflow.id), key).encode(), (sig or "").encode("utf-8", "replace"))
    except BrickError:
        return False


def check_body_signature(secret: str, body: bytes, header: str | None) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), (header or "").strip().lower().encode("utf-8", "replace"))


def _validate_webhook(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    key = str(params.get("key") or "")
    if params.get("regenerate") or not (16 <= len(key) <= 64 and key.isalnum()):
        key = secrets.token_hex(16)                       # nouvelle adresse : l'ancienne ne marche plus
    secret = str(params.get("secret") or "").strip()
    if secret and not 16 <= len(secret) <= 200:
        errors["secret"] = "16 à 200 caractères (ou vide : pas de signature du corps)"
    try:
        per_minute = int(params.get("per_minute") if params.get("per_minute") not in (None, "") else 60)
    except (TypeError, ValueError):
        per_minute = 0
    if not 1 <= per_minute <= WEBHOOK_PER_MINUTE_MAX:
        errors["per_minute"] = f"entre 1 et {WEBHOOK_PER_MINUTE_MAX} appels par minute"
    if errors:
        raise BrickInvalid(errors)
    return {"key": key, "secret": secret, "per_minute": per_minute}


def input_vars(db: Session, run: WorkflowRun, values: dict, now: datetime | None = None) -> None:
    """Variables d'entrée d'une exécution (déclencheur) : étape « Variable » déjà faite, lue par les briques suivantes
    (comme les variables transmises à un sous-workflow)."""
    now = now or utcnow()
    db.add(WorkflowStep(run_id=run.id, position=-1, node_id="_input", from_node_id=None, brick="var.set", params={},
                        status="succeeded", attempts=1, output={"vars": values, "message": "variables reçues"},
                        started_at=now, finished_at=now - timedelta(microseconds=1)))
    db.flush()


# --- Watch folder : réglages ----------------------------------------------------------------------------------------

def watch_source_storages(db: Session, principal: Principal) -> list[Storage]:
    """Stockages SMB/NFS surveillables : activés, hors playout, et droit de lecture sur leur dossier."""
    from mam.workflows.events import watch_storages
    return [s for s in watch_storages(db, principal) if not s.is_playout]


def _int(params: dict, key: str, default: int, lo: int, hi: int, errors: dict, message: str) -> int:
    try:
        value = int(params.get(key) if params.get(key) not in (None, "") else default)
    except (TypeError, ValueError):
        value = lo - 1
    if not lo <= value <= hi:
        errors[key] = message
    return value


def clean_extensions(text: str) -> list[str]:
    return sorted({e.strip().lstrip(".").lower() for e in str(text or "").replace(",", " ").split() if e.strip().lstrip(".")})


def _validate_watch(db: Session, principal: Principal, params: dict) -> dict:
    from mam.storages.spec import SpecError, validate_subdir
    from mam.workflows.media_bricks import copy_storages
    errors: dict = {}
    remote = (params.get("place") or "storage") == "remote"
    if (params.get("place") or "storage") not in WATCH_PLACES:
        errors["place"] = "choix inconnu"
    sources = {} if remote else {str(s.id): s for s in watch_source_storages(db, principal)}
    sid = "" if remote else str(params.get("storage_id") or "")
    target_id = str(params.get("target_id") or "") if remote else ""
    if remote:
        from mam.workflows.transfer import get_file_target
        if get_file_target(db, target_id) is None:
            errors["target_id"] = "choisissez un serveur (Paramètres → Destinations)"
    elif sid not in sources:
        errors["storage_id"] = "choisissez un stockage SMB/NFS que vous pouvez lire"
    path = ""
    try:
        path = validate_subdir(str(params.get("path") or "").strip().strip("/"), "path") if params.get("path") else ""
    except SpecError as exc:
        errors["path"] = str(exc)
    if not path and "path" not in errors:
        errors["path"] = "sous-dossier du serveur requis (ex. arrivees)" if remote else ("sous-dossier du stockage requis (il est retiré de l'indexation du stockage : la racine "
                          "n'est pas permise)")
    if path and sid in sources and "path" not in errors:
        from mam.dbbackup import backup_dirs, folders_overlap
        if any(folders_overlap(path, d) for d in backup_dirs(db, sid)):
            errors["path"] = "ce dossier contient les sauvegardes de la base de Theia : choisissez-en un autre"
    exts = clean_extensions(params.get("extensions") or "")
    if any(not e.isalnum() or len(e) > 10 for e in exts) or len(exts) > 30:
        errors["extensions"] = "extensions séparées par des espaces ou des virgules (ex. mxf mov mp4), 30 au plus"
    out = {"place": "remote" if remote else "storage", "target_id": target_id, "storage_id": sid, "path": path, "include_subfolders": bool(params.get("include_subfolders", True)),
           "extensions": " ".join(exts),
           "stable_seconds": _int(params, "stable_seconds", 30, 5, 3600, errors, "entre 5 et 3600 secondes"),
           "interval_seconds": _int(params, "interval_seconds", 60, WATCH_MIN_INTERVAL, 86400, errors,
                                    f"entre {WATCH_MIN_INTERVAL} secondes et 24 heures")}
    target = params.get("target") or "object"
    if target not in WATCH_TARGETS:
        errors["target"] = "choix inconnu"
        target = "object"
    out["target"] = target
    if target == "object":
        try:
            out["folder_id"] = str(_folder(db, principal, params.get("folder_id"), Right.UPLOAD).id)
        except ValueError as exc:
            errors["folder_id"] = str(exc)
    else:
        dest = str(params.get("dest_storage_id") or "")
        if dest not in {str(s.id) for s in copy_storages(db, principal)}:
            errors["dest_storage_id"] = "choisissez un stockage en lecture et écriture où vous avez le droit de dépôt"
        elif dest == sid and not remote:
            errors["dest_storage_id"] = "choisissez un autre stockage que celui surveillé"
        subdir = None
        try:
            subdir = validate_subdir(str(params.get("dest_subdir") or "").strip().strip("/"), "dest_subdir") \
                if params.get("dest_subdir") else None
        except SpecError as exc:
            errors["dest_subdir"] = str(exc)
        conflict = params.get("conflict") or "rename"
        if conflict not in CONFLICTS:
            errors["conflict"] = "choix inconnu"
        out.update(dest_storage_id=dest, dest_subdir=subdir, conflict=conflict)
    source = params.get("source") or "keep"
    if source not in WATCH_SOURCE:
        errors["source"] = "choix inconnu"
    elif source == "delete" and sid in sources and sources[sid].read_only:
        errors["source"] = "le stockage surveillé est en lecture seule : le fichier ne peut pas être supprimé"
    out["source"] = source
    mode = params.get("sidecar") or "none"
    if mode not in watch_sidecar.MODES:
        errors["sidecar"] = "choix inconnu"
        mode = "none"
    out["sidecar"] = mode
    if mode != "none":
        from mam.api.metadata_field_routes import definitions
        mapping = str(params.get("sidecar_mapping") or "")[:8000].strip()
        if mapping and (bad := watch_sidecar.check_mapping(mapping, definitions(db))):
            errors["sidecar_mapping"] = bad
        out["sidecar_mapping"] = mapping
        if mode == "auto":
            out["sidecar_wait"] = _int(params, "sidecar_wait", 60, 0, 86400, errors, "entre 0 seconde et 24 heures")
    if errors:
        raise BrickInvalid(errors)
    return out


def watch_dirs(db: Session, storage_id) -> set[str]:
    """Dossiers surveillés par des workflows sur ce stockage (actifs ou non) : exclus de l'indexation du stockage."""
    out = set()
    for trig in db.scalars(select(Workflow.trigger)):
        trig = trig or {}
        p = trig.get("params") or {}
        if trig.get("brick") == "folder.watch" and str(p.get("storage_id") or "") == str(storage_id) and p.get("path"):
            out.add(str(p["path"]).strip("/"))
    return {d for d in out if d}


# --- Watch folder : surveillance et import (service transcoder) -----------------------------------------------------

def _wanted(name: str, exts: set[str]) -> bool:
    if name.startswith((".", "#", "@", "~$")) or name.lower().endswith(WATCH_TMP_SUFFIXES):
        return False
    return not exts or os.path.splitext(name)[1].lstrip(".").lower() in exts


def list_files(base: str, path: str, recursive: bool, exts: set[str], limit: int = WATCH_MAX_FILES) -> dict[str, tuple[int, float]]:
    """{chemin relatif au stockage : (taille, date)} des fichiers ordinaires du dossier surveillé (liens symboliques,
    fichiers cachés et temporaires ignorés)."""
    root = os.path.join(base, path)
    out: dict[str, tuple[int, float]] = {}
    stack = [root]
    while stack and len(out) < limit:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith((".", "#", "@")):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if recursive:
                        stack.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False) or not _wanted(entry.name, exts):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            out[os.path.relpath(entry.path, base)] = (st.st_size, st.st_mtime)
            if len(out) >= limit:
                break
    return out


def remote_source_id(target_id: str) -> uuid.UUID:
    """Identifiant stable d'un serveur surveillé, à la place du stockage dans workflow_watch_files."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"theia-watch-target:{target_id}")


class RemoteSource:
    """Dossier d'un serveur SFTP, FTP ou S3 (Paramètres → Destinations). Chemins relatifs au dossier de base du serveur."""

    def __init__(self, target: dict):
        from mam.workflows import transfer
        self.transfer, self.t, self.base = transfer, target, transfer.remote_path(target, "")

    def full(self, rel: str) -> str:
        return self.transfer.remote_path(self.t, rel)

    def _rel(self, full: str) -> str:
        return full[len(self.base):].lstrip("/") if self.base and full.startswith(self.base) else full

    def files(self, path: str, recursive: bool, exts: set[str]) -> dict[str, tuple[int, float]]:
        with self.transfer.connect(self.t) as r:
            found = r.listing(self.full(path), recursive, WATCH_MAX_FILES)
        return {rel: v for full, v in found.items() if _wanted(os.path.basename(full), exts) and (rel := self._rel(full))}

    def read(self, rel: str, limit: int) -> bytes:
        import io
        out = io.BytesIO()
        with self.transfer.connect(self.t) as r:
            if r.size(self.full(rel)) >= limit:
                raise ValueError("fichier trop gros")
            r.get(self.full(rel), out)
        return out.getvalue()

    def fetch(self, rel: str, dst: str, size: int) -> None:
        with self.transfer.connect(self.t) as r, open(dst, "wb") as fh:
            if r.size(self.full(rel)) != size:
                raise _Changed
            if r.get(self.full(rel), fh) != size:
                raise _Changed

    def delete(self, rel: str, size: int) -> bool:
        with self.transfer.connect(self.t) as r:
            if r.size(self.full(rel)) != size:
                return False
            r.delete(self.full(rel))
        return True


class _Changed(Exception):
    """Fichier modifié depuis qu'il a été vu : nouvelle attente de stabilité."""


class WatchFolders:
    """Surveillance des dossiers des déclencheurs « Watch folder » (fil du service transcoder). `runner` : le
    MediaRunner du service (session, stockage objet avec lecture des montages, racine des montages, dépôt)."""

    def __init__(self, runner, clock=utcnow):
        self.runner = runner
        self.session = runner.session
        self.clock = clock
        self._last: dict[str, datetime] = {}
        self._down: dict[str, str] = {}                    # serveur illisible déjà signalé : une ligne par cause, pas une par passage
        # Fichiers d'accompagnement vus, par workflow : {chemin : (taille, date, vu ainsi depuis)}
        self._sidecars: dict[uuid.UUID, dict[str, tuple[int, float, datetime]]] = {}

    # Un seul service à la fois par workflow (plusieurs transcoders sur plusieurs nœuds) : verrou consultatif PostgreSQL
    # pris pour le passage, relâché à la fin ; ailleurs (tests SQLite), pas de verrou.
    def _lock(self, db: Session, wf_id: uuid.UUID) -> bool:
        if db.bind.dialect.name != "postgresql":
            return True
        from sqlalchemy import text
        key = int.from_bytes(hashlib.sha256(f"theia-watch:{wf_id}".encode()).digest()[:8], "big", signed=True)
        return bool(db.execute(text("select pg_try_advisory_xact_lock(:k)"), {"k": key}).scalar())

    def poll(self) -> int:
        """Un passage sur tous les workflows actifs « Watch folder » dont l'intervalle est écoulé. Renvoie le nombre
        d'exécutions lancées."""
        with self.session() as db:
            wfs = [(w.id, (w.trigger or {}).get("params") or {}) for w in db.scalars(select(Workflow).where(Workflow.enabled.is_(True)))
                   if (w.trigger or {}).get("brick") == "folder.watch"]
        started = 0
        now = self.clock()
        for wf_id, params in wfs:
            last = self._last.get(str(wf_id))
            if last and (now - last).total_seconds() < int(params.get("interval_seconds") or 60):
                continue
            self._last[str(wf_id)] = now
            try:
                started += self.poll_workflow(wf_id)
            except Exception:
                log.exception("watch folder : surveillance impossible (nouvel essai au prochain passage)",
                              extra={"event": "workflow_watch_error", "workflow_id": str(wf_id)})
        return started

    def poll_workflow(self, wf_id: uuid.UUID) -> int:
        from mam.storages.files import is_mounted, mount_dir
        now = self.clock()
        with self.session() as db:
            if not self._lock(db, wf_id):
                return 0                                   # un autre service traite ce workflow
            wf = db.get(Workflow, wf_id)
            if wf is None or not wf.enabled or (wf.trigger or {}).get("brick") != "folder.watch":
                return 0
            p = (wf.trigger or {}).get("params") or {}
            source = self._remote(db, p)
            if source is None:
                if p.get("place") == "remote":
                    return 0                               # serveur retiré des destinations
                sid = uuid.UUID(p["storage_id"])
                storage = db.get(Storage, sid)
                if storage is None or not storage.enabled:
                    return 0
                if not is_mounted(self.runner.mount_root, sid, self.runner.require_mount):
                    return 0                               # non monté ici : rien n'est conclu (pas de « disparu »)
                base = os.path.realpath(mount_dir(self.runner.mount_root, sid))
            else:
                sid = remote_source_id(p["target_id"])
            mode = p.get("sidecar") or "none"
            exts = set(clean_extensions(p.get("extensions") or ""))
            if exts and mode != "none":
                exts |= set(watch_sidecar.EXTENSIONS)
            deep = bool(p.get("include_subfolders", True))
            if source is None:
                found = list_files(base, p["path"], deep, exts)
            else:
                try:
                    found = source.files(p["path"], deep, exts)
                except (source.transfer.TransferError, ConnectionError, OSError, EOFError) as exc:
                    if self._down.get(str(wf_id)) != str(exc):
                        self._down[str(wf_id)] = str(exc)
                        log.warning("watch folder : serveur « %s » illisible : %s", source.t.get("name"), exc,
                                    extra={"event": "workflow_watch_source_down", "workflow_id": str(wf_id),
                                           "action": "Paramètres → Destinations → Tester"})
                    return 0
                if self._down.pop(str(wf_id), None) is not None:
                    log.info("watch folder : serveur « %s » de nouveau lisible", source.t.get("name"),
                             extra={"event": "workflow_watch_source_up", "workflow_id": str(wf_id)})
                # Originaux archivés par Theia sur ce serveur : jamais importés comme de nouveaux médias.
                kept = {a.get("path") for a in db.scalars(select(Asset.archive).where(Asset.archive["target_id"].as_string() == p["target_id"])) if a}
                found = {rel: v for rel, v in found.items() if source.full(rel) not in kept}
            # Sauvegardes de la base (tous les comptes) : jamais importées, même si leur dossier a été choisi après.
            from mam.dbbackup import backup_dirs, in_folder, is_backup_file
            reserved = backup_dirs(db, sid)
            found = {rel: v for rel, v in found.items()
                     if not is_backup_file(rel) and not any(in_folder(rel, d) for d in reserved)}
            stable = timedelta(seconds=int(p.get("stable_seconds") or 30))
            sidecars = self._split_sidecars(wf_id, found, now) if mode != "none" else {}
            rows = {r.path: r for r in db.scalars(select(WorkflowWatchFile).where(WorkflowWatchFile.workflow_id == wf_id))}
            ready: list[tuple[uuid.UUID, str | None]] = []
            for rel, (size, mtime) in found.items():
                row = rows.pop(rel, None)
                if row is not None and row.storage_id != sid:
                    db.delete(row)
                    row = None
                if row is None:
                    mine = _restored_copy(db, rel, size) if source is not None else None
                    db.add(WorkflowWatchFile(id=uuid.uuid4(), workflow_id=wf_id, storage_id=sid, path=rel, size=size, mtime=mtime,
                                             state="done" if mine else "pending", asset_id=mine, changed_at=now, updated_at=now))
                    continue
                stale = row.state == "importing" and now - _aware(row.updated_at) > WATCH_IMPORTING_STALE
                if row.size != size or row.mtime != mtime:
                    if row.state != "importing" or stale:   # modifié (même après un import interrompu) : nouvelle attente
                        row.size, row.mtime, row.state, row.attempts, row.error = size, mtime, "pending", 0, None
                        row.changed_at = row.updated_at = now
                    continue
                if stale:
                    row.state = "pending"                   # service arrêté pendant la copie : repris
                if row.state == "failed" and row.attempts < WATCH_MAX_ATTEMPTS \
                        and now - _aware(row.updated_at) > timedelta(minutes=5 * row.attempts):
                    row.state = "pending"
                if row.state == "pending" and now - _aware(row.changed_at) >= stable and len(ready) < WATCH_IMPORTS_PER_PASS:
                    side = None
                    if mode != "none":
                        side = watch_sidecar.find(rel, sidecars)
                        waited = now - _aware(row.changed_at) - stable
                        if side is not None and now - self._sidecars[wf_id][side][2] < stable:
                            continue                       # encore en cours de copie
                        if side is None and mode == "required":
                            row.error = "en attente du fichier XML ou JSON du même nom"
                            continue
                        if side is None and waited < timedelta(seconds=int(p.get("sidecar_wait") or 0)):
                            continue                       # peut encore arriver
                    row.state, row.updated_at = "importing", now
                    ready.append((row.id, side))
            for row in rows.values():                      # plus dans le dossier (ou dossier changé)
                if row.state in ("pending", "failed") or row.storage_id != sid or not _under(row.path, p["path"]):
                    db.delete(row)
            db.commit()
        started = 0
        for rid, side in ready:
            started += self.import_file(wf_id, rid, side)
        return started

    @staticmethod
    def _remote(db: Session, p: dict) -> RemoteSource | None:
        """Serveur distant surveillé ; None : stockage SMB/NFS, ou serveur retiré des destinations."""
        if p.get("place") != "remote":
            return None
        from mam.workflows.transfer import get_file_target
        target = get_file_target(db, p.get("target_id") or "")
        return RemoteSource(target) if target else None

    def _split_sidecars(self, wf_id: uuid.UUID, found: dict, now: datetime) -> dict[str, str]:
        """Retire de `found` les fichiers XML et JSON (jamais importés comme médias) ; renvoie leur index par nom."""
        before, seen = self._sidecars.get(wf_id, {}), {}
        for rel in [r for r in found if watch_sidecar.is_sidecar(r)]:
            size, mtime = found.pop(rel)
            old = before.get(rel)
            seen[rel] = old if old and old[:2] == (size, mtime) else (size, mtime, now)
        self._sidecars[wf_id] = seen
        return watch_sidecar.index(seen)

    def _read_sidecar(self, sid: uuid.UUID, side: str, p: dict, remote: RemoteSource | None = None) -> tuple[dict, str | None, list[str]]:
        """(métadonnées, titre, remarques) du fichier d'accompagnement. Illisible : refus si le fichier est exigé, sinon
        import sans lui avec la raison en remarque."""
        from mam.api.metadata_field_routes import definitions
        from mam.storages.files import resolve
        try:
            if remote is not None:
                data = remote.read(side, watch_sidecar.SIDECAR_MAX + 1)
            else:
                with open(resolve(self.runner.mount_root, sid, side, self.runner.require_mount), "rb") as fh:
                    data = fh.read(watch_sidecar.SIDECAR_MAX + 1)
            with self.session() as db:
                defs = definitions(db)
            return watch_sidecar.read(data, side, defs, p.get("sidecar_mapping") or "")
        except (ValueError, OSError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            if p.get("sidecar") == "required":
                raise BrickError(f"« {os.path.basename(side)} » : {reason}") from None
            return {}, None, [reason]

    def import_file(self, wf_id: uuid.UUID, row_id: uuid.UUID, side: str | None = None) -> int:
        from mam.storages.files import external_key, resolve
        from mam.workflows import loops
        from mam.projects import kind_of
        from mam.workflows.engine import _owner, create_run
        with self.session() as db:
            row = db.get(WorkflowWatchFile, row_id)
            wf = db.get(Workflow, wf_id)
            if row is None or wf is None or row.state != "importing":
                return 0
            p = (wf.trigger or {}).get("params") or {}
            rel, size, mtime, sid = row.path, row.size, row.mtime, row.storage_id
            remote = self._remote(db, p)
            if p.get("place") == "remote" and (remote is None or sid != remote_source_id(p["target_id"])):
                return self._mark(row_id, "pending", None)   # réglage changé pendant le passage
            loop = loops.detect(db, wf, None, key_prefix=f"watch:{row_id}:")
            if loop:                                       # fichier redéposé sans fin : plus importé (jusqu'à sa prochaine modification)
                row.attempts = WATCH_MAX_ATTEMPTS
                db.commit()
                log.warning("watch folder : %s non importé, %s", os.path.basename(rel), loop, extra={"event": "workflow_loop_stopped", "workflow_id": str(wf_id),
                            "path": rel, "action": "corriger le workflow ; réglage : Paramètres → Boucles de workflows"})
        if loop:
            return self._mark(row_id, "failed", loop)
        name = os.path.basename(rel)
        written: dict = {}                                 # copie faite, tant qu'aucun asset ne la désigne
        committed = False
        try:
            if remote is None:
                src = resolve(self.runner.mount_root, sid, rel, self.runner.require_mount)
                st = os.stat(src)
                if not stat_mod.S_ISREG(st.st_mode) or st.st_size != size or st.st_mtime != mtime:
                    return self._mark(row_id, "pending", None)   # modifié depuis : nouvelle attente de stabilité
            with self.session() as db:
                owner = _owner(db, db.get(Workflow, wf_id))
                source = db.get(Storage, sid) if remote is None else None
                if remote is None and (source is None or source not in watch_source_storages(db, owner)):
                    raise BrickError("le propriétaire du workflow ne peut plus lire le stockage surveillé")
                source_name = source.name if source is not None else remote.t.get("name")
                if p.get("target") != "storage":           # vérifié avant de copier, pas seulement après
                    self._target_folder(db, owner, p)
            fields, title, notes = self._read_sidecar(sid, side, p, remote) if side else ({}, None, [])
            new_id = uuid.uuid4()
            key = external_key(sid, rel) if remote is None else None
            if remote is not None:
                deposited, written = self._import_remote(remote, wf_id, p, rel, size, name, new_id)
            elif p.get("target") == "storage":
                deposited = self._deposit(wf_id, p, key, size, name)
                if p.get("conflict") != "overwrite":       # (remplacement : le nouvel essai réécrit le même fichier)
                    written = {"storage_id": p["dest_storage_id"], "path": deposited["path"]}
            else:
                deposited, written = None, {"key": f"originals/{new_id}"}
                self._to_object(f"originals/{new_id}", key, name)
            with self.session() as db:
                wf = db.get(Workflow, wf_id)
                owner = _owner(db, wf)
                asset = self._create_asset(db, owner, p, new_id, name, size, deposited)
                if fields:                                 # (asset repris du scan : ce qui est déjà saisi est gardé)
                    asset.fields = {**fields, **(asset.fields or {})}
                if title:
                    asset.title = title
                # Projet de montage : importé avec sa fiche, sans lancer le workflow.
                run = None if kind_of(name) else create_run(db, wf, asset, f"watch:{row_id}:{int(mtime)}:{size}", "folder.watch")
                if run is not None:
                    input_vars(db, run, {"watch": {"path": rel, "name": name, "size": size, "storage": source_name,
                                                 "sidecar": os.path.basename(side) if side else "",
                                                 "sidecar_fields": ", ".join(sorted(fields)),
                                                 "sidecar_note": " ; ".join(notes)[:1000]}})
                row = db.get(WorkflowWatchFile, row_id)
                row.state, row.error, row.asset_id, row.run_id, row.updated_at = "done", None, asset.id, run.id if run else None, self.clock()
                asset_id, needs_index = str(asset.id), asset.status is AssetStatus.PENDING
                db.commit()
                committed = True
            if needs_index:
                self._enqueue_index(asset_id)
            if p.get("source") == "delete":
                self._delete_source(sid, rel, size, mtime, remote)
                if side and not notes and not self._sidecar_shared(sid, side, rel, remote):
                    self._delete_source(sid, side, *self._sidecars[wf_id][side][:2], remote)
            if notes:
                log.warning("watch folder : %s, fichier d'accompagnement %s : %s", name, os.path.basename(side), " ; ".join(notes)[:300],
                            extra={"event": "workflow_watch_sidecar_note", "workflow_id": str(wf_id), "asset_id": asset_id, "path": side})
            log.info("watch folder : %s importé%s", name, "" if kind_of(name) else ", workflow lancé",
                     extra={"event": "workflow_watch_imported", "workflow_id": str(wf_id), "asset_id": asset_id, "path": rel})
            return 1
        except _Changed:
            return self._mark(row_id, "pending", None)
        except Exception as exc:
            if committed:                                  # asset et exécution enregistrés : surtout pas de 2e import
                log.exception("watch folder : %s importé, mais la suite a échoué", name,
                              extra={"event": "workflow_watch_error", "workflow_id": str(wf_id), "path": rel})
                return 1
            self._discard(written)
            message = str(exc) if isinstance(exc, BrickError) else f"{type(exc).__name__}: {exc}"
            log.warning("watch folder : import de %s en échec : %s", name, message[:300],
                        extra={"event": "workflow_watch_import_failed", "workflow_id": str(wf_id), "path": rel,
                               "action": "vérifier le stockage, les droits du propriétaire du workflow et l'espace libre"})
            return self._mark(row_id, "failed", message[:1000])

    def _import_remote(self, remote: RemoteSource, wf_id, p: dict, rel: str, size: int, name: str, new_id: uuid.UUID) -> tuple[dict | None, dict]:
        """Fichier d'un serveur distant : téléchargé dans le dossier de travail (taille vérifiée), puis rangé dans Theia ou
        déposé sur le stockage choisi. Renvoie (dépôt, copie écrite à retirer en cas d'échec)."""
        import shutil
        from mam.mediatypes import mime_for
        from mam.workflows.media import WORK_PREFIX
        to_storage = p.get("target") == "storage"
        key = f"{WORK_PREFIX}watch/{new_id}" if to_storage else f"originals/{new_id}"
        with self.runner.workspace() as work:
            if shutil.disk_usage(work).free < size * 1.05 + 512 * 1024 ** 2:
                raise BrickError(f"pas assez de place sur le worker pour télécharger {size / 1024 ** 3:.1f} Go")
            local = os.path.join(work, "arrivee")
            remote.fetch(rel, local, size)
            with open(local, "rb") as fh:
                self.runner.storage.put(key, fh, mime_for(name))
        if not to_storage:
            return None, {"key": key}
        try:
            deposited = self._deposit(wf_id, p, key, size, name)
        finally:
            self.runner.storage.delete(key)
        return deposited, {} if p.get("conflict") == "overwrite" else {"storage_id": p["dest_storage_id"], "path": deposited["path"]}

    def _sidecar_shared(self, sid: uuid.UUID, side: str, media: str, remote: RemoteSource | None = None) -> bool:
        """Un autre média du dossier porte le même nom (image et son séparés) : le fichier lui sert encore."""
        from mam.storages.files import mount_dir
        if remote is not None:
            try:
                others = remote.files(os.path.dirname(side), False, set())
            except Exception:
                return True
            index = watch_sidecar.index([side])
            return any(r != media and not watch_sidecar.is_sidecar(r) and watch_sidecar.find(r, index) for r in others)
        folder = os.path.join(mount_dir(self.runner.mount_root, sid), os.path.dirname(side))
        index = watch_sidecar.index([side])
        try:
            return any(watch_sidecar.find(rel, index) and rel != media and not watch_sidecar.is_sidecar(rel)
                       for rel in (os.path.join(os.path.dirname(side), n) for n in os.listdir(folder)))
        except OSError:
            return True

    def _discard(self, written: dict) -> None:
        """Import en échec : copie que Theia vient d'écrire supprimée (chaque nouvel essai en laissait une), sauf si un
        asset la désigne (validation passée malgré l'erreur, scan du stockage de destination)."""
        from mam.storages.files import external_key, resolve
        if not written:
            return
        key = written.get("key") or external_key(uuid.UUID(written["storage_id"]), written["path"])
        try:
            with self.session() as db:
                if db.scalar(select(Asset.id).where(Asset.storage_key == key).limit(1)) is not None:
                    return
            if written.get("key"):
                self.runner.storage.delete(key)
            else:
                os.remove(resolve(self.runner.mount_root, uuid.UUID(written["storage_id"]), written["path"], self.runner.require_mount))
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("watch folder : copie d'un import en échec non supprimée : %s", exc,
                        extra={"event": "workflow_file_orphan", "key": key})

    @staticmethod
    def _target_folder(db: Session, owner: Principal, p: dict) -> Folder:
        folder = db.get(Folder, uuid.UUID(p["folder_id"]))
        if folder is None or Right.UPLOAD not in effective_rights(db, owner, folder):
            raise BrickError("le propriétaire du workflow n'a plus le droit de dépôt sur le dossier de destination")
        return folder

    def _mark(self, row_id, state: str, error: str | None) -> int:
        with self.session() as db:
            row = db.get(WorkflowWatchFile, row_id)
            if row is not None:
                row.state, row.error, row.updated_at = state, error, self.clock()
                if state == "failed":
                    row.attempts += 1
                db.commit()
        return 0

    def _to_object(self, dst: str, key: str, name: str) -> None:
        from mam.mediatypes import mime_for
        from mam.workflows.media import _Reader
        obj = self.runner.storage.open(key)
        try:
            self.runner.storage.put(dst, _Reader(obj.chunks), mime_for(name))
        finally:
            obj.close()

    def _deposit(self, wf_id, p: dict, key: str, size: int, name: str) -> dict:
        from mam.workflows.engine import _owner
        from mam.workflows.media_bricks import copy_storages
        with self.session() as db:
            owner = _owner(db, db.get(Workflow, wf_id))
            if p.get("dest_storage_id") not in {str(s.id) for s in copy_storages(db, owner)}:
                raise BrickError("le propriétaire du workflow ne peut plus déposer sur le stockage de destination")
        from mam.workflows.media_bricks import safe_name
        ext = os.path.splitext(name)[1].lstrip(".").lower() or None
        return self.runner._deposit_one(uuid.uuid4(), {
            "source_key": key, "size": size, "storage_id": p["dest_storage_id"], "subdir": p.get("dest_subdir") or None,
            "filename": safe_name(os.path.splitext(name)[0], ext), "conflict": p.get("conflict") or "rename"})

    def _create_asset(self, db: Session, owner: Principal, p: dict, new_id: uuid.UUID, name: str, size: int,
                      deposited: dict | None) -> Asset:
        from mam.mediatypes import mime_for
        from mam.storages.files import archived_in_place, external_key
        from mam.storages.scanner import title_for
        if deposited is None:
            folder = self._target_folder(db, owner, p)
            asset = Asset(id=new_id, title=title_for(name), filename=name[:255], mime_type=mime_for(name), size_bytes=size,
                          storage_key=f"originals/{new_id}", folder_id=folder.id, status=AssetStatus.PENDING)
            db.add(asset)
            db.flush()
            return asset
        dest = db.get(Storage, uuid.UUID(p["dest_storage_id"]))
        rel = deposited["path"]
        asset = Asset(id=new_id, title=title_for(os.path.basename(rel)), filename=os.path.basename(rel)[:255],
                      mime_type=mime_for(rel), size_bytes=int(deposited.get("size") or size),
                      storage_key=external_key(dest.id, rel), folder_id=dest.folder_id, storage_id=dest.id,
                      location_path=rel, location_mtime=deposited.get("mtime"), status=AssetStatus.PENDING,
                      archive=archived_in_place(dest, rel, int(deposited.get("size") or size)))
        try:
            with db.begin_nested():
                db.add(asset)
        except IntegrityError:                            # déjà trouvé par le scan du stockage de destination : repris
            asset = db.scalar(select(Asset).where(Asset.storage_id == dest.id, Asset.location_path == rel))
        db.flush()
        return asset

    def _enqueue_index(self, asset_id: str) -> None:
        try:
            from mam.queue import get_queue
            get_queue().enqueue("index", "index", asset_id)
        except Exception:                                 # asset « pending » : le rattrapage le remettra en file
            log.warning("watch folder : indexation non mise en file, reprise par le rattrapage",
                        extra={"event": "workflow_enqueue_failed", "asset_id": asset_id})

    def _delete_source(self, sid: uuid.UUID, rel: str, size: int, mtime: float, remote: RemoteSource | None = None) -> None:
        from mam.storages.files import resolve
        if remote is not None:
            try:
                gone = remote.delete(rel, size)
                log.info("watch folder : fichier d'origine supprimé après l'import" if gone else
                         "watch folder : fichier d'origine modifié depuis l'import, gardé",
                         extra={"event": "workflow_watch_source_deleted" if gone else "workflow_watch_source_kept", "path": rel})
            except Exception as exc:
                log.warning("watch folder : fichier d'origine non supprimé (%s)", exc,
                            extra={"event": "workflow_watch_source_kept", "path": rel, "action": "vérifier les droits du compte sur le serveur"})
            return
        with self.session() as db:
            storage = db.get(Storage, sid)
            if storage is None or storage.read_only:
                log.warning("watch folder : fichier d'origine gardé (stockage passé en lecture seule)",
                            extra={"event": "workflow_watch_source_kept", "path": rel})
                return
        try:
            path = resolve(self.runner.mount_root, sid, rel, self.runner.require_mount)
            st = os.stat(path)
            if st.st_size != size or st.st_mtime != mtime:
                log.warning("watch folder : fichier d'origine modifié depuis l'import, gardé",
                            extra={"event": "workflow_watch_source_kept", "path": rel})
                return
            os.remove(path)
            log.info("watch folder : fichier d'origine supprimé après l'import",
                     extra={"event": "workflow_watch_source_deleted", "path": rel})
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("watch folder : fichier d'origine non supprimé (%s)", exc.strerror or type(exc).__name__,
                        extra={"event": "workflow_watch_source_kept", "path": rel,
                               "action": "vérifier les droits d'écriture sur le stockage surveillé"})

    def run_forever(self, stop, tick: float = 10.0) -> None:
        while not stop.is_set():
            try:
                self.poll()
            except Exception:
                log.exception("watch folder : erreur (nouvel essai)", extra={"event": "workflow_watch_error"})
            stop.wait(tick)


def _restored_copy(db: Session, rel: str, size: int) -> uuid.UUID | None:
    """Média restauré en gardant sa copie sur ce serveur (« <ID>_<nom> », même taille) : cette copie n'est pas un nouveau média."""
    code, sep, _ = os.path.basename(rel).partition("_")
    if not sep or not ASSET_CODE_RE.fullmatch(code):
        return None
    return db.scalar(select(Asset.id).where(Asset.code == code, Asset.size_bytes == size, Asset.restored_at.is_not(None)))


def _under(rel: str, path: str) -> bool:
    path = path.strip("/")
    return rel == path or rel.startswith(path + "/")


def purge_watch_files(db: Session, workflow_id) -> None:
    db.execute(delete(WorkflowWatchFile).where(WorkflowWatchFile.workflow_id == workflow_id))


# --- Catalogue ------------------------------------------------------------------------------------------------------

TRIGGERS["webhook.receive"] = (
    Brick("webhook.receive", "trigger", "Webhook",
          "Quand un système extérieur appelle l'adresse secrète du workflow (POST, JSON de 64 Kio au plus). Ses champs "
          "deviennent des variables : {var.webhook.<clé>}. Média facultatif : « asset_id » ou « asset_code » dans le "
          "corps (sinon refusé si une brique agit sur un média). En-tête Idempotency-Key : un appel rejoué ne relance pas.",
          "link", "Déclencheurs",
          (Param("secret", "text", "Secret de signature (facultatif)",
                 help="Si renseigné : en-tête X-Theia-Signature: sha256=<HMAC-SHA256 du corps> obligatoire."),
           Param("per_minute", "number", "Appels au plus par minute", default=60, min=1, max=WEBHOOK_PER_MINUTE_MAX),
           Param("regenerate", "bool", "Nouvelle adresse à l'enregistrement",
                 help="L'adresse actuelle cesse de marcher.")),
          needs_asset=False),
    _validate_webhook)

TRIGGERS["folder.watch"] = (
    Brick("folder.watch", "trigger", "Watch folder",
          "Quand un fichier arrive dans un dossier d'un stockage SMB ou NFS, ou d'un serveur SFTP, FTP ou S3 (copie terminée : taille stable) : il est "
          "importé (dans Theia, ou sur un stockage en écriture), indexé, et le workflow est lancé sur le nouvel asset. "
          "Ce dossier est retiré de l'indexation du stockage (jamais pris deux fois). Un fichier déjà importé n'est "
          "relancé que s'il change. Variables : {var.watch.path}, {var.watch.name}, {var.watch.size}, {var.watch.storage}, "
          "{var.watch.sidecar} (fichier XML ou JSON lu), {var.watch.sidecar_fields}, {var.watch.sidecar_note}.",
          "folder", "Déclencheurs",
          (Param("place", "choice", "Surveiller", default="storage", choices=WATCH_PLACES),
           Param("storage_id", "watch_storage", "Stockage surveillé (SMB/NFS)", required=True, when=("place", ("storage",))),
           Param("target_id", "delivery_target", "Serveur surveillé", required=True, when=("place", ("remote",))),
           Param("path", "text", "Dossier surveillé", required=True, help="Dans le stockage, ou sous le dossier de base du serveur. Ex. entrees/promo"),
           Param("include_subfolders", "bool", "Inclure les sous-dossiers", default=True),
           Param("extensions", "text", "Extensions (vide : toutes)", help="Ex. mxf mov mp4"),
           Param("stable_seconds", "number", "Taille stable depuis (secondes)", default=30, min=5, max=3600,
                 help="Évite de prendre un fichier encore en cours de copie."),
           Param("interval_seconds", "number", "Vérifier toutes les (secondes)", default=60, min=WATCH_MIN_INTERVAL, max=86400),
           Param("target", "choice", "Importer", default="object", choices=WATCH_TARGETS),
           Param("folder_id", "folder", "Dossier Theia", when=("target", ("object",))),
           Param("dest_storage_id", "copy_storage", "Stockage de destination", when=("target", ("storage",)),
                 help="L'asset est indexé en place, dans le dossier de ce stockage."),
           Param("dest_subdir", "text", "Sous-dossier de destination", when=("target", ("storage",))),
           Param("conflict", "choice", "Si le fichier existe", default="rename", choices=CONFLICTS,
                 when=("target", ("storage",))),
           Param("source", "choice", "Fichier d'origine", default="keep", choices=WATCH_SOURCE),
           Param("sidecar", "choice", "Lire le fichier XML ou JSON du même nom", default="auto", choices=watch_sidecar.MODES,
                 help="Ex. sujet.xml ou sujet.mxf.xml à côté de sujet.mxf. Ses données remplissent les métadonnées dès "
                      "l'import ; il n'est jamais importé comme média."),
           Param("sidecar_wait", "number", "L'attendre au plus (secondes)", default=60, min=0, max=86400,
                 when=("sidecar", ("auto",)), help="Passé ce délai, le média est importé sans lui."),
           Param("sidecar_mapping", "code", "Correspondances (champ = chemin)", when=("sidecar", ("auto", "required")),
                 help="Vide : trouvées seules (balises ou clés portant le nom d'un champ, fichiers écrits par Theia). Sinon "
                      "une ligne par champ. XML : programme = Programme/Titre, //Titre, Programme/@id. JSON : programme = "
                      "programme.titre. « title = … » : titre du média."))),
    _validate_watch)
