"""THIRD_PARTY.md doit lister chaque dépendance Python épinglée, et le NOTICE renvoyer vers lui."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_locked_dependency_is_listed():
    listed = {m.group(1).lower().replace("_", "-")
              for m in re.finditer(r"^\| ([A-Za-z0-9_.\-]+) \| ", (ROOT / "THIRD_PARTY.md").read_text(), re.M)}
    locked = {m.group(1).lower().replace("_", "-")
              for m in re.finditer(r"^([A-Za-z0-9_.\-]+)==", (ROOT / "requirements.lock").read_text(), re.M)}
    assert locked - listed == set(), "dépendances absentes de THIRD_PARTY.md (scripts/third_party_licenses.py)"


def test_vendored_swagger_ui_keeps_its_license_and_notice():
    swagger = ROOT / "mam" / "api" / "swagger"
    assert "Apache License" in (swagger / "LICENSE").read_text()
    assert "SmartBear" in (swagger / "NOTICE").read_text()
    assert "Swagger UI" in (ROOT / "NOTICE").read_text() and "THIRD_PARTY.md" in (ROOT / "NOTICE").read_text()
