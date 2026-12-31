"""Réglages : un fichier TOML, et le token de Theia à part (variable d'environnement ou fichier)."""
import json
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK = ("127.0.0.1", "localhost")
DEFAULT_PORT = 8765


class ConfigError(Exception):
    pass


class Missing(ConfigError):
    """Pas encore de réglages : l'interface les demandera."""


def config_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "theia-ingest"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "theia-ingest"


def data_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "theia-ingest"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "theia-ingest"


@dataclass
class Config:
    destinations: list[Path]
    data: Path
    port: int = DEFAULT_PORT
    sources: list[Path] = field(default_factory=list)
    theia_url: str | None = None
    theia_token: str | None = field(default=None, repr=False)
    theia_account: str | None = None           # affiché dans l'interface

    @property
    def clear_text(self) -> bool:
        """Le token passerait en clair sur le réseau."""
        url = urlsplit(self.theia_url or "")
        return url.scheme == "http" and url.hostname not in LOOPBACK


def _paths(raw: dict, key: str) -> list[Path]:
    values = raw.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise ConfigError(f"« {key} » doit être une liste de dossiers")
    paths = [Path(v).expanduser() for v in values]
    for p in paths:
        if not p.is_absolute():
            raise ConfigError(f"« {key} » : chemin absolu attendu ({p})")
    return paths


def load(path: Path | None = None) -> Config:
    path = path or config_dir() / "config.toml"
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Missing(f"fichier de configuration absent : {path} (modèle : config.example.toml)") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} illisible : {exc}") from exc
    destinations = _paths(raw, "destinations")
    port = raw.get("port", DEFAULT_PORT)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("« port » : nombre entre 1 et 65535 attendu")
    theia = raw.get("theia", {})
    if not isinstance(theia, dict):
        raise ConfigError("« theia » doit être une section [theia]")
    url, token = theia.get("url"), None
    if url:
        token = os.environ.get("THEIA_TOKEN")
        if not token:
            token_file = Path(theia.get("token_file") or path.parent / "token").expanduser()
            try:
                token = token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ConfigError(f"token de Theia introuvable : THEIA_TOKEN ou {token_file} ({exc.strerror})") from exc
    data = Path(raw["data"]).expanduser() if raw.get("data") else data_dir()
    return build(destinations, data, port, _paths(raw, "sources"), url or None, token, str(theia.get("account") or "") or None)


def build(destinations: list[Path], data: Path, port: int, sources: list[Path], url: str | None, token: str | None,
          account: str | None = None) -> Config:
    """Contrôles communs au fichier et à l'interface."""
    if not destinations:
        raise ConfigError("« destinations » : au moins un dossier de copie est nécessaire")
    if len({os.path.realpath(p) for p in destinations}) != len(destinations):
        raise ConfigError("« destinations » : deux fois le même dossier")
    if not url:
        return Config(destinations, data, port, sources)
    try:
        parts = urlsplit(url)
        good = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0 and not parts.username and not parts.query
    except (ValueError, AttributeError, TypeError):
        good = False
    if not good:
        raise ConfigError("adresse de Theia : http(s)://nom-du-serveur attendu")
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ConfigError("token de Theia vide ou mal formé")
    return Config(destinations, data, port, sources, url.rstrip("/"), token, account)


def save(path: Path, cfg: Config) -> None:
    """Écrit les réglages faits dans l'interface. Le token va dans un fichier à part, lisible par son seul propriétaire."""
    def text(value: object) -> str:
        return json.dumps(str(value), ensure_ascii=False).replace("\x7f", "\\u007f")     # chaîne JSON = chaîne TOML

    def paths(values: list[Path]) -> str:
        return "[" + ", ".join(text(v) for v in values) + "]"
    lines = ["# Écrit par l'interface de theia-ingest (page Réglages).", f"destinations = {paths(cfg.destinations)}", f"sources = {paths(cfg.sources)}",
             f"port = {cfg.port}", f"data = {text(cfg.data)}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if cfg.theia_url:
        _write_private(path.parent / "token", cfg.theia_token + "\n")
        lines += ["", "[theia]", f"url = {text(cfg.theia_url)}", f"account = {text(cfg.theia_account or '')}"]
    _write_private(path, "\n".join(lines) + "\n")


def _write_private(path: Path, content: str) -> None:
    temp = path.with_name(path.name + ".new")
    temp.unlink(missing_ok=True)
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(temp, path)
