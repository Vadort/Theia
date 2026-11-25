"""Couche d'ingest : connecteurs interchangeables (mam.ingest.connectors) et service d'enregistrement
(mam.ingest.recorder), séparés de l'API et des workers de transcodage."""

# Battement de cœur du service d'enregistrement (Redis) : l'API signale « hors ligne » s'il cesse.
HEARTBEAT_KEY = "mam:ingest:heartbeat"
