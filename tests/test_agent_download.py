"""Installeurs de l'agent d'ingest livrés avec Theia."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_installers_are_served_and_up_to_date(ctx):
    client = ctx[0]
    items = client.get("/integrations/ingest-agent").json()
    assert {"windows", "linux"} <= {i["system"] for i in items}
    current = re.search(r'"(.+)"', (ROOT / "ingest-agent/theia_ingest/__init__.py").read_text().split("__version__")[1])[1]
    assert {i["version"] for i in items} == {current}, "installeurs à refaire (ingest-agent/docs/installation.md)"
    for i in items:
        assert i["beta"] == (i["system"] == "macos")
        r = client.get(f"/integrations/ingest-agent/{i['filename']}")
        assert r.status_code == 200 and len(r.content) == i["size_bytes"]
        assert r.content.startswith(b"MZ" if i["system"] == "windows" else b"\x1f\x8b" if i["filename"].endswith(".gz") else b"xar!")
        assert i["filename"] in r.headers["content-disposition"]


def test_nothing_else_is_served(ctx):
    for name in ("rien.exe", "..%2Fadobe%2Fcore.js", "theia-ingest-9.9.9-windows-x64-setup.exe"):
        assert ctx[0].get(f"/integrations/ingest-agent/{name}").status_code == 404
