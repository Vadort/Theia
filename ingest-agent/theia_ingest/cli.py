"""Ligne de commande : `serve` lance l'agent, `open` ouvre aussi son interface ; `offload` et `status` parlent à l'agent déjà lancé."""
import argparse
import http.client
import json
import logging
import logging.handlers
import os
import shutil
import signal
import sys
import threading
import webbrowser
from pathlib import Path

from theia_ingest import __version__, config
from theia_ingest.agent import Agent, client
from theia_ingest.theia import TheiaError
from theia_ingest.web import HEADER, Server

FORMAT = "%(asctime)s %(levelname)s %(message)s"


def _running(port: int) -> bool:
    """Un agent répond déjà sur ce port."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/api/state")
        return conn.getresponse().getheader("Server", "").startswith("theia-ingest")
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _browse(port: int) -> None:
    # Le navigateur ne doit pas hériter des bibliothèques embarquées dans la version installée (PyInstaller).
    if getattr(sys, "frozen", False) and sys.platform == "linux":
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)
        if original:
            os.environ["LD_LIBRARY_PATH"] = original
    webbrowser.open(f"http://127.0.0.1:{port}/")


def serve(path: Path, cfg: config.Config | None, browse: bool = False) -> int:
    agent = Agent(path, cfg)
    if browse and _running(agent.port):
        _browse(agent.port)
        return 0
    log = logging.getLogger("theia_ingest")
    agent.data.mkdir(parents=True, exist_ok=True)
    journal = logging.handlers.RotatingFileHandler(agent.data / "agent.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    journal.setFormatter(logging.Formatter(FORMAT))
    logging.getLogger().addHandler(journal)
    try:
        server = Server(agent.port, agent)     # le port sert aussi de verrou : un seul agent à la fois
    except OSError as exc:
        log.error("port %d indisponible, l'agent tourne peut-être déjà : %s", agent.port, exc.strerror)
        return 1
    agent.start()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: threading.Thread(target=server.shutdown).start())
    log.info("agent prêt : http://127.0.0.1:%d%s", server.server_port, "" if cfg else " (réglages à faire dans l'interface)")
    if browse:
        _browse(agent.port)
    try:
        server.serve_forever()
    finally:
        log.info("arrêt en cours")
        server.server_close()
        agent.stop()
    return 0


def check(cfg: config.Config) -> int:
    ok = True
    for d in cfg.destinations:
        good = d.is_dir() and os.access(d, os.W_OK)
        ok &= good
        print(f"{'ok    ' if good else 'ERREUR'} {d}" + (f" : {shutil.disk_usage(d).free / 1e9:.0f} Go libres" if good else " : absent ou non modifiable"))
    theia = client(cfg)
    if theia is None:
        print("--     Theia non configuré : copie seule")
        return 0 if ok else 1
    try:
        name, folders = theia.me().get("username"), theia.folders()
        ok &= bool(folders)
        print(f"{'ok    ' if folders else 'ERREUR'} Theia : {name}, dépôt possible dans {len(folders)} dossier(s)")
    except TheiaError as exc:
        ok = False
        print(f"ERREUR {exc}")
    return 0 if ok else 1


def _ask(cfg: config.Config, method: str, path: str, body: dict | None = None) -> dict | None:
    conn = http.client.HTTPConnection("127.0.0.1", cfg.port, timeout=300)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json", HEADER: "1"})
        answer = conn.getresponse()
        data = json.loads(answer.read())
    except (OSError, http.client.HTTPException, ValueError):
        print("l'agent ne répond pas : lancez « theia-ingest serve »", file=sys.stderr)
        return None
    finally:
        conn.close()
    if answer.status >= 400:
        print(data.get("error", "erreur"), file=sys.stderr)
        return None
    return data


def offload(cfg: config.Config, args: argparse.Namespace) -> int:
    metadata = {}
    for item in args.meta:
        key, sep, value = item.partition("=")
        if not sep:
            print(f"--meta attend CLÉ=VALEUR : {item}", file=sys.stderr)
            return 2
        metadata[key] = value
    made = _ask(cfg, "POST", "/api/jobs", {"source": os.path.abspath(args.source), "name": args.name, "theia_folder": args.folder,
                                           "metadata": metadata, "clips": "all" if args.all else args.clip, "force": args.force})
    if made:
        print(f"déchargement n° {made['id']} en file")
    return 0 if made else 1


def status(cfg: config.Config) -> int:
    state = _ask(cfg, "GET", "/api/state")
    if state is None:
        return 1
    for j in state["jobs"]:
        print(f"{j['id']:>4}  {j['name'][:40]:<40}  copie {j['copy_state']} {j['files_copied']}/{j['files']}"
              f"  envoi {j['upload_state']} {j['medias_sent']}/{j['medias']}" + (f"  ({j['error']})" if j["error"] else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="theia-ingest", description="Décharge les cartes caméra, vérifie les copies et envoie les médias à Theia.")
    parser.add_argument("--config", type=Path, help="fichier de configuration (défaut : config.toml du dossier de configuration)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("open", help="ouvrir l'interface, en lançant l'agent s'il ne tourne pas (par défaut)")
    commands.add_parser("serve", help="lancer l'agent et son interface web")
    commands.add_parser("check", help="vérifier les disques et la connexion à Theia")
    commands.add_parser("status", help="état des déchargements")
    off = commands.add_parser("offload", help="décharger une carte ou un dossier")
    off.add_argument("source")
    off.add_argument("--name", required=True, help="nom du tournage ou de la carte")
    off.add_argument("--folder", help="identifiant du dossier Theia (défaut : INGEST)")
    off.add_argument("--meta", action="append", default=[], metavar="CLÉ=VALEUR")
    off.add_argument("--clip", action="append", default=[], metavar="FICHIER", help="clip à envoyer à Theia, chemin relatif à la carte (répétable)")
    off.add_argument("--all", action="store_true", help="envoyer tous les clips à Theia (par défaut : aucun)")
    off.add_argument("--force", action="store_true", help="même si ce contenu a déjà été déchargé")
    if sys.stderr is None:                     # version Windows sans console
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format=FORMAT)
    path, command = args.config or config.config_dir() / "config.toml", args.command or "open"
    try:
        cfg = config.load(path)
    except config.ConfigError as exc:
        if command not in ("open", "serve") or not isinstance(exc, config.Missing):
            print(exc, file=sys.stderr)
            return 2
        cfg = None
    if command in ("open", "serve"):
        return serve(path, cfg, browse=command == "open")
    if command == "offload":
        return offload(cfg, args)
    return {"check": check, "status": status}[command](cfg)
