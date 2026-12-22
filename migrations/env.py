import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from mam.config import get_settings
from mam import models  # noqa: F401  (enregistre les tables)
from mam.db import Base, failover_args

config = context.config
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))   # « % » : interpolation de configparser
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)  # ne pas couper mam.audit & co.

target_metadata = Base.metadata
log = logging.getLogger("alembic.env")

# Verrou consultatif PostgreSQL (clé fixe, propre à Theia) : plusieurs copies de l'API démarrées ensemble (Swarm,
# --replicas N) lancent chacune « alembic upgrade head » ; une seule migre, les autres attendent puis constatent
# que la base est à jour. Verrou de session : libéré à la fin, ou à la fermeture de la connexion si le processus
# s'arrête. Sans effet avec une seule copie (Compose) : pris et rendu aussitôt.
MIGRATION_LOCK_KEY = 7_468_656_961  # valeur arbitraire, réservée aux migrations de Theia


def run_migrations_offline() -> None:
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = engine_from_config(config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.", poolclass=pool.NullPool,
                                connect_args=failover_args(config.get_main_option("sqlalchemy.url")))
    with engine.connect() as connection:
        locked = connection.dialect.name == "postgresql"
        if locked:
            if not connection.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY}).scalar():
                log.info("migration en cours dans une autre copie de l'API : attente de sa fin")
                connection.execute(text("SELECT pg_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY})
            connection.commit()  # le verrou de session survit à la transaction ; les migrations ont la leur
        try:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if locked:
                if connection.in_transaction():
                    connection.rollback()  # migration en échec : sa transaction est annulée avant de rendre le verrou
                connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY})
                connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
