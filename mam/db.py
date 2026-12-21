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
                "pool_timeout": settings.db_pool_timeout,
                # Swarm : le réseau overlay (IPVS) oublie une connexion TCP inactive depuis 15 min et la coupe à sa
                # reprise (« server closed the connection unexpectedly », constaté sur l'ingest du worker). Connexions
                # renouvelées avant ce délai, et sondes TCP qui les gardent actives et détectent une coupure.
                "pool_recycle": 600,
                # tcp_user_timeout : données envoyées sans accusé de réception pendant 30 s → connexion coupée (erreur,
                # nouvel essai) ; sans lui, après une coupure réseau (Wi-Fi du manager) une requête en vol attend la
                # fin des retransmissions TCP (~15 min) et bloque le fil (travaux média figés, constaté en production).
                # Les sondes keepalive ne couvrent que les connexions inactives.
                # connect_timeout 10 s (5 s auparavant) : un worker saturé (charge 30 sur 4 cœurs, test de charge)
                # n'ouvrait pas sa connexion à temps (ConnectionTimeout dans les boucles du transcoder).
                # idle_in_transaction_session_timeout (côté serveur, 5 min) : une transaction restée ouverte sans activité
                # — client coupé du réseau — est annulée et ses verrous libérés. Sinon PostgreSQL la garde (~15 min et
                # plus) et tout autre service qui écrit sur les mêmes lignes attend (étapes de workflow verrouillées par
                # le moteur coupé : résultats des travaux média bloqués, constaté en production).
                "connect_args": {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 60,
                                 "keepalives_interval": 10, "keepalives_count": 5, "tcp_user_timeout": 30000,
                                 "options": "-c idle_in_transaction_session_timeout=300000"}}
    pool.setdefault("connect_args", {"connect_timeout": 10})
    return create_engine(settings.database_url, pool_pre_ping=True,
                         json_serializer=lambda obj: json.dumps(obj, ensure_ascii=False), **pool)


# Détection des changements de droits (nouvelle version du cache des droits) : enregistrée dans tout processus qui
# ouvre la base, y compris les workers et la CLI qui ne chargent pas mam.permissions.
import mam.rights_cache  # noqa: E402,F401


def get_session() -> Session:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)()
