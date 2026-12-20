"""Briques « Intégrations » des workflows (lot 4) : appel d'API et script.

Appel d'API : uniquement vers une adresse sous un hôte autorisé dans Paramètres → Hôtes d'API (aucune adresse libre :
pas de requête vers le réseau interne ni ailleurs). Secret (jeton, mot de passe) chiffré en base, ajouté à la requête
au dernier moment, jamais écrit dans les sorties, les journaux ni l'interface. Pas de redirection suivie, réponse
lue jusqu'à 1 Mo, délai borné.

Script : Python, réservé aux comptes administrateurs (à l'enregistrement et à chaque exécution). Exécuté sur le nœud
media dans un conteneur jetable (lanceur FFmpeg : sans réseau, système de fichiers en lecture seule, sans privilège,
mémoire, CPU et processus limités, durée maximale), avec seulement le dossier du job : contexte du média en entrée,
résultat (métadonnées à écrire, message) en sortie.
"""
import json
import urllib.parse
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Folder, WorkflowStep
from mam.permissions import Right
from mam.workflows import media
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, _check_right,
                                  _require_asset, _text_param, asset_kind, log, render_template)

METHODS = {"GET": "GET", "POST": "POST", "PUT": "PUT", "PATCH": "PATCH", "DELETE": "DELETE"}
BODY_TYPES = {"json": "JSON", "text": "Texte"}
MAX_RESPONSE = 1024 * 1024
MAX_EXCERPT = 2000
MAX_JSON_KEEP = 16 * 1024
MAX_TIMEOUT = 30
MAX_SCRIPT = 20000
MAX_SCRIPT_SECONDS = 600
SCRIPT_FILES = {"none": "Aucun", **media.SOURCES}
QUOTE_SAFE = "/?&=%:+,;@-._~"


# --- Appel d'API ----------------------------------------------------------------------------------------------------

def _endpoint(db: Session, endpoint_id: str) -> dict | None:
    from mam.api.settings_routes import get_api_endpoints
    return next((e for e in get_api_endpoints(db) if e["id"] == endpoint_id), None)


def build_url(base_url: str, path: str) -> str:
    """Adresse finale : base + chemin, refusée si elle sort de la base (autre hôte, schéma, port, « .. »)."""
    base = urllib.parse.urlparse(base_url)
    path = (path or "").strip()
    if "://" in path or path.startswith("//") or "\\" in path or any(c in path for c in "\r\n\t "):
        raise ValueError("chemin invalide (adresse complète, espaces ou retours à la ligne interdits)")
    url = base_url.rstrip("/") + ("/" + path.lstrip("/") if path else "")
    p = urllib.parse.urlparse(url)
    segments = urllib.parse.unquote(p.path).split("/")
    if (p.scheme, p.hostname, p.port) != (base.scheme, base.hostname, base.port) or ".." in segments or p.username:
        raise ValueError("adresse hors de l'hôte autorisé")
    if not (p.path + "/").startswith(base.path.rstrip("/") + "/"):
        raise ValueError("adresse hors du chemin autorisé")
    return url


def json_pick(data, path: str):
    """Valeur au chemin « a.b.0.c » d'un document JSON (None si absente)."""
    cur = data
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _validate_http(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    endpoint = str(params.get("endpoint") or "")
    if _endpoint(db, endpoint) is None:
        errors["endpoint"] = "choisissez un hôte autorisé (Paramètres → Hôtes d'API)"
    method = params.get("method") or "GET"
    if method not in METHODS:
        errors["method"] = "méthode inconnue"
    out = {"endpoint": endpoint, "method": method}
    for key, max_len in (("path", 500), ("body", 10000)):
        try:
            out[key] = _text_param(params, key, False, max_len)
        except BrickInvalid as exc:
            errors.update(exc.errors)
    body_type = params.get("body_type") or "json"
    if body_type not in BODY_TYPES:
        errors["body_type"] = "choix inconnu"
    out["body_type"] = body_type
    if out.get("body") and body_type == "json" and not errors.get("body"):
        try:                                           # JSON valide une fois les variables remplacées par du texte
            from mam.workflows.bricks import PLACEHOLDER_RE
            json.loads(PLACEHOLDER_RE.sub("x", out["body"]))
        except ValueError:
            errors["body"] = "JSON invalide"
    try:
        timeout = int(params.get("timeout") or 10)
    except (TypeError, ValueError):
        timeout = 0
    if not 1 <= timeout <= MAX_TIMEOUT:
        errors["timeout"] = f"entre 1 et {MAX_TIMEOUT} secondes"
    out["timeout"] = timeout
    out["save_field"] = params.get("save_field") or None
    out["json_key"] = str(params.get("json_key") or "").strip()[:200]
    if out["save_field"]:
        from mam.workflows.bricks import _active_field_keys
        if out["save_field"] not in _active_field_keys(db):
            errors["save_field"] = "champ inconnu ou désactivé"
    if errors:
        raise BrickInvalid(errors)
    return out


def _headers(endpoint: dict, body_type: str | None) -> dict:
    import base64

    from mam import secretbox
    headers = {"User-Agent": "Theia-workflow/1", "Accept": "application/json, text/plain;q=0.9, */*;q=0.5"}
    if body_type:
        headers["Content-Type"] = "application/json" if body_type == "json" else "text/plain; charset=utf-8"
    if endpoint.get("auth") in ("bearer", "header", "basic"):
        try:
            secret = secretbox.decrypt(endpoint.get("secret") or "")
        except (secretbox.SecretUnreadable, secretbox.SecretKeyMissing) as exc:
            raise BrickError(f"secret de l'hôte « {endpoint['name']} » illisible : saisissez-le de nouveau dans Paramètres ({exc})") from None
        if endpoint["auth"] == "bearer":
            headers["Authorization"] = f"Bearer {secret}"
        elif endpoint["auth"] == "header":
            headers[endpoint["header_name"]] = secret
        else:
            token = base64.b64encode(f"{endpoint.get('username') or ''}:{secret}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
    return headers


def http_send(method: str, url: str, headers: dict, body: bytes | None, timeout: int, verify: bool) -> tuple[int, bytes, str]:
    """Requête HTTP (sans redirection) ; (statut, corps tronqué à 1 Mo, type de contenu). Remplaçable dans les tests."""
    import urllib3
    http = urllib3.PoolManager(cert_reqs="CERT_REQUIRED" if verify else "CERT_NONE", retries=False)
    resp = http.request(method, url, body=body, headers=headers, redirect=False, preload_content=False,
                        timeout=urllib3.Timeout(connect=min(10, timeout), read=timeout))
    try:
        data = resp.read(MAX_RESPONSE + 1, decode_content=True)
    finally:
        resp.release_conn()
    return resp.status, data[:MAX_RESPONSE], resp.headers.get("Content-Type", "")


def _run_http(ctx: StepContext) -> dict:
    endpoint = _endpoint(ctx.db, ctx.params.get("endpoint", ""))
    if endpoint is None:
        raise BrickError(f"hôte d'API « {ctx.params.get('endpoint')} » retiré de Paramètres → Hôtes d'API")
    try:
        path = render_template(ctx.params.get("path") or "", ctx, escape=lambda v: urllib.parse.quote(v, safe=""))
        url = build_url(endpoint["base_url"], urllib.parse.quote(path, safe=QUOTE_SAFE))
    except ValueError as exc:
        raise BrickError(str(exc)) from None
    method = ctx.params.get("method", "GET")
    body = None
    body_type = None
    if method in ("POST", "PUT", "PATCH") and ctx.params.get("body"):
        body_type = ctx.params.get("body_type", "json")
        if body_type == "json":
            text = render_template(ctx.params["body"], ctx, escape=lambda v: json.dumps(v)[1:-1])
            try:
                json.loads(text)
            except ValueError:
                raise BrickError("corps JSON invalide après remplacement des variables") from None
        else:
            text = render_template(ctx.params["body"], ctx)
        body = text.encode()
    safe_url = url.split("?", 1)[0]
    error_linked = "error" in ctx.linked_ports
    try:
        status, data, ctype = http_send(method, url, _headers(endpoint, body_type), body, int(ctx.params.get("timeout", 10)),
                                        endpoint.get("verify_tls", True))
    except Exception as exc:                          # réseau, DNS, TLS, délai
        reason = f"{type(exc).__name__}: {' '.join(str(exc).split())[:200]}"
        log.warning("appel d'API d'un workflow : hôte injoignable", extra={"event": "workflow_http_unreachable",
                                                                         "url": safe_url, "error": reason[:200]})
        if error_linked:
            return {"_port": "error", "url": safe_url, "status": None, "error": reason, "message": f"injoignable : {reason}"}
        raise BrickError(f"{method} {safe_url} : hôte injoignable ({reason})", permanent=False) from None
    text = data.decode("utf-8", errors="replace")
    out = {"url": safe_url, "method": method, "status": status, "excerpt": text[:MAX_EXCERPT]}
    parsed = None
    if "json" in (ctype or "").lower() or text.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
            if len(text) <= MAX_JSON_KEEP:
                out["json"] = parsed
        except ValueError:
            parsed = None
    ok = 200 <= status < 300
    out["message"] = f"{method} → HTTP {status}"
    if not ok:
        if error_linked:
            return {"_port": "error", **out}
        raise BrickError(f"{method} {safe_url} : HTTP {status} {text[:300]}", permanent=status < 500)
    if ctx.params.get("save_field"):
        value = json_pick(parsed, ctx.params.get("json_key", "")) if parsed is not None else (text.strip() or None)
        if value is not None and not isinstance(value, (dict, list)):
            out["value"] = value
            out["saved"] = _write_fields(ctx, {ctx.params["save_field"]: value})
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            out["saved"] = _write_fields(ctx, {ctx.params["save_field"]: value})
        else:
            out["saved"] = []
            out["message"] += " · valeur absente de la réponse : champ inchangé"
    return {"_port": "ok", **out}


def _write_fields(ctx: StepContext, fields: dict) -> list[str]:
    """Écrit des métadonnées comme la brique « Écrire des métadonnées » (mêmes contrôles de valeur et de droits)."""
    from dataclasses import replace
    validate, run = ACTIONS["metadata.set"][1], ACTIONS["metadata.set"][2]
    try:
        params = validate(ctx.db, ctx.principal, {"fields": fields})
    except BrickInvalid as exc:
        raise BrickError("valeur refusée : " + "; ".join(f"{k} : {v}" for k, v in exc.errors.items())) from None
    out = run(replace(ctx, params=params)) or {}
    return list(out.get("changed") or [])


# --- Script ---------------------------------------------------------------------------------------------------------

WRAPPER = media.SCRIPT_WRAPPER
SCRIPT_NETWORKS = {"none": "Aucun (isolé)", "hosts": "Hôtes d'API déclarés seulement (Paramètres)",
                   "free": "Internet (sans le réseau interne de Theia)"}


def _validate_script(db: Session, principal: Principal, params: dict) -> dict:
    if not principal.user.is_admin:
        raise BrickInvalid({"code": "brique « Script » réservée aux comptes administrateurs"})
    code = str(params.get("code") or "")
    errors = {}
    if not code.strip():
        errors["code"] = "script requis"
    elif len(code) > MAX_SCRIPT:
        errors["code"] = f"{MAX_SCRIPT} caractères au plus"
    else:
        try:
            compile(code, "script.py", "exec")
        except SyntaxError as exc:
            errors["code"] = f"erreur de syntaxe ligne {exc.lineno} : {exc.msg}"
    try:
        timeout = int(params.get("timeout") or 60)
    except (TypeError, ValueError):
        timeout = 0
    if not 1 <= timeout <= MAX_SCRIPT_SECONDS:
        errors["timeout"] = f"entre 1 et {MAX_SCRIPT_SECONDS} secondes"
    source = params.get("file") or "none"
    if source not in SCRIPT_FILES:
        errors["file"] = "choix inconnu"
    network = params.get("network") or "none"
    if network not in SCRIPT_NETWORKS:
        errors["network"] = "choix inconnu"
    if errors:
        raise BrickInvalid(errors)
    return {"code": code, "timeout": timeout, "file": source, "network": network}


def script_context(ctx: StepContext) -> dict:
    asset = ctx.asset
    steps = {}
    if ctx.run_id:
        for st in ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id),
                                                           WorkflowStep.status == "succeeded")):
            steps[st.node_id] = {"brick": st.brick, "output": st.output}
    data = {"workflow": {"name": ctx.workflow_name}, "run": {"id": ctx.run_id}, "steps": steps, "asset": None,
            "now": ctx.now.isoformat()}
    if asset is not None:
        data["asset"] = {"id": str(asset.id), "code": asset.code, "title": asset.title, "filename": asset.filename,
                         "mime_type": asset.mime_type, "kind": asset_kind(asset), "size_bytes": asset.size_bytes,
                         "duration_seconds": asset.duration_seconds, "fields": asset.fields or {},
                         "folder_id": str(asset.folder_id) if asset.folder_id else None,
                         "media": asset.media_metadata or {}}
    return data


def _run_script(ctx: StepContext) -> dict:
    from mam.workflows.media_bricks import await_job, source_file
    if not ctx.principal.user.is_admin:
        raise BrickError("le propriétaire du workflow n'est plus administrateur : brique « Script » refusée")
    if ctx.asset is not None:
        _check_right(ctx, ctx.db.get(Folder, ctx.asset.folder_id) if ctx.asset.folder_id else None, Right.READ,
                     "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        params = {"code": ctx.params["code"], "timeout": ctx.params.get("timeout", 60), "context": script_context(ctx),
                  "network": ctx.params.get("network", "none")}
        if ctx.params.get("file", "none") != "none":
            _require_asset(ctx)
            src = source_file(ctx, ctx.params["file"])
            params.update(source_key=src["key"], source_ext=src.get("ext") or "bin")
        await_job(ctx, "script", params)
    job = await_job(ctx, "script", {})
    r = job.result or {}
    out = {"log": (r.get("log") or "")[-MAX_EXCERPT:]}
    if r.get("calls") is not None:                        # connexions passées par le proxy (journal de l'étape)
        out["calls"] = r["calls"][:100]
        log.info("script de workflow : %d connexion(s) réseau", len(r["calls"]),
                 extra={"event": "workflow_script_network", "run_id": ctx.run_id, "calls": r["calls"][:50]})
    if not r.get("ok"):
        raise BrickError(f"le script a échoué : {(r.get('error') or 'erreur inconnue')[-1500:]}")
    result = r.get("result") or {}
    if result.get("fields"):
        if not isinstance(result["fields"], dict):
            raise BrickError("result['fields'] doit être un dictionnaire {champ: valeur}")
        out["saved"] = _write_fields(ctx, result["fields"])
    if result.get("message"):
        out["message"] = str(result["message"])[:500]
    if isinstance(result.get("data"), (dict, list, str, int, float, bool)):
        out["data"] = result["data"] if len(json.dumps(result["data"], default=str)) <= MAX_JSON_KEEP else None
    return out


# --- Catalogue ------------------------------------------------------------------------------------------------------

INTEGRATION_ACTIONS = {
    "http.request": (Brick("http.request", "action", "Appel d'API",
                           "Appelle une API web d'un hôte autorisé (Paramètres → Hôtes d'API) : méthode, chemin et corps "
                           "avec variables ; secret ajouté par Theia, jamais affiché. Sortie « succès » (HTTP 2xx) ou "
                           "« échec » ; une valeur de la réponse peut être écrite dans un champ.", "send", "Intégrations",
                           (Param("endpoint", "api_endpoint", "Hôte", required=True),
                            Param("method", "choice", "Méthode", default="POST", choices=METHODS),
                            Param("path", "template", "Chemin (après l'adresse de base)", help=TEMPLATE_HELP),
                            Param("body_type", "choice", "Type du corps", default="json", choices=BODY_TYPES,
                                  when=("method", ("POST", "PUT", "PATCH"))),
                            Param("body", "template", "Corps", help="JSON : les variables y sont insérées en texte échappé. "
                                  + TEMPLATE_HELP, when=("method", ("POST", "PUT", "PATCH"))),
                            Param("timeout", "number", "Délai maximal (s)", default=10, min=1, max=MAX_TIMEOUT),
                            Param("save_field", "field", "Écrire la réponse dans le champ (facultatif)"),
                            Param("json_key", "text", "Clé de la réponse JSON (ex. data.id)",
                                  help="Vide : réponse entière (texte).")),
                           outputs=(("ok", "succès"), ("error", "échec")),
                           produces=(("status", "code HTTP"), ("url", "adresse appelée"), ("value", "valeur lue (clé JSON)"))),
                     _validate_http, _run_http),
    "script.run": (Brick("script.run", "action", "Script",
                         "Exécute un script Python (comptes administrateurs seulement) dans un conteneur jetable du nœud "
                         "media : en lecture seule, durée limitée, sans réseau sauf choix « Accès réseau » (proxy journalisé, "
                         "hôtes déclarés ou Internet). Variables : context (média, métadonnées, "
                         "sorties des briques précédentes, fichier) ; à remplir : result['fields'] (métadonnées à écrire), "
                         "result['message'], result['data'].", "code", "Intégrations",
                         (Param("code", "code", "Script Python", required=True,
                                default="# context['asset'] : média ; context['steps'] : sorties des briques précédentes\n"
                                        "# context['file'] : chemin du fichier (si demandé)\n"
                                        "result['message'] = 'Bonjour ' + context['asset']['title']\n"),
                          Param("file", "choice", "Fichier fourni au script", default="none", choices=SCRIPT_FILES),
                          Param("timeout", "number", "Durée maximale (s)", default=60, min=1, max=MAX_SCRIPT_SECONDS),
                          Param("network", "choice", "Accès réseau", default="none", choices=SCRIPT_NETWORKS,
                                help="Par le proxy des scripts, chaque connexion journalisée (hôte, port, octets). « Hôtes "
                                     "déclarés » : seulement les hôtes de Paramètres → Hôtes d'API. Les services internes de "
                                     "Theia (base, stockage…) restent inaccessibles.")),
                         produces=(("data", "result['data'] (un dictionnaire donne data_<clé>)"),)),
                   _validate_script, _run_script),
}

ACTIONS.update(INTEGRATION_ACTIONS)
