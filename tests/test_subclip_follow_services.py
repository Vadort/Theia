"""Chaque service qui écrit en base charge le suivi des subclips : le service `workflow` archivait un média sans que ses subclips le sachent."""
import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["mam.models", "mam.workflows.engine", "mam.indexer.worker", "mam.transcoder.worker", "mam.ingest.recorder", "mam.api.main", "mam.guardian"])
def test_subclips_follow_their_parent_in_every_service(module):
    code = (f"import {module}\nfrom sqlalchemy import event\nfrom sqlalchemy.orm import Session\nimport sys\n"
            "m = sys.modules.get('mam.subclips')\nassert m and event.contains(Session, 'before_flush', m._follow_parent)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-500:]
