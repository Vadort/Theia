"""Langue de l'interface : tout texte affiché par les vues figure au catalogue anglais (locales/en.js).

En cas d'échec : `python scripts/i18n_extract.py --missing` liste les textes à traduire ; les ajouter avec
`--add` (voir docs/interface.md, « Langue de l'interface »)."""
import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("i18n_extract", ROOT / "scripts/i18n_extract.py")
i18n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(i18n)


def test_every_ui_text_is_translated():
    missing = i18n.missing()
    assert not missing, "textes sans traduction anglaise (scripts/i18n_extract.py --missing) :\n" + "\n".join(
        f"  {k}" for k in sorted(missing)[:30])


def test_extractor_merges_concatenations_and_templates():
    found = i18n.extract()
    assert found["Tableau de bord"] == "str"
    assert found["Supprimer « {0} » ?"] == "tpl"
    assert any(k.startswith("Version normalisée produite pour chaque vidéo") and k.endswith("le permet.") for k in found)
    assert not any(k.startswith("M9 4v5") for k in found)          # tracés SVG ignorés


def test_catalog_round_trip(tmp_path):
    header, cat = i18n.load_catalog()
    copy = tmp_path / "en.js"
    i18n.save_catalog(header, cat, copy)
    assert i18n.load_catalog(copy)[1] == cat


def test_ui_files_are_packaged():
    """Chaque fichier de l'interface est couvert par package-data (sinon absent de l'image Docker : 404)."""
    import fnmatch
    import tomllib
    root = pathlib.Path(__file__).resolve().parent.parent
    globs = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["mam"]
    static = root / "mam" / "ui" / "static"
    missing = [str(p.relative_to(root / "mam")) for p in static.rglob("*") if p.is_file()
               and not any(fnmatch.fnmatch(str(p.relative_to(root / "mam")), g) and
                           p.relative_to(root / "mam").parent == pathlib.Path(g).parent for g in globs)]
    assert not missing, f"fichiers de l'interface absents de package-data : {missing}"


def test_every_server_message_is_translated():
    """Messages du serveur affichés par l'interface (erreurs de l'API, états, raisons d'échec) : au catalogue aussi."""
    missing = i18n.missing_server()
    assert not missing, "messages du serveur sans traduction anglaise (scripts/i18n_extract.py --missing) :\n" + "\n".join(
        f"  {where}  {k}" for k, (_, where) in sorted(missing.items())[:30])


def test_server_extractor_skips_logs_docstrings_and_metrics():
    found = i18n.extract_server()
    assert "un groupe porte déjà ce nom" in found
    assert found["ffprobe a dépassé {0} s"][0] == "tpl"
    assert not any(where.startswith(("mam/metrics.py", "mam/cli.py", "mam/api/openapi.py")) for _, where in found.values())


def test_every_brick_text_is_translated():
    """Noms, aides, choix, sorties et variables des briques : l'extracteur saute les arguments `help` et `description`
    (documentation de l'API) et les mots sans accent ; ils restaient en français dans l'interface anglaise."""
    from mam.workflows import bricks
    texts: set[str] = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                if key == "choices" and isinstance(v, str):
                    texts.add(v)
                elif key != "values":
                    walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and key in ("label", "description", "help", "category"):
            texts.add(node)
    walk(bricks.catalog())
    texts |= set(bricks.CATEGORIES) | set(bricks.TEMPLATE_VARS.values())
    assert len(texts) > 700
    _, cat = i18n.load_catalog()
    known = set(cat["EN"]) | set(cat["EN_IGNORE"])
    lists = sorted((k for k in cat["EN"] if k.startswith("Variables : {asset")), key=len, reverse=True)

    def ok(text: str) -> bool:                               # même découpage que aroundVariables (i18n.js)
        found = next((v for v in lists if v in text), None)
        parts = text.split(found) if found else [text]
        return all(not i18n.re.search(r"[A-Za-zÀ-ÿ]{2}", p) or p.strip() in known or _pattern(cat, p.strip()) for p in parts)
    missing = sorted(t for t in texts if not ok(t))
    assert not missing, "textes de briques sans traduction anglaise :\n" + "\n".join(f"  {t}" for t in missing[:30])


def _pattern(cat, text: str) -> bool:
    re = i18n.re
    return any(re.fullmatch(re.sub(r"\\\{\d+\\\}", "(.*?)", re.escape(k)), text, re.S) for k in cat["EN_PATTERNS"])
