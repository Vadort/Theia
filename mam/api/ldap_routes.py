"""Annuaire AD/LDAP : configuration, test de connexion, synchronisation et suivi (administrateurs connectés).

Le mot de passe du compte de service est chiffré en base (mam.secretbox) et n'est jamais renvoyé : l'API indique
seulement s'il est défini. Changements de configuration audités (noms des champs, jamais de valeur secrète)."""
import json
import uuid
from datetime import datetime
from typing import Annotated, Literal

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam import secretbox
from mam.api.deps import audit_event, get_db, require_capability
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.ldapsync import (DEFAULTS, LOCK_KEY, PRESETS, REQUEST_KEY, SECRET_KEY, SETTINGS_KEY, ConfigError, configured,
                          load_config, load_secret, secret_set, validate)
from mam.ldapsync.directory import DirectoryError, connect, iter_users
from mam.ldapsync.scheduler import is_due
from mam.models import AppSetting, Group, LdapSyncRun, User
from mam.queue import TaskQueue, get_queue

router = APIRouter(prefix="/admin/ldap", tags=["annuaire AD/LDAP"])


class Attributes(BaseModel):
    id: str = Field(max_length=64, description="identifiant stable : objectGUID (AD), entryUUID (OpenLDAP)")
    username: str = Field(max_length=64, description="identifiant de connexion : sAMAccountName (AD), uid (OpenLDAP)")
    email: str = Field("", max_length=64, description="e-mail (facultatif) : mail")
    groups: str = Field("", max_length=64, description="groupes du compte (DN) : memberOf ; requis pour les correspondances")


class GroupMapping(BaseModel):
    ldap_dn: str = Field(max_length=1024, description="DN du groupe de l'annuaire")
    group_id: str = Field(max_length=64, description="groupe Theia (droits par dossier hérités)")


class LdapConfigIn(BaseModel):
    directory_type: Literal["", "ad", "openldap", "custom"] = Field("", description="type d'annuaire choisi dans "
                                                                               "l'interface (ad, openldap, custom)")
    enabled: bool = False
    host: str = Field(max_length=253, description="nom DNS ou adresse IP du contrôleur de domaine / serveur LDAP")
    port: int = Field(636, description="636 (LDAPS) ou 389 (StartTLS)")
    encryption: Literal["ldaps", "starttls"] = "ldaps"
    ca_cert: str = Field("", max_length=65536, description="certificat de l'autorité (PEM) si elle n'est pas reconnue "
                                                           "par le système")
    base_dn: str = Field(max_length=1024)
    bind_dn: str = Field(max_length=1024, description="compte de service (DN ou nom principal user@domaine)")
    bind_password: str | None = Field(None, max_length=1024, description="mot de passe du compte de service ; absent "
                                                                         "ou null : inchangé ; jamais renvoyé")
    user_filter: str = Field(max_length=2048)
    attributes: Attributes
    interval_minutes: int = Field(1440, description="fréquence : 1440 (une fois par jour) par défaut, 15 à 10080")
    missing_rule: Literal["flag", "disable"] = Field("flag", description="comptes absents de l'annuaire : signaler, ou "
                                                                         "désactiver (jamais supprimés)")
    missing_max_percent: int = Field(20, description="protection : au-delà de ce pourcentage de comptes absents, "
                                                     "aucun n'est désactivé")
    group_mappings: list[GroupMapping] = Field(default_factory=list, max_length=200)


class RunOut(BaseModel):
    id: uuid.UUID
    trigger: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    found: int
    created: int
    updated: int
    unchanged: int
    missing: int
    disabled: int
    reactivated: int
    memberships: int
    message: str | None
    errors: list[dict]


class LdapStatusOut(BaseModel):
    config: dict = Field(description="configuration enregistrée (sans secret)")
    secret_set: bool = Field(description="mot de passe du compte de service enregistré")
    secret_problem: str | None = Field(description="clé de chiffrement absente, ou secret illisible (clé changée)")
    configured: bool
    running: bool
    requested: bool
    next_due: bool = Field(description="une synchronisation automatique est attendue au prochain passage du worker")
    last_run: RunOut | None
    synced_accounts: int
    missing_accounts: int
    presets: dict


class TestStep(BaseModel):
    step: str
    ok: bool
    detail: str


class TestOut(BaseModel):
    ok: bool
    steps: list[TestStep]
    sample: list[dict] = Field(description="jusqu'à 5 comptes trouvés (identifiant, e-mail, nombre de groupes)")


class MissingOut(BaseModel):
    id: uuid.UUID
    username: str
    email: str | None
    is_active: bool
    is_admin: bool
    ldap_disabled: bool
    ldap_missing_since: datetime


def _run_out(r: LdapSyncRun) -> RunOut:
    return RunOut(id=r.id, trigger=r.trigger, status=r.status, started_at=r.started_at, finished_at=r.finished_at,
                  found=r.found, created=r.created, updated=r.updated, unchanged=r.unchanged, missing=r.missing,
                  disabled=r.disabled, reactivated=r.reactivated, memberships=r.memberships, message=r.message,
                  errors=r.errors or [])


def _secret_problem(db: Session) -> str | None:
    if not secret_set(db):
        return secretbox.key_status()
    try:
        load_secret(db)
    except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
        return str(exc)
    return None


def _status(db: Session, q: TaskQueue) -> LdapStatusOut:
    cfg = load_config(db)
    last = db.scalars(select(LdapSyncRun).order_by(LdapSyncRun.started_at.desc()).limit(1)).first()
    try:
        requested = bool(q.r.exists(REQUEST_KEY))
    except redis.RedisError:
        requested = False
    running = bool(last and last.status == "running")
    return LdapStatusOut(
        config=cfg, secret_set=secret_set(db), secret_problem=_secret_problem(db), configured=configured(cfg),
        running=running, requested=requested,
        next_due=bool(cfg.get("enabled") and configured(cfg) and not running and is_due(db, cfg)),
        last_run=_run_out(last) if last else None,
        synced_accounts=db.scalar(select(func.count()).select_from(User).where(User.auth_source == "ldap")) or 0,
        missing_accounts=db.scalar(select(func.count()).select_from(User).where(
            User.auth_source == "ldap", User.ldap_missing_since.is_not(None))) or 0,
        presets=PRESETS)


def _validated(db: Session, body: LdapConfigIn) -> dict:
    raw = body.model_dump(exclude={"bind_password"})
    try:
        cfg = validate(raw)
    except ConfigError as exc:
        raise field_error(exc.field.split("."), exc.message) from exc
    for i, m in enumerate(cfg["group_mappings"]):
        try:
            gid = uuid.UUID(m["group_id"])
        except ValueError as exc:
            raise field_error(["group_mappings", str(i), "group_id"], "groupe Theia inconnu") from exc
        if db.get(Group, gid) is None:
            raise field_error(["group_mappings", str(i), "group_id"], "groupe Theia inconnu (supprimé ?)")
    return cfg


# Réglages qui décident de l'identité des comptes de l'annuaire : celui qui les change peut se connecter à la place de
# n'importe lequel d'entre eux (administrateurs compris), donc administrateurs seulement.
IDENTITY_KEYS = ("host", "port", "encryption", "ca_cert", "base_dn", "bind_dn", "user_filter", "attributes")


def _guard(db: Session, principal: Principal, cfg: dict, password: str | None) -> None:
    from mam.api.capability_routes import guard_group_rights
    saved = load_config(db)
    if not principal.user.is_admin:
        changed = [k for k in IDENTITY_KEYS if cfg.get(k) != saved.get(k)]
        if changed:
            audit_event(db, "access_denied", user_id=str(principal.user.id), reason="admin_required",
                        action_requested="ldap_connection", fields=changed)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "serveur, compte de service, recherche et attributs de "
                                "l'annuaire : réservés aux administrateurs")
        before = {(m.get("ldap_dn"), m.get("group_id")) for m in saved.get("group_mappings") or []}
        for m in cfg["group_mappings"]:
            if (m["ldap_dn"], m["group_id"]) not in before:
                guard_group_rights(db, principal, db.get(Group, uuid.UUID(m["group_id"])))
    if not password and secret_set(db) and any(cfg.get(k) != saved.get(k) for k in ("host", "port", "encryption")):
        raise field_error(["bind_password"], "serveur modifié : ressaisissez le mot de passe du compte de service (jamais "
                                             "envoyé à un autre serveur sans vous)")


@router.get("", response_model=LdapStatusOut)
def get_ldap(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
             _: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> LdapStatusOut:
    """Configuration (sans secret), état de la synchronisation, dernière exécution, comptes synchronisés et absents."""
    return _status(db, q)


@router.put("", response_model=LdapStatusOut)
def put_ldap(body: LdapConfigIn, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
             admin: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> LdapStatusOut:
    """Enregistre la configuration (validée) et, s'il est fourni, le mot de passe du compte de service (chiffré).
    Activation refusée sans mot de passe enregistré."""
    cfg = _validated(db, body)
    _guard(db, admin, cfg, body.bind_password)
    if body.bind_password is not None and body.bind_password != "":
        try:
            token = secretbox.encrypt(body.bind_password)
        except secretbox.SecretKeyMissing as exc:
            raise field_error(["bind_password"], f"impossible d'enregistrer le mot de passe : {exc}") from exc
    else:
        token = None
    if cfg["enabled"] and token is None and not secret_set(db):
        raise field_error(["bind_password"], "mot de passe du compte de service requis pour activer la synchronisation")
    before = load_config(db)
    row = db.get(AppSetting, SETTINGS_KEY)
    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value=cfg, updated_by=admin.user.id))
    else:
        row.value, row.updated_by = cfg, admin.user.id
    if token is not None:
        srow = db.get(AppSetting, SECRET_KEY)
        if srow is None:
            db.add(AppSetting(key=SECRET_KEY, value={"token": token}, updated_by=admin.user.id))
        else:
            srow.value, srow.updated_by = {"token": token}, admin.user.id
    db.commit()
    changed = sorted(k for k in DEFAULTS if before.get(k) != cfg.get(k))
    if token is not None:
        changed.append("bind_password")
    if changed:
        audit_event(db, "ldap_config_updated", user_id=str(admin.user.id), target_type="settings",
                    target_id=SETTINGS_KEY, changes=changed, enabled=cfg["enabled"])
    return _status(db, q)


@router.post("/test", response_model=TestOut)
def test_ldap(body: LdapConfigIn, db: Annotated[Session, Depends(get_db)],
              admin: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> TestOut:
    """Teste la configuration saisie (sans l'enregistrer) : connexion chiffrée, certificat, compte de service, base DN,
    filtre et attributs. Sans `bind_password`, utilise le mot de passe enregistré. Rien n'est modifié."""
    cfg = _validated(db, body)
    _guard(db, admin, cfg, body.bind_password)
    steps: list[TestStep] = []
    password = body.bind_password or None
    if not password:
        try:
            password = load_secret(db)
        except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
            return TestOut(ok=False, steps=[TestStep(step="secret", ok=False, detail=str(exc))], sample=[])
    if not password:
        return TestOut(ok=False, steps=[TestStep(step="secret", ok=False,
                                                 detail="mot de passe du compte de service à saisir")], sample=[])
    mode = "LDAPS" if cfg["encryption"] == "ldaps" else "StartTLS"
    try:
        conn = connect(cfg, cfg["bind_dn"], password)
    except DirectoryError as exc:
        labels = {"connect": "Connexion", "tls": f"Chiffrement ({mode})", "bind": "Compte de service"}
        for step in ("connect", "tls", "bind"):
            if step == exc.step:
                steps.append(TestStep(step=step, ok=False, detail=f"{labels[step]} : {exc.message}"))
                break
            steps.append(TestStep(step=step, ok=True, detail=f"{labels[step]} : réussi"))
        audit_event(db, "ldap_test", user_id=str(admin.user.id), ok=False, step=exc.step)
        return TestOut(ok=False, steps=steps, sample=[])
    steps += [TestStep(step="connect", ok=True, detail=f"Connexion à {cfg['host']}:{cfg['port']} : réussie"),
              TestStep(step="tls", ok=True, detail=f"Chiffrement ({mode}) : certificat vérifié"),
              TestStep(step="bind", ok=True, detail="Compte de service : authentifié")]
    sample = []
    try:
        users = list(iter_users(conn, cfg, limit=5))
    except DirectoryError as exc:
        steps.append(TestStep(step="search", ok=False, detail=f"Recherche : {exc.message}"))
        audit_event(db, "ldap_test", user_id=str(admin.user.id), ok=False, step="search")
        return TestOut(ok=False, steps=steps, sample=[])
    finally:
        try:
            conn.unbind()
        except Exception:  # noqa: BLE001
            pass
    if not users:
        steps.append(TestStep(step="search", ok=False, detail="Recherche : aucun compte trouvé avec cette base DN et ce "
                                                              "filtre"))
    else:
        steps.append(TestStep(step="search", ok=True, detail=f"Recherche : comptes trouvés (aperçu de {len(users)})"))
        no_id = sum(1 for u in users if not u.external_id)
        no_name = sum(1 for u in users if not u.username)
        attrs = cfg["attributes"]
        steps.append(TestStep(step="attributes", ok=not (no_id or no_name),
                              detail="Attributs : identifiant stable et identifiant de connexion présents" if not (no_id or no_name)
                              else f"Attributs : « {attrs['id']} » absent pour {no_id}, « {attrs['username']} » absent "
                                   f"pour {no_name} compte(s) de l'aperçu"))
        sample = [{"username": u.username, "email": u.email, "groups": len(u.groups)} for u in users]
    ok = all(s.ok for s in steps)
    audit_event(db, "ldap_test", user_id=str(admin.user.id), ok=ok)
    return TestOut(ok=ok, steps=steps, sample=sample)


@router.post("/sync", status_code=status.HTTP_202_ACCEPTED, response_model=LdapStatusOut)
def sync_now(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
             admin: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> LdapStatusOut:
    """Demande une synchronisation immédiate (exécutée par le worker indexer dans les secondes qui suivent). Refusée
    (409) si une synchronisation est déjà en cours ou demandée : jamais de relances multiples."""
    cfg = load_config(db)
    if not cfg.get("enabled") or not configured(cfg):
        raise HTTPException(status.HTTP_409_CONFLICT, "synchronisation désactivée ou non configurée : l'activer d'abord")
    current = _status(db, q)
    try:
        locked = bool(q.r.exists(LOCK_KEY))
        if current.running or locked:
            raise HTTPException(status.HTTP_409_CONFLICT, "une synchronisation est déjà en cours")
        if not q.r.set(REQUEST_KEY, json.dumps({"by": str(admin.user.id)}), nx=True, ex=3600):
            raise HTTPException(status.HTTP_409_CONFLICT, "une synchronisation est déjà demandée")
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    audit_event(db, "ldap_sync_requested", user_id=str(admin.user.id))
    return _status(db, q)


@router.get("/runs", response_model=list[RunOut])
def list_runs(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_capability("directory.manage"))],
              limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[RunOut]:
    """Dernières exécutions (plus récente d'abord)."""
    return [_run_out(r) for r in db.scalars(select(LdapSyncRun).order_by(LdapSyncRun.started_at.desc()).limit(limit))]


@router.get("/missing", response_model=list[MissingOut])
def list_missing(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> list[MissingOut]:
    """Comptes synchronisés absents de l'annuaire lors de la dernière synchronisation complète."""
    rows = db.scalars(select(User).where(User.auth_source == "ldap", User.ldap_missing_since.is_not(None))
                      .order_by(User.username).limit(1000))
    return [MissingOut(id=u.id, username=u.username, email=u.email, is_active=u.is_active, is_admin=u.is_admin,
                       ldap_disabled=u.ldap_disabled, ldap_missing_since=u.ldap_missing_since) for u in rows]


@router.delete("/secret", status_code=status.HTTP_204_NO_CONTENT)
def delete_secret(db: Annotated[Session, Depends(get_db)], admin: Annotated[Principal, Depends(require_capability("directory.manage"))]) -> Response:
    """Efface le mot de passe du compte de service (et désactive la synchronisation)."""
    row = db.get(AppSetting, SECRET_KEY)
    if row is not None:
        db.delete(row)
    cfg_row = db.get(AppSetting, SETTINGS_KEY)
    if cfg_row is not None and (cfg_row.value or {}).get("enabled"):
        cfg_row.value = {**cfg_row.value, "enabled": False}
    db.commit()
    audit_event(db, "ldap_config_updated", user_id=str(admin.user.id), target_type="settings", target_id=SETTINGS_KEY,
                changes=["bind_password"], enabled=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
