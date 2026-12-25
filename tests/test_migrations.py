"""Tests de migration sur un vrai PostgreSQL (ignorés si TEST_DATABASE_URL absent)."""
import os
import re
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


def test_0029_existing_assets_get_a_unique_code(alembic_cfg):
    """Les assets existants reçoivent un ID de 6 caractères A-Z/0-9, distincts ; une insertion SQL directe en reçoit
    un aussi (valeur par défaut PostgreSQL) ; un doublon est refusé ; le retour arrière retire la colonne."""
    command.upgrade(alembic_cfg, "0028")
    engine = create_engine(URL)
    with engine.begin() as conn:
        for i in range(50):
            conn.execute(text("INSERT INTO assets (id, title, filename, mime_type, size_bytes, storage_key) "
                              "VALUES (gen_random_uuid(), 't', 'f.mp4', 'video/mp4', 1, :k)"), {"k": f"k{i}"})
    command.upgrade(alembic_cfg, "0029")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO assets (id, title, filename, mime_type, size_bytes, storage_key) "
                          "VALUES (gen_random_uuid(), 't', 'f.mp4', 'video/mp4', 1, 'direct')"))
        codes = list(conn.execute(text("SELECT code FROM assets")).scalars())
        assert len(codes) == 51 == len(set(codes)) and all(re.fullmatch(r"[A-Z0-9]{6}", c) for c in codes)
        with pytest.raises(Exception):
            with conn.begin_nested():
                conn.execute(text("INSERT INTO assets (id, code, title, filename, mime_type, size_bytes, storage_key) "
                                  "VALUES (gen_random_uuid(), :c, 't', 'f.mp4', 'video/mp4', 1, 'dup')"), {"c": codes[0]})
    command.downgrade(alembic_cfg, "0028")
    assert "code" not in {c["name"] for c in inspect(engine).get_columns("assets")}
    engine.dispose()


def test_0030_existing_accounts_keep_their_access(alembic_cfg):
    """Comptes ordinaires existants : droits équivalents à leur accès d'avant ; administrateurs : aucune ligne (ils ont
    tout). Retour arrière : tables supprimées."""
    from mam.capabilities import DEFAULT_CAPABILITIES
    command.upgrade(alembic_cfg, "0029")
    engine = create_engine(URL)
    with engine.begin() as conn:
        for name, admin in (("ops", False), ("chef", True)):
            conn.execute(text("INSERT INTO users (id, username, password_hash, is_active, is_admin) "
                              "VALUES (gen_random_uuid(), :n, 'x', true, :a)"), {"n": name, "a": admin})
    command.upgrade(alembic_cfg, "0030")
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT u.username, c.capability FROM user_capabilities c "
                                 "JOIN users u ON u.id = c.user_id")).all()
    assert {r[0] for r in rows} == {"ops"} and {r[1] for r in rows} == DEFAULT_CAPABILITIES
    command.downgrade(alembic_cfg, "0029")
    assert not {"user_capabilities", "group_capabilities"} & set(inspect(engine).get_table_names())
    engine.dispose()


def test_0031_send_targets_tables(alembic_cfg):
    """Tables des stockages choisis pour « Send to » créées vides, supprimées au retour arrière."""
    command.upgrade(alembic_cfg, "0031")
    engine = create_engine(URL)
    assert {"user_send_targets", "group_send_targets"} <= set(inspect(engine).get_table_names())
    command.downgrade(alembic_cfg, "0030")
    assert not {"user_send_targets", "group_send_targets"} & set(inspect(engine).get_table_names())
    engine.dispose()


def _upgrade_process():
    """« alembic upgrade head » dans un processus séparé, comme une copie de l'API qui démarre."""
    import subprocess
    import sys
    return subprocess.Popen([sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "upgrade", "head"],
                            cwd=ROOT, env={**os.environ, "DATABASE_URL": URL}, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def _head(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def test_0061_existing_send_to_bricks_keep_sending_the_original(alembic_cfg):
    import json
    command.upgrade(alembic_cfg, "0060")
    engine = create_engine(URL)
    graph = {"nodes": [{"id": "t", "brick": "manual", "params": {}}, {"id": "s", "brick": "send.to", "params": {"pad": True}}], "edges": []}
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO workflows (id, name, trigger, graph) VALUES (gen_random_uuid(), 'w', '{}', :g)"), {"g": json.dumps(graph)})
    command.upgrade(alembic_cfg, "head")
    with engine.connect() as conn:
        nodes = conn.execute(text("SELECT graph FROM workflows")).scalar()["nodes"]
        assert nodes[1]["params"] == {"pad": True, "source": "original"} and nodes[0]["params"] == {}
    engine.dispose()


def test_concurrent_upgrades_from_several_api_copies(alembic_cfg):
    """Plusieurs copies de l'API démarrées ensemble (Swarm --replicas) : une seule migre, toutes réussissent."""
    from alembic.script import ScriptDirectory
    procs = [_upgrade_process() for _ in range(3)]
    outs = [p.communicate(timeout=180)[0] for p in procs]
    assert all(p.returncode == 0 for p in procs), "\n---\n".join(outs)
    engine = create_engine(URL)
    assert _head(engine) == ScriptDirectory.from_config(alembic_cfg).get_current_head()
    engine.dispose()


def test_upgrade_waits_for_lock_held_by_another_copy(alembic_cfg):
    """Verrou tenu (migration en cours ailleurs) : l'upgrade attend, sans rien modifier, puis migre une fois libéré."""
    import time
    # Clé lue dans migrations/env.py sans l'exécuter (le module lance la migration à l'import).
    key = int(re.search(r"MIGRATION_LOCK_KEY = ([0-9_]+)", (ROOT / "migrations/env.py").read_text()).group(1))
    holder = create_engine(URL).connect()
    holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": key})
    holder.commit()
    proc = _upgrade_process()
    try:
        time.sleep(3)
        assert proc.poll() is None                                   # bloqué sur le verrou
        engine = create_engine(URL)
        assert _head(engine) is None                                 # rien de migré pendant l'attente
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        holder.commit()
        holder.close()
    out = proc.communicate(timeout=180)[0]
    assert proc.returncode == 0, out
    assert "attente de sa fin" in out
    assert _head(engine) is not None
    with engine.connect() as conn:                                   # verrou rendu après la migration
        assert conn.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")).scalar() == 0
    engine.dispose()
