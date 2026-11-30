from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from mam import cli
from mam.auth import verify_password
from mam.db import Base
from mam.models import User


def test_create_admin_from_env(monkeypatch, capsys):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(cli, "get_session", Session)
    monkeypatch.setenv("MAM_NEW_USER_PASSWORD", "mot de passe solide")
    assert cli.main(["create-user", "Admin@Example.org", "--admin"]) == 0
    assert cli.main(["create-user", "admin@example.org"]) == 1  # déjà existant
    monkeypatch.setenv("MAM_NEW_USER_PASSWORD", "court")
    assert cli.main(["create-user", "x@example.org"]) == 2
    with Session() as s:
        user = s.query(User).one()
    assert user.email == "admin@example.org" and user.is_admin
    assert verify_password("mot de passe solide", user.password_hash)
    assert "mot de passe solide" not in capsys.readouterr().out
    monkeypatch.setenv("MAM_NEW_USER_PASSWORD", "mot de passe solide")
    assert cli.main(["create-user", "Regie_01"]) == 0                       # identifiant sans « @ », sans e-mail
    assert cli.main(["create-user", "régie"]) == 2                          # identifiant invalide
    with Session() as s:
        regie = s.query(User).filter_by(username="regie_01").one()
    assert regie.email is None
