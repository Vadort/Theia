"""Secrets fournis sous forme de fichiers (Docker Swarm : /run/secrets/…).

Pour chaque variable `NOM_FILE` pointant vers un fichier de /run/secrets, `NOM` reçoit le contenu du fichier
(sans le retour à la ligne final), sauf si `NOM` est déjà définie. Le reste du code lit donc les secrets comme
des variables d'environnement, sans les voir apparaître dans la définition des services (`docker service inspect`).
Appelé à l'import du paquet `mam` : s'applique à tous les points d'entrée (API, workers, CLI, Alembic).
"""
import os

SECRETS_DIR = "/run/secrets/"
MAX_BYTES = 64 * 1024


def load(environ=os.environ, secrets_dir: str = SECRETS_DIR) -> list[str]:
    """Charge les secrets ; renvoie les noms des variables définies (jamais leurs valeurs)."""
    loaded = []
    for key, path in list(environ.items()):
        if not key.endswith("_FILE") or len(key) <= 5:
            continue
        name = key[:-5]
        if environ.get(name):
            continue
        real = os.path.realpath(path)
        if not real.startswith(os.path.realpath(secrets_dir)) or not os.path.isfile(real):
            continue
        with open(real, encoding="utf-8") as f:
            value = f.read(MAX_BYTES + 1)
        if len(value) > MAX_BYTES:
            continue
        environ[name] = value.rstrip("\r\n")
        loaded.append(name)
    return loaded
