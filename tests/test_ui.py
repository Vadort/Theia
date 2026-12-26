"""Interface web : service par l'API, en-têtes de sécurité, règles de code et tests JavaScript."""
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "mam" / "ui" / "static"
JS_FILES = sorted(STATIC.rglob("*.js"))


def test_ui_served_with_security_headers(ctx):
    client = ctx[0]
    r = client.get("/ui/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    csp = r.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe" not in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    js = client.get("/ui/js/app.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "Content-Security-Policy" in js.headers


def test_root_redirects_to_ui(ctx):
    r = ctx[0].get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/ui/"


def test_ui_does_not_require_auth_but_api_does(ctx):
    client = ctx[0]
    assert client.get("/ui/").status_code == 200        # page publique : aucune donnée dedans
    assert client.get("/assets").status_code == 401      # les données restent protégées


def test_index_has_no_inline_code_or_external_resources():
    html = (STATIC / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "script en ligne interdit (CSP)"
    assert " style=" not in html and "<style" not in html
    assert not re.search(r"(src|href)=\"(https?:)?//", html), "ressource externe interdite"


@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: str(p.relative_to(STATIC)))
def test_js_has_no_dangerous_sinks_or_logging(path):
    code = path.read_text()
    for pattern in (r"\.innerHTML\b", r"\.outerHTML\b", r"insertAdjacentHTML", r"document\.write",
                    r"\beval\(", r"new Function\(", r"console\.", r"\w\.replaceChildren\(", r"\bstyle:\s*[`'\"]", r"setAttribute\(\s*'style'", r"localStorage\.setItem\([^)]*[Tt]oken"):
        assert not re.search(pattern, code), f"{pattern} interdit dans {path.name}"


@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: str(p.relative_to(STATIC)))
def test_js_imports_resolve_and_are_used(path):
    code = path.read_text()
    for names, target in re.findall(r"import\s*(?:\{([^}]*)\}|\*\s+as\s+\w+)\s*from\s*'([^']+)'", code):
        assert (path.parent / target).resolve().is_file(), f"{path.name} : import introuvable {target}"
        for name in filter(None, (n.strip().split(" as ")[-1] for n in names.split(","))):
            uses = len(re.findall(rf"\b{re.escape(name)}\b", code))
            assert uses >= 2, f"{path.name} : import inutilisé « {name} »"


def test_every_view_exports_render():
    for view in (STATIC / "js" / "views").glob("*.js"):
        assert re.search(r"export async function render\(", view.read_text()), view.name


def test_static_files_are_packaged():
    """Les motifs package-data couvrent tous les fichiers de l'interface (sinon absents de l'image)."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    patterns = config["tool"]["setuptools"]["package-data"]["mam"]
    files = {p.relative_to(ROOT / "mam").as_posix() for p in STATIC.rglob("*") if p.is_file()}
    covered = {f for f in files if any(Path(f).match(p) for p in patterns)}
    assert covered == files, f"non embarqués : {sorted(files - covered)}"


@pytest.mark.skipif(not shutil.which("node"), reason="node absent")
def test_javascript_unit_tests():
    # Fichiers listés : les versions récentes de Node refusent un dossier en argument de --test.
    files = sorted(str(p) for p in (ROOT / "tests" / "ui").glob("*.test.mjs"))
    proc = subprocess.run(["node", "--test", *files], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]


def test_asset_header_flags_missing_high_resolution():
    """Fichier source absent du stockage : badge rouge « Haute résolution manquante » à côté du statut, dans l'en-tête."""
    code = (STATIC / "js" / "views" / "asset.js").read_text()
    m = re.search(r"pageHeader\(asset\.title, .*statusBadge\(asset\.status\),\s*\n\s*(.+)\n", code)
    assert m and "asset.location?.missing_since" in m.group(1)
    assert "badge badge-error" in m.group(1) and "Haute résolution manquante" in m.group(1)


def test_media_states_are_small_dots():
    """Médias : une bille par état (vert indexé, bleu subclip, orange archivé, rouge fichier absent), avec nom lisible et légende."""
    code = (STATIC / "js" / "views" / "library.js").read_text()
    marks = (STATIC / "js" / "marks.js").read_text()
    css = (STATIC / "css" / "app.css").read_text()
    assert code.count("stateDots(a)") == 2 and "dotsLegend()" in code            # liste, vignettes, légende
    assert "a.missing_since ?" in marks and "role: 'img', 'aria-label': text" in marks
    assert re.search(r"\.state-dot \{[^}]*flex: none; width: 8px; height: 8px;[^}]*var\(--ok\)", css)
    assert ".state-dot.is-clip { background: var(--primary); }" in css and ".state-dot.is-missing { background: var(--err); }" in css


def test_library_status_badges_are_plain_dots():
    """Médias : statut en pastille + texte (sans fond), pastille en pixels entiers non compressible (cercle parfait)."""
    css = (STATIC / "css" / "app.css").read_text()
    assert re.search(r"\.library \.badge:is\([^)]*badge-indexed[^)]*\) \{[^}]*padding: 0; background: none;", css)
    assert re.search(r"\.library \.badge:is\([^)]*\)::before \{ flex: none; width: 7px; height: 7px;", css)


def test_library_failed_badge_stays_red():
    """La règle commune des pastilles de Médias (:is, spécificité 0,3,0) ne doit pas écraser le rouge de l'échec."""
    css = (STATIC / "css" / "app.css").read_text()
    assert ".library .badge.badge-failed { color: var(--err);" in css


def test_library_tiles_keep_status_aligned():
    """Vignettes de Médias : ligne du bas calée en bas de la carte, sur une ligne, statut jamais comprimé."""
    css = (STATIC / "css" / "app.css").read_text()
    assert ".grid .tile-meta { margin-top: auto;" in css
    assert re.search(r"\.grid \.tile-meta > span:first-child \{[^}]*white-space: nowrap;", css)
    assert ".grid .tile-meta > .state-dots { flex: none; }" in css


def test_mxl_change_domain_form_survives_refresh():
    """La carte « Domaine par défaut » est redessinée toutes les 5 s : le formulaire de changement de domaine doit
    vivre hors de la partie redessinée, sinon il se ferme pendant la saisie."""
    js = (STATIC / "js" / "views" / "mxl.js").read_text()
    assert "replace(activeBody," in js and "replace(activeHost," not in js
    assert "replace(changeHost, form)" in js and "activeHost.append(form)" not in js


def test_waveform_and_workflow_canvas_classes_do_not_collide():
    """La forme d'onde (.wf-canvas, 44 px) et le canevas des workflows (.flow-canvas) ont des classes distinctes."""
    css = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    assert len(re.findall(r"^\.wf-canvas \{", css, re.M)) == 1
    assert "height: 44px" in re.search(r"^\.wf-canvas \{[^}]*\}", css, re.M).group(0)
    assert "'flow-canvas" in (STATIC / "js" / "workflow-canvas.js").read_text(encoding="utf-8").replace("`", "'")


def test_every_audit_action_has_a_readable_label():
    """Journal (page Activité) : aucun nom technique affiché ; toute action enregistrée par le code a son libellé."""
    root = Path(__file__).resolve().parent.parent
    text = (root / "mam/ui/static/js/format.js").read_text()
    labels = text[text.index("AUDIT_LABELS = {"):]
    known = set(re.findall(r"(\w+): '", labels[:labels.index("};")]))
    found = set()
    for path in (root / "mam").rglob("*.py"):
        found |= set(re.findall(r'audit(?:_event)?\(\s*\w+(?:\.\w+)*,\s*"([a-z_]+)"', path.read_text()))
    assert len(found) > 60
    assert not found - known, "libellés à ajouter dans AUDIT_LABELS (format.js)"


def test_ui_files_cached_by_version(ctx):
    """Adresse versionnée : gardée par le navigateur ; page d'entrée et ancienne version : revérifiées."""
    client = ctx[0]
    page = client.get("/ui/")
    assert page.headers["cache-control"] == "no-cache" and "js/app.js" in page.text
    app_js = re.search(r'src="(v/[0-9a-f]{16}/js/app\.js)"', page.text).group(1)
    assert re.search(r'href="v/[0-9a-f]{16}/css/app\.css"', page.text)
    r = client.get(f"/ui/{app_js}")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"] and "content-security-policy" in r.headers
    assert r.content == client.get("/ui/js/app.js").content
    # Compressé une fois, gardé en mémoire : même contenu et mêmes en-têtes qu'un envoi non compressé.
    url = app_js.replace("v/", "/ui/v/")
    packed, plain = client.get(url, headers={"Accept-Encoding": "gzip"}), client.get(url, headers={"Accept-Encoding": "identity"})
    assert packed.headers["content-encoding"] == "gzip" and "content-encoding" not in plain.headers
    assert packed.content == plain.content and packed.headers["content-type"] == plain.headers["content-type"]
    assert packed.headers["cache-control"] == plain.headers["cache-control"] and "content-security-policy" in packed.headers
    assert "Accept-Encoding" in packed.headers["vary"]
    assert client.head(url, headers={"Accept-Encoding": "gzip"}).content == b""
    old = client.get("/ui/v/0123456789abcdef/js/app.js")
    assert old.status_code == 200 and old.headers["cache-control"] == "no-cache"
    missing = client.get(app_js.replace("v/", "/ui/v/").replace("app.js", "absent.js"))
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-cache"
    assert client.get(app_js.replace("v/", "/ui/v/").replace("js/app.js", "..%2f..%2fmain.py")).status_code == 404
