"""Textes de l'interface web à traduire (langue de l'interface, mam/ui/static/js/i18n.js).

Un lexer JS minimal relève les littéraux affichables des vues (chaînes, gabarits `${…}` → {0}, {1}…, concaténations
'a' + 'b' fusionnées) et les compare au catalogue mam/ui/static/js/locales/en.js.

  python scripts/i18n_extract.py --missing          textes absents du catalogue (TSV : type, texte) ; code 1 s'il en manque
  python scripts/i18n_extract.py --add FICHIER.tsv  ajoute au catalogue des lignes « type<TAB>français<TAB>anglais »
                                                    (type : str, tpl ou ignore)

Les messages du serveur affichés par l'interface (erreurs de l'API, états, raisons d'échec, résultats de test) sont
relevés de même dans le code Python de mam/ : littéraux et f-strings ({x} → {0}, {1}…), hors docstrings, logs,
descriptions OpenAPI, métriques et ligne de commande (voir extract_server).
"""
import ast, re, sys, json, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS = ROOT / 'mam/ui/static/js'
CATALOG = JS / 'locales/en.js'

def lex(src):
    i, n, out = 0, len(src), []
    prev = ''  # dernier jeton significatif (pour distinguer regex / division)
    def read_template(i):
        # src[i] == '`' ; renvoie (fin, morceaux) où morceaux = liste de str ou ('expr', texte)
        i += 1; parts, buf = [], ''
        while i < n:
            c = src[i]
            if c == '\\': buf += src[i:i+2]; i += 2; continue
            if c == '`': parts.append(buf); return i + 1, parts
            if c == '$' and src[i+1:i+2] == '{':
                parts.append(buf); buf = ''
                j, depth = i + 2, 1
                start = j
                while j < n and depth:
                    d = src[j]
                    if d in '\'"':
                        j = skip_str(j)
                        continue
                    if d == '`':
                        s0 = j; j, inner = read_template(j); out.append(('tpl', inner, s0, j)); continue
                    if d == '{': depth += 1
                    elif d == '}': depth -= 1
                    j += 1
                parts.append(('expr', src[start:j-1]))
                i = j; continue
            buf += c; i += 1
        return i, parts
    def skip_str(i):
        q = src[i]; j = i + 1
        while j < n and src[j] != q:
            if src[j] == '\\': j += 1
            if src[j] == '\n': break
            j += 1
        out.append(('str', src[i+1:j], i, j + 1))
        return j + 1
    while i < n:
        c = src[i]
        if c in ' \t\r\n': i += 1; continue
        if src.startswith('//', i):
            j = src.find('\n', i); i = n if j < 0 else j; continue
        if src.startswith('/*', i):
            j = src.find('*/', i + 2); i = n if j < 0 else j + 2; continue
        if c in '\'"':
            i = skip_str(i); prev = 'v'; continue
        if c == '`':
            s0 = i; i, parts = read_template(i); out.append(('tpl', parts, s0, i)); prev = 'v'; continue
        if c == '/' and (prev in ('', 'op') ):
            j = i + 1; cls = False
            while j < n:
                if src[j] == '\\': j += 2; continue
                if src[j] == '[': cls = True
                elif src[j] == ']': cls = False
                elif src[j] == '/' and not cls: break
                elif src[j] == '\n': break
                j += 1
            i = j + 1
            while i < n and src[i].isalpha(): i += 1
            prev = 'v'; continue
        m = re.match(r'[A-Za-z_$][\w$]*|\d[\w.]*', src[i:i+200])
        if m:
            w = m.group(0); i += len(w)
            prev = 'op' if w in ('return', 'typeof', 'case', 'in', 'of', 'new', 'delete', 'void', 'throw', 'else', 'do', 'yield', 'await') else 'v'
            continue
        prev = 'v' if c in ')]}' else 'op'
        i += 1
    return merge(src, out)


def merge(src, toks):
    """Fusionne les littéraux concaténés ('a' + 'b' + `c${x}`) : un seul texte affiché."""
    toks = sorted(toks, key=lambda t: t[2])
    res = []
    for kind, val, a, b in toks:
        if res and res[-1][3] <= a and re.fullmatch(r"\s*\+\s*", src[res[-1][3]:a]):
            k0, v0, a0, _ = res[-1]
            p0 = [v0] if k0 == 'str' else v0
            p1 = [val] if kind == 'str' else val
            if k0 == 'str' and kind == 'str':
                res[-1] = ('str', v0 + val, a0, b)
            else:
                parts = list(p0)
                if parts and isinstance(parts[-1], str) and p1 and isinstance(p1[0], str):
                    parts[-1] = parts[-1] + p1[0]; parts += p1[1:]
                else:
                    parts += p1
                res[-1] = ('tpl', parts, a0, b)
            continue
        res.append((kind, val, a, b))
    return [(k, v) for k, v, _, _ in res]

ACCENT = re.compile(r"[éèàùçêâîôûëïüœÉÈÀÇÊÔ’«»…]")
CLASSY = re.compile(r"^[a-z0-9_\-:.#\[\]=\"'* >/(),]+$")

# Mots isolés en minuscules affichés tels quels (les autres mots isolés sont des identifiants, événements, classes…)
FR_SINGLE = {'raccourcis', 'administrateur', 'conforme', 'lire', 'modifier', 'supprimer', 'administrer', 'lecture', 'vignette',
             'actuelle', 'jamais', 'canaux', 'canal', 'introuvable', 'certificat', 'filtre', 'erreur', 'erreurs', 'groupe',
             'groupes', 'absente', 'resteront', 'restera', 'progressif', 'aucun', 'inconnu', 'serveur', 'partage', 'manuelle',
             'stockage', 'compte', 'comptes', 'faite', 'contient', 'courriel', 'brique', 'dossier', 'liste', 'indexation',
             'recherche', 'sonie', 'noirs', 'non', 'oui', 'lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche'}


def is_text(s):
    s2 = s.strip()
    if len(s2) < 2 or not re.search(r"[A-Za-zÀ-ÿ]", s2): return False
    if 'gl_FragColor' in s2 or 'gl_Position' in s2: return False           # programmes WebGL (js/auth-sky.js)
    if re.fullmatch(r"[MmLlHhVvCcSsQqTtAaZz0-9 .,\-]+", s2): return False   # tracés SVG
    if ACCENT.search(s2): return True
    if re.match(r"^(https?:|/|\.|#|\[|data-|aria-|mam[._:]|application/|image/|video/|audio/|text/)", s2): return False
    if ' ' not in s2:
        return (bool(re.fullmatch(r"[A-Z][a-z]+(?:[A-Z]?[a-z]*)?", s2)) and s2 not in IGNORE_WORDS
                or s2 in FR_SINGLE)

    if CLASSY.match(s2) and not FR_WORD.search(s2): return False   # liste de classes CSS (pas une phrase)
    if re.search(r"[{};=]|=>|\(\)", s2) and not ('. ' in s2 + ' ' and len(FR_WORD.findall(s2)) >= 1): return False
    return True

FR_WORD = re.compile(r"\b(le|la|les|des|du|de|sur|et|par|en|au|aux|pour|dans|avec|sans|un|une|toutes|tous|ou|est|pas|ne|plus|libres?|"
                     r"aucune?|ce|ces|cette|vos|votre|inconnue?|lue?s?|manuel|suspendue|seulement|illisibles?|valide)\b")

IGNORE_WORDS = {'Bearer', 'Authorization', 'GET', 'POST', 'PATCH', 'PUT', 'DELETE', 'Range', 'Escape', 'Enter', 'Tab', 'ArrowUp',
                'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown', 'Backspace', 'Delete', 'Content',
                'Infinity', 'Theia', 'Date', 'Error', 'Retry', 'NaN', 'Shift', 'Control', 'Meta', 'Alt', 'Space', 'Spacebar',
                'Accept', 'Type', 'Inter', 'Firefox', 'Safari', 'Chrome', 'Linux', 'MXL', 'SRT', 'NFS', 'SMB', 'Swarm', 'Compose',
                'Grafana', 'Loki', 'Prometheus', 'Jaeger', 'Redis', 'MinIO', 'Elasticsearch', 'PostgreSQL', 'FFmpeg', 'NVENC',
                'NVIDIA', 'OpenCL', 'Standard', 'Proxy', 'Pivot', 'Total', 'Simple', 'Normal', 'Actions', 'Description', 'Message',
                'Source', 'Permissions', 'Sessions', 'Tags', 'Version', 'Image', 'Images', 'Audio', 'Code', 'Documents', 'Global',
                'Configuration', 'Destination', 'Destinations', 'Export'}

def render(parts):
    """Gabarit → (texte avec {0},{1}…, expressions)."""
    txt, exprs = '', []
    for p in parts:
        if isinstance(p, tuple):
            txt += '{%d}' % len(exprs); exprs.append(p[1])
        else:
            txt += p
    return txt, exprs

def unescape(s):
    def rep(m):
        e = m.group(1)
        if e.startswith('u{'): return chr(int(e[2:-1], 16))
        if e.startswith('u'): return chr(int(e[1:], 16))
        return {'n': '\n', 't': '\t', 'r': '\r', '0': '\0'}.get(e, e)
    return re.sub(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|.)", rep, s)


def extract(root=JS):
    """{texte affiché: 'str' | 'tpl'} pour toutes les vues (hors catalogue et i18n.js)."""
    res = {}
    page = root.parent / 'index.html'            # textes fixes de la page (lien d'évitement, bandeau hors ligne)
    if page.exists():
        body = re.sub(r'<(script|style)\b.*?</\1>', '', page.read_text().split('<body', 1)[-1], flags=re.S)
        for val in re.findall(r'>([^<>]+)<', body) + re.findall(r'(?:aria-label|title|alt)="([^"]+)"', body):
            if is_text(val): res[val.strip()] = 'str'
    for f in sorted(root.rglob('*.js')):
        if 'locales' in f.parts or f.name == 'i18n.js': continue
        for kind, val in lex(f.read_text()):
            if kind == 'str':
                if is_text(val): res[unescape(val).strip()] = 'str'
            else:
                txt, exprs = render(val)
                literal = re.sub(r"\{\d+\}", " ", txt)
                if is_text(literal) and (ACCENT.search(literal) or len(re.findall(r"[a-zé]{3,}", literal)) >= 2
                                         or FR_WORD.search(literal) and re.search(r"[A-Za-z]{4,}", literal)):
                    res[unescape(txt).strip()] = 'tpl'
    return res


# Code Python dont les textes ne sont jamais affichés par l'interface : aide des métriques Prometheus, ligne de
# commande, documentation OpenAPI, réglages de la supervision.
SERVER_SKIP_FILES = {'metrics.py', 'mxl_metrics.py', 'catalog_metrics.py', 'cli.py', 'selftest.py', 'observability_setup.py', 'openapi.py',
                     'reindex.py'}
LOG_METHODS = {'debug', 'info', 'warning', 'error', 'exception', 'critical', 'add_argument'}
DOC_CALLS = {'Field', 'Query', 'Path', 'Body', 'Form', 'File', 'Header', 'print', 'APIRouter'}
DOC_KWARGS = {'description', 'summary', 'title', 'help', 'tags', 'responses'}
SERVER_WORD = re.compile(r"\b(le|la|les|des|du|de|sur|et|par|pour|dans|avec|sans|une|aucun|aucune|est|pas|ne|non|au|aux|"
                         r"introuvable|indisponible|invalide|requis|obligatoire|actif|libre|injoignable)\b")


def _server_texts(tree):
    """(texte, ligne) des littéraux affichables d'un module : f-strings rendues en gabarits {0}, {1}…"""
    hidden = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body \
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant):
            hidden.add(id(n.body[0].value))
        if isinstance(n, ast.Call):
            func = n.func.body if isinstance(n.func, ast.IfExp) else n.func   # (log.info if ok else log.warning)(…)
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', '')
            if name in LOG_METHODS and isinstance(func, ast.Attribute) or name in DOC_CALLS:
                hidden.update(id(a) for a in ast.walk(n))
            else:
                for kw in n.keywords:
                    if kw.arg in DOC_KWARGS:
                        hidden.update(id(a) for a in ast.walk(kw.value))
    for n in ast.walk(tree):
        if id(n) in hidden:
            continue
        if isinstance(n, ast.JoinedStr):
            txt, k = '', 0
            for v in n.values:
                hidden.add(id(v))
                if isinstance(v, ast.Constant):
                    txt += str(v.value)
                else:
                    txt += '{%d}' % k; k += 1
            yield txt.strip(), n.lineno, 'tpl' if k else 'str'
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value.strip(), n.lineno, 'str'


def extract_server(root=ROOT / 'mam'):
    """{texte du serveur: ('str' | 'tpl', 'fichier:ligne')} pour les messages français susceptibles d'être affichés."""
    res = {}
    for f in sorted(root.rglob('*.py')):
        if f.name in SERVER_SKIP_FILES:
            continue
        for txt, line, kind in _server_texts(ast.parse(f.read_text())):
            if len(txt) < 3 or '\n' in txt or not re.search(r"[A-Za-zÀ-ÿ]{3}", txt):
                continue
            if not (ACCENT.search(txt) or ' ' in txt and SERVER_WORD.search(txt)):
                continue
            res.setdefault(txt, (kind, f"{f.relative_to(ROOT)}:{line}"))
    return res


SECTIONS = ('EN', 'EN_PATTERNS', 'EN_IGNORE')


def load_catalog(path=CATALOG):
    text = path.read_text()
    out = {}
    for name in SECTIONS:
        m = re.search(r"export const %s = (.*?);\n(?:\nexport|$)" % name, text, re.S)
        out[name] = json.loads(m.group(1))
    return text[:text.index('export const EN =')], out


def save_catalog(header, cat, path=CATALOG):
    dump = lambda o: json.dumps(o, ensure_ascii=False, indent=0, sort_keys=True)
    path.write_text(header + ''.join(f"export const {n} = {dump(cat[n])};\n" + ('\n' if n != SECTIONS[-1] else '')
                                     for n in SECTIONS))


def missing():
    _, cat = load_catalog()
    known = set(cat['EN']) | set(cat['EN_PATTERNS']) | set(cat['EN_IGNORE'])
    return {k: v for k, v in extract().items() if k not in known}


def _source_forms(text):
    """Formes sous lesquelles l'interface peut recevoir un message du serveur : tel quel, ou capitalisé avec un point
    final (messageFromBody de api.js). i18n.js essaie aussi la forme d'origine : une seule entrée au catalogue suffit."""
    return {text, text[:1].upper() + text[1:], text[:1].upper() + text[1:] + '.', text + '.'}


def missing_server():
    """Messages du serveur absents du catalogue : {texte: (type, fichier:ligne)}."""
    _, cat = load_catalog()
    known = set(cat['EN']) | set(cat['EN_PATTERNS']) | set(cat['EN_IGNORE'])
    return {k: v for k, v in extract_server().items() if not (_source_forms(k) & known)}


if __name__ == '__main__':
    if sys.argv[1:2] == ['--missing']:
        todo = missing()
        for k, v in sorted(todo.items()):
            print(f"{v}\t{k}")
        server = missing_server()
        for k, (v, where) in sorted(server.items(), key=lambda x: x[1][1]):
            print(f"{v}\t{k}\t# {where}")
        sys.exit(1 if todo or server else 0)
    if sys.argv[1:2] == ['--add']:
        header, cat = load_catalog()
        for line in open(sys.argv[2], encoding='utf-8'):
            if not line.strip(): continue
            kind, fr, en = line.rstrip('\n').split('\t')
            if kind == 'ignore': cat['EN_IGNORE'] = sorted(set(cat['EN_IGNORE']) | {fr})
            else: cat['EN_PATTERNS' if kind == 'tpl' else 'EN'][fr] = en
        save_catalog(header, cat)
        sys.exit(0)
    print(__doc__)
    sys.exit(2)
