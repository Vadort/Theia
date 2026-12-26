"""Commandes d'administration.

  python -m mam.cli create-user EMAIL [--admin]
  python -m mam.cli reconcile [--stale-seconds N]   # remet en file le travail bloqué (voir mam/reconcile.py)
  python -m mam.cli reindex [--repair] [--batch-size N] [--keep-old]   # index Elasticsearch (mam/search/reindex.py)
  python -m mam.cli reprobe [--dry-run]   # réanalyse les médias indexés sans type détecté (ex. .MOV en octet-stream)
  python -m mam.cli selftest [--timeout N]   # parcours complet : dépôt, proxy, recherche, suppression (mam/selftest.py)

Codes de sortie de reindex : 0 succès, 1 erreurs d'indexation, 2 reconstruction déjà en cours.

Mot de passe : variable MAM_NEW_USER_PASSWORD (job ponctuel, scripts) ou saisie masquée.
"""
import argparse
import getpass
import os
import sys

from sqlalchemy.exc import IntegrityError

from mam.auth import check_password_policy, hash_password, validate_email, validate_username
from mam.config import get_settings
from mam.db import get_session
from mam.models import User


def create_user(username: str, password: str, is_admin: bool, email: str | None = None) -> User:
    check_password_policy(password, get_settings().password_min_length)
    username = validate_username(username)
    if not email and "@" in username:          # comme l'API : un identifiant en forme d'e-mail sert aussi d'e-mail
        try:
            email = validate_email(username)
        except ValueError:
            email = None
    email = validate_email(email) if email else None
    with get_session() as db:
        user = User(username=username, email=email, password_hash=hash_password(password), is_admin=is_admin,
                    is_active=True)
        db.add(user)
        db.commit()
        return user


def reprobe(db, queue, dry_run: bool = False) -> list:
    """Assets indexés sans analyse ffprobe alors qu'ils peuvent être des médias (type générique ou extension
    média) : remis en indexation, qui corrige leur type et lance vignette et proxy. Idempotent."""
    from mam.mediatypes import is_generic, is_media_name
    from mam.models import Asset, AssetStatus
    from sqlalchemy import select

    found = []
    for asset in db.scalars(select(Asset).where(Asset.status == AssetStatus.INDEXED)).all():
        if (asset.media_metadata or {}).get("detected_kind"):
            continue
        if is_generic(asset.mime_type) or is_media_name(asset.filename):
            found.append(asset)
    if not dry_run:
        for asset in found:
            asset.status = AssetStatus.PENDING
        db.commit()                      # état « pending » d'abord : le rattrapage relance si la file échoue
        for asset in found:
            queue.enqueue("index", "index", str(asset.id))
    return found


def _reindex(args) -> int:
    import logging

    from mam.queue import get_queue
    from mam.search.index import get_search_index
    from mam.search.reindex import ReindexError, rebuild, repair, run_locked

    index = get_search_index()
    index.ensure()
    if args.repair:
        job = lambda: repair(get_session, index, args.batch_size)  # noqa: E731
    else:
        job = lambda: rebuild(get_session, index, args.batch_size, args.keep_old)  # noqa: E731
    try:
        report = run_locked(get_queue().r, job)
    except ReindexError as exc:
        print(f"erreur : {exc} (l'index en service n'a pas été modifié)", file=sys.stderr)
        return 1
    if report is None:
        print("erreur : une reconstruction est déjà en cours", file=sys.stderr)
        return 2
    logging.getLogger("mam.search.reindex").info("reconstruction terminée", extra={
        "event": "reindex", "mode": report.mode, "indexed": report.indexed, "updated": report.updated,
        "deleted": report.deleted, "errors": len(report.errors)})
    print(report.summary())
    for error in report.errors[:20]:
        print(f"  {error}", file=sys.stderr)
    return 1 if report.errors else 0


def _openapi(output: str) -> int:
    """Schéma identique à GET /openapi.json (même génération), écrit en JSON lisible."""
    import json
    from mam.api.main import app
    text = json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n"
    if output == "-":
        sys.stdout.write(text)
    else:
        with open(output, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"schéma OpenAPI écrit dans {output} ({len(app.openapi()['paths'])} chemins)", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mam.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    cu = sub.add_parser("create-user", help="créer un utilisateur")
    cu.add_argument("username", help="identifiant de connexion (2 à 64 caractères : lettres, chiffres, . _ - @)")
    cu.add_argument("--email", help="adresse e-mail facultative")
    cu.add_argument("--admin", action="store_true", help="donner les droits administrateur")
    rc = sub.add_parser("reconcile", help="remettre en file les assets/dérivés bloqués")
    rc.add_argument("--stale-seconds", type=int, default=None)
    ri = sub.add_parser("reindex", help="reconstruire (ou réparer) l'index Elasticsearch depuis PostgreSQL")
    ri.add_argument("--repair", action="store_true", help="réparation différentielle en place (au lieu d'une reconstruction)")
    ri.add_argument("--batch-size", type=int, default=500)
    ri.add_argument("--keep-old", action="store_true", help="conserver l'ancien index après la bascule")
    oa = sub.add_parser("openapi", help="exporter le schéma OpenAPI de l'API (généré depuis le code, sans base ni réseau)")
    oa.add_argument("-o", "--output", default="-", help="fichier de sortie (défaut : sortie standard)")
    rp = sub.add_parser("reprobe", help="réanalyser les médias indexés sans type détecté (type générique, extension média)")
    rp.add_argument("--dry-run", action="store_true", help="lister sans rien modifier")
    sub.add_parser("setup-code", help="afficher le code d'installation demandé par la page de configuration initiale")
    tr = sub.add_parser("reset-two-factor", help="retirer la double authentification d'un compte (téléphone perdu, plus aucun administrateur connecté)")
    tr.add_argument("username")
    st = sub.add_parser("selftest", help="tester l'installation : dépôt d'une courte vidéo, proxy, recherche, puis suppression")
    st.add_argument("--url", default="http://127.0.0.1:8000", help="adresse de l'API (défaut : celle de ce conteneur)")
    st.add_argument("--timeout", type=int, default=600, help="attente au plus de chaque traitement, en secondes (défaut 600)")
    args = parser.parse_args(argv)

    if args.command == "selftest":
        from mam.selftest import run
        return 0 if run(get_session, args.url, args.timeout) else 1

    if args.command == "reset-two-factor":
        from mam import mfa
        from mam.api.deps import audit_event
        from mam.auth import find_user, revoke_sessions
        with get_session() as db:
            user = find_user(db, args.username)
            if user is None:
                print("erreur : compte introuvable", file=sys.stderr)
                return 2
            mfa.clear(user)
            revoke_sessions(db, user.id)
            db.commit()
            audit_event(db, "two_factor_reset", target_type="user", target_id=str(user.id), source="cli")
        print("double authentification retirée, sessions fermées")
        return 0

    if args.command == "setup-code":
        from mam.auth import setup_code
        from mam.secretbox import key_status
        code = setup_code()
        if code is None:
            print(f"erreur : {key_status()}", file=sys.stderr)
            return 2
        print(code)
        return 0

    if args.command == "openapi":
        return _openapi(args.output)

    if args.command == "reprobe":
        from mam.queue import get_queue
        with get_session() as db:
            found = reprobe(db, get_queue(), args.dry_run)
            for a in found:
                print(f"  {a.id}  {a.filename}  ({a.mime_type})")
        print(f"{len(found)} média(s) {'à réanalyser' if args.dry_run else 'remis en indexation'}")
        return 0

    if args.command == "reindex":
        return _reindex(args)

    if args.command == "reconcile":
        from mam.queue import get_queue
        from mam.reconcile import reconcile
        stale = args.stale_seconds if args.stale_seconds is not None else get_settings().reconcile_stale_seconds
        with get_session() as db:
            report = reconcile(db, get_queue(), stale)
        print(f"remis en file : index={report.index} derive={report.derive} "
              f"dérivés manquants={report.missing_derivatives}")
        return 0

    password = os.environ.get("MAM_NEW_USER_PASSWORD") or getpass.getpass("Mot de passe : ")
    try:
        user = create_user(args.username, password, args.admin, args.email)
    except ValueError as exc:
        print(f"erreur : {exc}", file=sys.stderr)
        return 2
    except IntegrityError:
        print("erreur : un compte utilise déjà cet identifiant ou cette adresse e-mail", file=sys.stderr)
        return 1
    print(f"utilisateur créé : {user.id} {user.username}{' (admin)' if user.is_admin else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
