"""Configuration SQLAlchemy / PostgreSQL."""
import json
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from mam.config import get_settings


class Base(DeclarativeBase):
    pass


@lru_cache
def get_engine() -> Engine:
    """Engine unique par processus, créé à la première utilisation (DATABASE_URL)."""
    # JSON en UTF-8 lisible (« é » plutôt que « \u00e9 ») : la recherche de repli SQL compare le texte des valeurs.
    settings = get_settings()
    pool = {}
    if settings.database_url.startswith("postgresql"):   # pool réglable (DB_POOL_SIZE / DB_MAX_OVERFLOW)
        pool = {"pool_size": settings.db_pool_size, "max_overflow": settings.db_max_overflow,
                "pool_timeout": settings.db_pool_timeout}
    return create_engine(settings.database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5},
                         json_serializer=lambda obj: json.dumps(obj, ensure_ascii=False), **pool)


def get_session() -> Session:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)()
