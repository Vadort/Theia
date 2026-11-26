"""Les dépendances de l'image sont épinglées (requirements.lock, utilisé par le Dockerfile)."""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _name(spec: str) -> str:
    return re.split(r"[<>=!\[ ;]", spec, maxsplit=1)[0].lower().replace("_", "-")


def test_every_runtime_dependency_is_pinned():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    pinned = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, version = line.partition("==")
            assert version, f"ligne non épinglée : {line}"
            pinned[name.lower().replace("_", "-")] = version
    missing = [d for d in deps if _name(d) not in pinned]
    assert not missing, f"dépendances absentes de requirements.lock : {missing}"


def test_dockerfile_uses_lock():
    """Dépendances installées exactement depuis le fichier épinglé, puis le projet sans résolution de dépendances
    (toute dépendance de pyproject doit donc figurer dans requirements.lock : test ci-dessus)."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "pip install -r requirements.lock" in dockerfile and "pip install --no-deps ." in dockerfile
