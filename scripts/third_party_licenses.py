"""Tableau Markdown des dépendances Python de requirements.lock et de leurs licences (THIRD_PARTY.md, § 2).

Lit les métadonnées des paquets installés : à lancer avec le Python de l'environnement du projet
(`.venv/bin/python scripts/third_party_licenses.py`). Aucune dépendance supplémentaire.
"""
import importlib.metadata as md
import re
import sys
from pathlib import Path

LOCK = Path(__file__).resolve().parents[1] / "requirements.lock"
NORMALIZE = {
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0", "MIT License": "MIT", "Apache Software License": "Apache-2.0",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0", "LGPL-3.0-only": "LGPL-3.0",
    "3-Clause BSD License": "BSD-3-Clause", "BSD License; Apache Software License": "Apache-2.0 OR BSD-3-Clause",
    "Apache Software License; MIT License": "Apache-2.0 OR MIT",
}


def locked() -> list[tuple[str, str]]:
    return [m.groups() for line in LOCK.read_text().splitlines()
            if (m := re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", line))]


def license_of(name: str) -> str:
    try:
        meta = md.metadata(name)
    except md.PackageNotFoundError:
        return "? (paquet non installé)"
    lic = meta.get("License-Expression") or "; ".join(
        c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License"))
    lic = lic or (meta.get("License") or "?").strip().splitlines()[0][:60]
    return NORMALIZE.get(lic, lic)


def main() -> int:
    print("| Paquet | Version | Licence |\n|---|---|---|")
    missing = 0
    for name, version in sorted(locked(), key=lambda r: r[0].lower()):
        lic = license_of(name)
        missing += lic.startswith("?")
        print(f"| {md.metadata(name)['Name'] if not lic.startswith('?') else name} | {version} | {lic} |")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
