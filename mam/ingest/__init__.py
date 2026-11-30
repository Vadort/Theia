"""Couche d'ingest : connecteurs interchangeables (mam.ingest.connectors) et service d'enregistrement
(mam.ingest.recorder), séparés de l'API et des workers de transcodage."""

# Battement de cœur du service d'enregistrement (Redis) : l'API signale « hors ligne » s'il cesse.
HEARTBEAT_KEY = "mam:ingest:heartbeat"
# Capacités du service d'ingest par protocole (JSON {protocole: {available, reason}}), écrites avec le battement de cœur.
CAPABILITIES_KEY = "mam:ingest:capabilities"
