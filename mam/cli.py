"""Commandes d'administration.

  python -m mam.cli create-user EMAIL [--admin]
  python -m mam.cli reconcile [--stale-seconds N]   # remet en file le travail bloqué (voir mam/reconcile.py)
  python -m mam.cli reindex [--repair] [--batch-size N] [--keep-old]   # index Elasticsearch (mam/search/reindex.py)

Codes de sortie de reindex : 0 succès, 1 erreurs d'indexation, 2 reconstruction déjà en cours.

Mot de passe : variable MAM_NEW_USER_PASSWORD (Job Kubernetes, scripts) ou saisie masquée.
"""
import argparse
import getpass
import os
import sys

from sqlalchemy.exc import IntegrityError

from mam.auth import check_password_policy, hash_password, normalize_email
from mam.config import get_settings
from mam.db import get_session
from mam.models import User


def create_user(email: str, password: str, is_admin: bool) -> User:
    check_password_policy(password, get_settings().password_min_length)
    with get_session() as db:
        user = User(email=normalize_email(email), password_hash=hash_password(password), is_admin=is_admin,
                    is_active=True)
        db.add(user)
        db.commit()
        return user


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mam.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    cu = sub.add_parser("create-user", help="créer un utilisateur")
    cu.add_argument("email")
    cu.add_argument("--admin", action="store_true", help="donner les droits administrateur")
    rc = sub.add_parser("reconcile", help="remettre en file les assets/dérivés bloqués")
    rc.add_argument("--stale-seconds", type=int, default=None)
    ri = sub.add_parser("reindex", help="reconstruire (ou réparer) l'index Elasticsearch depuis PostgreSQL")
    ri.add_argument("--repair", action="store_true", help="réparation différentielle en place (au lieu d'une reconstruction)")
    ri.add_argument("--batch-size", type=int, default=500)
    ri.add_argument("--keep-old", action="store_true", help="conserver l'ancien index après la bascule")
    args = parser.parse_args(argv)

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
        user = create_user(args.email, password, args.admin)
    except ValueError as exc:
        print(f"erreur : {exc}", file=sys.stderr)
        return 2
    except IntegrityError:
        print("erreur : un utilisateur existe déjà avec cet e-mail", file=sys.stderr)
        return 1
    print(f"utilisateur créé : {user.id} {user.email}{' (admin)' if user.is_admin else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
