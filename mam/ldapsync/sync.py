"""Synchronisation AD/LDAP → comptes Theia.

Sûreté :
- correspondance par identifiant stable (external_id) : relancer ne crée aucun doublon ; chaque compte est validé
  dans sa propre transaction, une interruption laisse un état cohérent que la relance complète ;
- un compte local (auth_source « local », dont les administrateurs locaux) n'est jamais modifié ni désactivé ;
- les absences ne sont traitées qu'après une lecture COMPLÈTE et sans erreur de l'annuaire, jamais si elle est
  vide ; règle « désactiver » plafonnée (missing_max_percent) : au-delà, rien n'est désactivé (filtre ou base DN
  modifiés par erreur ?) ; un administrateur Theia synchronisé est seulement signalé ;
- aucun compte n'est supprimé ; les appartenances aux groupes ajoutées à la main ne sont jamais retirées.
"""
import logging
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.auth import revoke_sessions, validate_email, validate_username
from mam.ldapsync import PASSWORD_MARKER, norm_dn
from mam.ldapsync.directory import DirectoryError, DirUser
from mam.models import AuditEvent, Group, GroupMember, LdapSyncRun, User

log = logging.getLogger("mam.ldapsync")
MAX_ERRORS = 100


def utcnow() -> datetime:
    return datetime.now(UTC)


class Report:
    def __init__(self) -> None:
        self.counts = dict(found=0, created=0, updated=0, unchanged=0, missing=0, disabled=0, reactivated=0, memberships=0)
        self.errors: list[dict] = []
        self.message: str | None = None
        self.failed = False

    def error(self, who: str | None, message: str) -> None:
        if len(self.errors) < MAX_ERRORS:
            self.errors.append({"account": who, "message": message})


def _audit(db: Session, action: str, target_type: str | None = None, target_id: str | None = None, **details) -> None:
    """Audit des changements faits par la synchronisation (acteur : la synchronisation, pas une personne)."""
    # Champs préfixés : certains noms (created…) sont réservés dans les enregistrements de log Python.
    log.info(action, extra={"event": "audit", "action": action, "outcome": "success", "target_type": target_type,
                            "target_id": target_id, **{f"ldap_{k}": v for k, v in details.items()}})
    db.add(AuditEvent(action=action, outcome="success", target_type=target_type, target_id=target_id,
                      details=details or None))


def _sync_user(Session_: Callable[[], Session], du: DirUser, rep: Report, now: datetime) -> uuid.UUID | None:
    """Crée ou met à jour un compte ; renvoie son id (None : ignoré, erreur notée)."""
    label = du.username or du.dn
    try:
        username = validate_username(du.username or "")
    except ValueError as exc:
        rep.error(label, f"identifiant inutilisable ({exc}) : compte ignoré")
        return None
    email = None
    if du.email:
        try:
            email = validate_email(du.email)
        except ValueError:
            rep.error(label, f"e-mail « {du.email} » invalide : ignoré")
    with Session_() as db:
        user = db.scalar(select(User).where(User.external_id == du.external_id))
        taken = db.scalar(select(User).where(User.username == username))
        if taken is not None and (user is None or taken.id != user.id):
            kind = "un compte local" if taken.auth_source == "local" else "un autre compte de l'annuaire"
            rep.error(label, f"identifiant « {username} » déjà utilisé par {kind} : compte non synchronisé "
                             "(le compte existant n'est pas modifié)")
            return None
        if email:
            owner = db.scalar(select(User).where(User.email == email))
            if owner is not None and (user is None or owner.id != user.id):
                rep.error(label, f"e-mail « {email} » déjà utilisé par un autre compte : laissé vide")
                email = None if user is None else user.email
        if user is None:
            user = User(username=username, email=email, password_hash=PASSWORD_MARKER, is_active=True, is_admin=False,
                        must_change_password=False, auth_source="ldap", external_id=du.external_id, ldap_dn=du.dn,
                        ldap_synced_at=now)
            db.add(user)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                rep.error(label, "création refusée par la base (identifiant ou e-mail pris entre-temps) : nouvel essai "
                                 "à la prochaine synchronisation")
                return None
            rep.counts["created"] += 1
            _audit(db, "ldap_user_created", target_type="user", target_id=str(user.id), username=username)
            db.commit()
            return user.id
        if user.auth_source != "ldap":       # ne devrait pas arriver (external_id propre aux comptes ldap)
            rep.error(label, "compte local : jamais modifié par la synchronisation")
            return None
        changed = []
        for attr, value in (("username", username), ("email", email), ("ldap_dn", du.dn)):
            if getattr(user, attr) != value:
                setattr(user, attr, value)
                changed.append(attr)
        if user.ldap_missing_since is not None:
            user.ldap_missing_since = None
            changed.append("present")
            if user.ldap_disabled:
                user.is_active, user.ldap_disabled = True, False
                rep.counts["reactivated"] += 1
                changed.append("is_active")
        user.ldap_synced_at = now
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            rep.error(label, "mise à jour refusée par la base (identifiant ou e-mail en double) : compte inchangé")
            return user.id
        rep.counts["updated" if changed else "unchanged"] += 1
        if changed:
            _audit(db, "ldap_user_updated", target_type="user", target_id=str(user.id), changes=sorted(changed))
            db.commit()
        return user.id


def _sync_groups(db: Session, cfg: dict, members: dict[uuid.UUID, set[str]], rep: Report) -> None:
    """Appartenances « ldap » : ajoutées selon les correspondances, retirées si le compte n'est plus membre du
    groupe de l'annuaire ou si la correspondance a été supprimée. Les ajouts manuels ne sont jamais touchés."""
    wanted: dict[uuid.UUID, set[uuid.UUID]] = {}
    for m in cfg.get("group_mappings") or []:
        try:
            gid = uuid.UUID(m["group_id"])
        except ValueError:
            rep.error(None, f"correspondance « {m['ldap_dn']} » : groupe Theia invalide")
            continue
        if db.get(Group, gid) is None:
            rep.error(None, f"correspondance « {m['ldap_dn']} » : groupe Theia supprimé, correspondance ignorée")
            continue
        target = norm_dn(m["ldap_dn"])
        wanted.setdefault(gid, set()).update(uid for uid, groups in members.items() if target in groups)
    synced = set(members)
    existing = db.scalars(select(GroupMember).where(GroupMember.user_id.in_(synced))).all() if synced else []
    have = {(gm.group_id, gm.user_id): gm for gm in existing}
    for gid, uids in wanted.items():
        for uid in uids:
            if (gid, uid) not in have:
                db.add(GroupMember(group_id=gid, user_id=uid, source="ldap"))
                rep.counts["memberships"] += 1
    for (gid, uid), gm in have.items():
        if gm.source == "ldap" and uid not in wanted.get(gid, set()):
            db.delete(gm)
            rep.counts["memberships"] += 1
    db.commit()


def _missing(db: Session, cfg: dict, present: set[str], rep: Report, now: datetime) -> None:
    accounts = db.scalars(select(User).where(User.auth_source == "ldap")).all()
    gone = [u for u in accounts if u.external_id not in present]
    rep.counts["missing"] = len(gone)
    newly = [u for u in gone if u.ldap_missing_since is None]
    for u in newly:
        u.ldap_missing_since = now
    if cfg["missing_rule"] == "disable":
        to_disable = [u for u in gone if u.is_active and not u.is_admin]
        limit = max(1, len(accounts) * cfg["missing_max_percent"] // 100)
        if len(to_disable) > limit:
            rep.error(None, f"protection : {len(to_disable)} comptes absents à désactiver, au-delà du seuil "
                            f"({cfg['missing_max_percent']} % des {len(accounts)} comptes synchronisés) : aucun n'est "
                            "désactivé. Vérifier la base DN et le filtre, ou relever le seuil.")
        else:
            for u in to_disable:
                u.is_active, u.ldap_disabled = False, True
                revoke_sessions(db, u.id)
                rep.counts["disabled"] += 1
                _audit(db, "ldap_user_disabled", target_type="user", target_id=str(u.id), reason="absent de l'annuaire")
        for u in gone:
            if u.is_admin and u.is_active:
                rep.error(u.username, "administrateur Theia absent de l'annuaire : signalé, jamais désactivé "
                                      "automatiquement")
    db.commit()


def run_sync(Session_: Callable[[], Session], cfg: dict, fetch: Callable[[], Iterable[DirUser]], run_id: uuid.UUID,
             heartbeat: Callable[[], None] = lambda: None) -> Report:
    """Exécute une synchronisation et enregistre son résultat dans ldap_sync_runs (run_id)."""
    rep = Report()
    now = utcnow()
    members: dict[uuid.UUID, set[str]] = {}
    present: set[str] = set()
    complete = False
    try:
        seen: set[str] = set()
        for i, du in enumerate(fetch()):
            rep.counts["found"] += 1
            if not du.external_id:
                rep.error(du.username or du.dn, f"attribut « {cfg['attributes']['id']} » absent : compte ignoré")
                continue
            if du.external_id in seen:
                rep.error(du.username or du.dn, "identifiant stable en double dans l'annuaire : ignoré")
                continue
            seen.add(du.external_id)
            present.add(du.external_id)
            uid = _sync_user(Session_, du, rep, now)
            if uid is not None:
                members[uid] = du.groups
            if i % 50 == 49:
                heartbeat()
        complete = True
    except DirectoryError as exc:
        rep.failed = True
        rep.message = f"lecture de l'annuaire interrompue : {exc.message}"
    with Session_() as db:
        if complete:
            if rep.counts["found"] == 0:
                rep.message = ("aucun compte trouvé : vérifier la base DN et le filtre (aucun compte n'a été signalé ni "
                               "désactivé)")
            else:
                _sync_groups(db, cfg, members, rep)
                _missing(db, cfg, present, rep, now)
        run = db.get(LdapSyncRun, run_id)
        if run is not None:
            for k, v in rep.counts.items():
                setattr(run, k, v)
            run.errors = rep.errors
            run.finished_at = utcnow()
            run.status = "failed" if rep.failed else ("partial" if rep.errors or rep.counts["found"] == 0 else "success")
            run.message = rep.message or (f"{len(rep.errors)} erreur(s)" if rep.errors else None)
        _audit(db, "ldap_sync", target_type="ldap", target_id=str(run_id), **rep.counts, errors=len(rep.errors),
               failed=rep.failed)
        db.commit()
    return rep
