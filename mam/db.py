"""Configuration SQLAlchemy / PostgreSQL."""
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from mam.config import get_settings


class Base(DeclarativeBase):
    pass


@lru_cache
def get_engine() -> Engine:
    """Engine unique par processus, créé à la première utilisation (DATABASE_URL)."""
    return create_engine(get_settings().database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5})


def get_session() -> Session:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)()
