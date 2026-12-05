"""Pool de connexions PostgreSQL réglable (DB_POOL_SIZE, DB_MAX_OVERFLOW) et limite du serveur dans les piles."""
from pathlib import Path

import pytest

from mam.config import get_settings
from mam.db import get_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh(monkeypatch):
    def make(url, **env):
        monkeypatch.setenv("DATABASE_URL", url)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        for f in (get_settings, get_engine):
            if hasattr(f, "cache_clear"):
                f.cache_clear()
        return get_engine()
    yield make
    for f in (get_settings, get_engine):
        if hasattr(f, "cache_clear"):
            f.cache_clear()


def test_default_pool_unchanged(fresh, monkeypatch):
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    monkeypatch.delenv("DB_MAX_OVERFLOW", raising=False)
    engine = fresh("postgresql+psycopg://u:p@127.0.0.1:1/x")          # aucune connexion ouverte ici
    assert engine.pool.size() == 5 and engine.pool._max_overflow == 10   # valeurs SQLAlchemy d'avant


def test_pool_from_environment(fresh):
    engine = fresh("postgresql+psycopg://u:p@127.0.0.1:1/x", DB_POOL_SIZE="3", DB_MAX_OVERFLOW="2")
    assert engine.pool.size() == 3 and engine.pool._max_overflow == 2


def test_sqlite_ignores_pool_settings(fresh):
    assert fresh("sqlite://", DB_POOL_SIZE="3", DB_MAX_OVERFLOW="2").dialect.name == "sqlite"


@pytest.mark.parametrize("path", ["docker-compose.yml", "deploy/swarm/stack.yml"])
def test_postgres_max_connections_configurable(path):
    assert '"max_connections=${POSTGRES_MAX_CONNECTIONS:-200}"' in (ROOT / path).read_text()
