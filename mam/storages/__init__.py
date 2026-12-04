"""Stockages réseau SMB/NFS : validation et commande de montage (spec), accès aux fichiers indexés en
place (files), indexation et réconciliation (scanner), service de montage privilégié (mounter)."""

MOUNTER_HEARTBEAT_KEY = "mam:storage-mounter:heartbeat"


def node_heartbeat_key(node: str) -> str:
    """Battement de cœur du service de montage d'un nœud (Swarm à plusieurs nœuds)."""
    return f"{MOUNTER_HEARTBEAT_KEY}:node:{node}"
