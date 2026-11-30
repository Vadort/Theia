"""Tests de migration sur un vrai PostgreSQL (ignorés si TEST_DATABASE_URL absent)."""
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from mam.db import Base, get_engine

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL non défini")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def alembic_cfg(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    get_engine.cache_clear()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.downgrade(cfg, "base")
    yield cfg
    command.downgrade(cfg, "base")


def test_upgrade_and_downgrade(alembic_cfg):
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(URL)
    assert {"assets", "derivatives", "search_outbox", "users", "sessions", "api_tokens", "folders", "folder_grants", "audit_events"} <= set(inspect(engine).get_table_names())
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO assets (id, title, filename, mime_type, size_bytes, storage_key) "
            "VALUES (gen_random_uuid(), 't', 'f.mp4', 'video/mp4', 1, 'k')"
        ))
        assert conn.execute(text("SELECT status FROM assets")).scalar() == "pending"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version FROM assets")).scalar() == 1
    command.downgrade(alembic_cfg, "0005")
    assert not {"folders", "folder_grants", "audit_events"} & set(inspect(engine).get_table_names())
    command.downgrade(alembic_cfg, "0004")
    assert "api_tokens" not in inspect(engine).get_table_names()
    command.downgrade(alembic_cfg, "0003")
    assert not {"users", "sessions"} & set(inspect(engine).get_table_names())
    command.downgrade(alembic_cfg, "0002")
    assert "search_outbox" not in inspect(engine).get_table_names()
    command.downgrade(alembic_cfg, "0001")
    assert "derivatives" not in inspect(engine).get_table_names()
    command.downgrade(alembic_cfg, "base")
    assert "assets" not in inspect(engine).get_table_names()
    engine.dispose()


def test_model_matches_migration(alembic_cfg):
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(URL)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


def test_backfill_outbox_for_existing_assets(alembic_cfg):
    command.upgrade(alembic_cfg, "0002")
    engine = create_engine(URL)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO assets (id, title, filename, mime_type, size_bytes, storage_key) "
            "VALUES (gen_random_uuid(), 't', 'f.mp4', 'video/mp4', 1, 'k')"
        ))
    command.upgrade(alembic_cfg, "0003")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM search_outbox")).scalar() == 1
    engine.dispose()


def test_existing_assets_moved_to_default_folder(alembic_cfg):
    command.upgrade(alembic_cfg, "0005")
    engine = create_engine(URL)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO assets (id, title, filename, mime_type, size_bytes, storage_key) "
            "VALUES (gen_random_uuid(), 't', 'f.mp4', 'video/mp4', 1, 'k')"
        ))
    command.upgrade(alembic_cfg, "0006")
    with engine.connect() as conn:
        name = conn.execute(text(
            "SELECT f.name FROM assets a JOIN folders f ON f.id = a.folder_id")).scalar()
    engine.dispose()
    assert name == "Médias"


def test_0026_existing_accounts_keep_their_identifier(alembic_cfg):
    """Avant 0026, l'e-mail était l'identifiant : après la migration, chaque compte a pour identifiant son e-mail
    (minuscules), l'e-mail est conservé et devient facultatif ; le retour arrière n'en perd aucun."""
    command.upgrade(alembic_cfg, "0025")
    engine = create_engine(URL)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email, password_hash) VALUES (gen_random_uuid(), 'Chef@Example.org', 'h')"))
    command.upgrade(alembic_cfg, "head")
    with engine.begin() as conn:
        assert conn.execute(text("SELECT username, email FROM users")).one() == ("chef@example.org", "Chef@Example.org")
        conn.execute(text("INSERT INTO users (id, username, password_hash) VALUES (gen_random_uuid(), 'regie', 'h')"))
        with pytest.raises(Exception):
            with conn.begin_nested():
                conn.execute(text("INSERT INTO users (id, username, password_hash) VALUES (gen_random_uuid(), 'regie', 'h')"))
    command.downgrade(alembic_cfg, "0025")
    with engine.connect() as conn:
        assert sorted(conn.execute(text("SELECT email FROM users")).scalars()) == ["Chef@Example.org", "regie"]
    engine.dispose()
