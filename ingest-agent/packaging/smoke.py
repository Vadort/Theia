"""Essai d'un agent installé : le lance, décharge une fausse carte, compare les copies. Usage : smoke.py PROGRAMME [PROGRAMME_CONSOLE]"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def main(agent: str, console: str) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp).resolve()
        clip = tmp / "carte" / "DCIM" / "100 é" / "CLIP 1.MP4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(os.urandom(9_000_000))
        dests = [tmp / "d1", tmp / "d2"]
        for d in dests:
            d.mkdir()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        conf = tmp / "config.toml"
        conf.write_text(f"destinations = {json.dumps([str(d) for d in dests])}\nport = {port}\ndata = {json.dumps(str(tmp / 'data'))}\n", encoding="utf-8")
        process = subprocess.Popen([agent, "--config", str(conf), "serve"])
        try:
            def get(path: str) -> bytes:
                return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5).read()

            def wait(ready, what: str) -> None:
                end = time.time() + 40
                while time.time() < end:
                    try:
                        if ready():
                            return
                    except OSError:
                        pass
                    time.sleep(0.2)
                raise SystemExit(f"échec : {what}")
            wait(lambda: b"Theia Ingest" in get("/"), "l'agent ne répond pas")
            subprocess.run([console, "--config", str(conf), "offload", str(tmp / "carte"), "--name", "Essai"], check=True, timeout=30)
            wait(lambda: json.loads(get("/api/state"))["jobs"][0]["copy_state"] == "done", "copie non terminée")
            for d in dests:
                assert next(d.rglob("CLIP 1.MP4")).read_bytes() == clip.read_bytes(), d
        finally:
            process.terminate()
            process.wait(20)
    print("essai réussi")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[-1])
