"""Documentation OpenAPI et Swagger UI de l'API de Theia.

- Le schéma est **généré à partir du code** par FastAPI (routes, paramètres, modèles Pydantic, docstrings) à chaque
  démarrage : il ne peut pas diverger du code. Ce module l'enrichit sans rien saisir à la main par route :
  - schémas d'authentification déclarés par les dépendances elles-mêmes (`bearerAuth` dans `get_principal`,
    `mediaAccess` dans `media_principal`), avec les **rôles exigés** portés par les dépendances d'autorisation
    (`require_scope` → read/upload/edit/delete, `get_session_principal` → session, `require_admin` → admin,
    `require_capability` → droit sur un outil ou une action, ex. `ingest.manage`) ;
  - texte « Accès » ajouté à chaque opération d'après ces rôles, réponses d'erreur communes (401, 403, 404),
    résumé tiré de la première phrase de la docstring ;
  - exemples de requêtes et de réponses pour les appels les plus courants (validés par les tests contre le schéma).
- Swagger UI : fichiers officiels (swagger-ui-dist, version figée, licence Apache-2.0) servis par l'API elle-même,
  sans CDN ni script en ligne (`mam/api/swagger/`), même politique de sécurité que l'interface web.
"""
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.security import APIKeyQuery, HTTPBearer

SWAGGER_DIR = Path(__file__).resolve().parent / "swagger"
SWAGGER_UI_VERSION = "5.17.14"     # swagger-ui-dist (npm), intégrité vérifiée à l'import des fichiers

bearer_scheme = HTTPBearer(
    auto_error=False, scheme_name="bearerAuth", bearerFormat="jeton opaque",
    description=(
        "En-tête `Authorization: Bearer <jeton>`, au choix :\n\n"
        "- **jeton de session** : renvoyé par `POST /auth/login` (`access_token`), expire après inactivité, révocable "
        "(`POST /auth/logout`, `DELETE /auth/sessions/{id}`) ;\n"
        "- **token d'API** `mam_pat_…` : créé par `POST /tokens`, affiché une seule fois, avec une date d'expiration et des "
        "permissions limitées (`read`, `upload`, `edit`, `delete`, et `users` pour les administrateurs). Refusé par les routes marquées « session »."))
media_scheme = APIKeyQuery(
    name="access", auto_error=False, scheme_name="mediaAccess",
    description="Jeton média court `mam_media_…` (`POST /auth/media-token`), passé dans l'URL des balises `<video>` "
                "et `<img>` du navigateur, qui ne peuvent pas envoyer d'en-tête. Lecture seule, quelques minutes.")

DESCRIPTION = """
API de **Theia** (Media Asset Management) : import, consultation, recherche et traitement des médias, dossiers et
droits, ingest SRT, stockages SMB/NFS, jobs FFmpeg, métadonnées.

## Authentification

1. `POST /auth/login` avec `{"username": …, "password": …}` (identifiant, ou adresse e-mail du compte) → `access_token`.
2. Bouton **Authorize** de cette page : coller le jeton (sans le préfixe `Bearer`). Il n'est conservé que dans cet
   onglet (rien n'est enregistré dans le navigateur) ; `POST /auth/logout` le révoque.
3. Pour un script : créer un **token d'API** (`POST /tokens`, permissions minimales) et l'envoyer dans
   `Authorization: Bearer mam_pat_…`.

## Autorisations

Chaque opération indique son **accès** :
- *public* : sans authentification (`/health`, `/ready`, connexion, configuration initiale) ;
- *permission `read` / `upload` / `edit` / `delete`* : une session a toutes les permissions ; un token d'API
  seulement celles choisies à sa création ;
- *session* : token d'API refusé (gestion du compte, des tokens, administration) ;
- *administrateur* : session d'un compte administrateur ;
- *permission `users`* : session d'un administrateur, ou token d'API d'un administrateur créé avec la permission
  `users` (création et liste des comptes depuis un script ; jamais de création d'administrateur par token).

## Créer des utilisateurs par l'API

1. En administrateur : `POST /tokens` avec `{"name": "Provisioning", "scopes": ["users"], "expires_in_days": 30}`.
2. `POST /users` avec `Authorization: Bearer mam_pat_…` et `{"username": …, "password": …, "email": … (facultatif), "group_ids": [...]}` →
   201. Le compte doit changer son mot de passe à la première connexion. Identifiant ou e-mail déjà pris : 409.

Les droits **par dossier** (Interdit, Lecture seule, Modification) s'appliquent en plus : un média d'un dossier
interdit répond **404** (son existence n'est pas révélée), une action sans le droit requis répond **403**.

**Groupes** : un utilisateur hérite des accès de ses groupes, en plus de ses accès directs. Pour chaque source (accès
directs, chaque groupe), l'accès attribué le plus proche du dossier s'applique ; les sources se cumulent (le rôle le
plus permissif l'emporte, jamais plus qu'une source ne donne seule) ; un **Interdit attribué directement** à la
personne prime sur ses groupes ; un Interdit attribué à un groupe n'annule que ce que ce groupe donnait. Un groupe ne
rend jamais administrateur global. `GET /users/{id}/access` détaille les droits effectifs et leur origine.

## Erreurs

Corps `{"detail": "message"}` ; validation (422) : `{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}`, `loc`
désigne le champ en cause. `401` : jeton absent, expiré ou révoqué. `403` : permission, rôle ou droit insuffisant
(refus audités). `404` : ressource introuvable ou non visible. `409` : conflit (doublon, état incompatible).
`429` / `503` : service saturé ou dépendance indisponible (réessayer).

Chaque réponse porte un en-tête `X-Request-ID` (repris de la requête s'il est valide) à citer en cas de problème.
"""

TAGS = [
    {"name": "auth", "description": "Connexion, sessions, mot de passe, configuration initiale."},
    {"name": "utilisateurs", "description": "Comptes : liste, création (session administrateur ou token `users`), "
                                            "modification, suppression définitive."},
    {"name": "groupes", "description": "Groupes d'utilisateurs : membres, accès par dossier hérités par les membres, droits "
                                       "effectifs et leur origine (règles : voir « Autorisations »)."},
    {"name": "MXL (bêta)", "description": "Domaines MXL (mémoire partagée, même serveur) : domaine actif demandé et "
                                          "réellement appliqué par le service d'ingest, flux, mesures en direct. "
                                          "Administrateurs connectés."},
    {"name": "annuaire AD/LDAP", "description": "Synchronisation des comptes depuis Active Directory / LDAP : configuration "
                                                "(secret chiffré, jamais renvoyé), test de connexion, synchronisation, "
                                                "historique, comptes absents. Administrateurs connectés."},
    {"name": "tokens", "description": "Tokens d'API : affichés une seule fois, expiration, permissions limitées, révocation."},
    {"name": "dossiers", "description": "Arborescence, droits par dossier (Interdit, Lecture seule, Modification), héritage."},
    {"name": "assets", "description": "Import, recherche (Elasticsearch, repli SQL), fiche, déplacement, suppression, relances."},
    {"name": "metadata", "description": "Champs de métadonnées (schéma, champs TV standards) et valeurs d'un média."},
    {"name": "versions", "description": "Versions du fichier original d'un média."},
    {"name": "media", "description": "Lecture contrôlée des vignettes, proxys, pivots et originaux (plages HTTP)."},
    {"name": "TAMS", "description": "API ouverte TAMS (Time-addressable Media Store, BBC) en lecture seule, à activer dans Paramètres → "
                                    "TAMS : les médias lisibles, leurs fichiers et les directs, pour les logiciels compatibles."},
    {"name": "accueil", "description": "Page d'accueil : médias à reprendre, traitements en cours, dépôts de la semaine."},
    {"name": "jobs", "description": "Jobs d'indexation, vignettes, proxys, format pivot : suivi et relance."},
    {"name": "ingest", "description": "Sources d'ingest (connecteurs, SRT), enregistrements, proxy en direct."},
    {"name": "storages", "description": "Stockages SMB/NFS : connexion, parcours, indexation en place, surveillance."},
    {"name": "send", "description": "« Send to » : envoi d'un média (format pivot) vers un stockage de playout (étiquette ply)."},
    {"name": "subclips", "description": "Subclips : extraits virtuels IN/OUT d'un vidéo (sans fichier) ; un « Send to » "
                                        "avec `subclip_id` livre le segment comme un fichier physique."},
    {"name": "workflows", "description": "Workflows : briques posées sur un canevas et reliées (déclencheurs « média prêt », "
                                      "« recherche enregistrée » ou manuel ; métadonnées, médias, validation, contrôle), "
                                      "jobs suivis brique par brique, décisions de validation."},
    {"name": "settings", "description": "Paramètres de l'application (format pivot, conventions de nommage, sauvegardes de la base)."},
    {"name": "rundowns", "description": "Conduites de la rédaction reçues par MOS (ENPS, iNEWS, Octopus…), vidéos attendues."},
    {"name": "integrations", "description": "Panneaux Premiere Pro et After Effects, installeurs de l'agent d'ingest."},
    {"name": "stats", "description": "Statistiques : heures ingérées, livrées et stockées, passages à l'antenne (journal du playout)."},
    {"name": "santé", "description": "Sondes de vivacité et de disponibilité ; état des workers, des files de tâches et des places FFmpeg (page Activité)."},
]

ROLE_TEXT = {"read": "permission `read`", "upload": "permission `upload`", "edit": "permission `edit`",
             "delete": "permission `delete`",
             "users": "droit `users.manage` (session, ou token d'API muni de la permission `users`)",
             "session": "session (token d'API refusé)", "admin": "administrateur"}


def _role_text(role: str) -> str:
    """Droits sur les outils et les actions (mam.capabilities) : « droit `ingest.manage` »."""
    if role in ROLE_TEXT:
        return ROLE_TEXT[role]
    return f"droit `{role}`" if "." in role else role

ERROR_SCHEMA = {
    "title": "Erreur", "type": "object", "required": ["detail"],
    "properties": {"detail": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "object"}}],
                              "description": "message, ou liste d'erreurs de validation rattachées aux champs"}},
}
COMMON_RESPONSES = {
    "Unauthorized": ("Authentification requise : jeton absent, expiré ou révoqué", "authentification requise"),
    "Forbidden": ("Permission, rôle ou droit sur le dossier insuffisant (refus audité)", "droits administrateur requis"),
    "NotFound": ("Ressource introuvable, ou non visible avec vos droits", "asset introuvable"),
}

# Exemples des appels courants : {(méthode, chemin): {"request": …, "response": (code, …)}}. Les tests vérifient
# qu'ils respectent le schéma généré : un modèle modifié sans mettre à jour son exemple fait échouer les tests.
EXAMPLES = {
    ("post", "/auth/login"): {
        "request": {"username": "redaction", "password": "mot-de-passe-solide"},
        "response": ("200", {"access_token": "Xq3…jeton-opaque…", "token_type": "bearer",
                             "expires_at": "2026-11-28T08:00:00Z"}),
    },
    ("post", "/users"): {
        "request": {"username": "monteur01", "email": "monteur@example.org", "password": "mot-de-passe-initial-solide",
                    "is_admin": False, "group_ids": ["3f2b8c1e-5d4a-4b7e-9c61-0a1b2c3d4e5f"]},
    },
    ("post", "/tokens"): {
        "request": {"name": "Script d'import nocturne", "scopes": ["read", "upload"], "expires_in_days": 90},
    },
    ("put", "/assets/{asset_id}/fields"): {
        "request": {"fields": {"description": "Reportage sur la rentrée à Lyon", "tags": ["Éducation", "Rentrée"],
                               "programme": "JT 20h", "shot_date": "2026-09-01"}},
    },
    ("put", "/assets/{asset_id}/metadata"): {
        "request": {"items": [{"key": "Réalisateur", "value": "Agnès Varda"}, {"key": "Saison", "value": "2"}]},
    },
    ("post", "/folders"): {"request": {"name": "Reportages", "parent_id": None}},
    ("put", "/ingest/agents/{agent_id}"): {
        "request": {"name": "REGIE-1", "platform": "Windows 11", "version": "0.2.0",
                    "offloads": [{"id": 3, "name": "Interview mairie", "kind": "Sony XDCAM", "state": "sending", "files": 12, "size": 48000000000,
                                  "clips": 4, "clips_sent": 1, "percent": 35}]}},
    ("post", "/metadata-fields"): {
        "request": {"key": "statut_droits", "label": "Statut des droits", "type": "choice",
                    "choices": ["Libre", "Restreint", "Interdit"], "required": False},
    },
    ("get", "/health"): {"response": ("200", {"status": "ok"})},
    ("get", "/ready"): {"response": ("200", {"status": "ready", "checks": {"postgres": "ok", "redis": "ok", "storage": "ok"}})},
}


def _summary(description: str | None) -> str | None:
    """Première phrase de la docstring, comme résumé (au plus 120 caractères)."""
    if not description:
        return None
    first = re.split(r"(?<=[.!?:])\s|\n\n", description.strip(), maxsplit=1)[0].strip().rstrip(".: ").strip()
    return first[:117] + "…" if len(first) > 120 else first


def _access_text(security: list[dict]) -> str:
    if not security:
        return "public (sans authentification)"
    parts = []
    for requirement in security:
        if "mediaAccess" in requirement:
            parts.append("jeton média `access` (URL)")
            continue
        roles = [_role_text(r) for r in dict.fromkeys(requirement.get("bearerAuth", []))]
        if "administrateur" in roles or any(r.startswith("droit `") for r in roles):
            roles = [r for r in roles if not r.startswith("session")]
        parts.append(" + ".join(roles) if roles else "authentifié (session ou token d'API)")
    return " ou ".join(parts)


def enrich(schema: dict) -> dict:
    components = schema.setdefault("components", {})
    components.setdefault("schemas", {})["Erreur"] = ERROR_SCHEMA
    components["responses"] = {
        name: {"description": text, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Erreur"},
                                                                      "example": {"detail": example}}}}
        for name, (text, example) in COMMON_RESPONSES.items()}
    for path, item in schema.get("paths", {}).items():
        for method, op in item.items():
            security = op.get("security") or []
            # Jeton média ou en-tête Authorization : deux possibilités (OU), pas une exigence combinée (ET).
            split = []
            for req in security:
                if "mediaAccess" in req and len(req) > 1:
                    split += [{"bearerAuth": req.get("bearerAuth", [])}, {"mediaAccess": []}]
                else:
                    split.append(req)
            op["security"] = split                         # [] explicite : route publique
            access = _access_text(split)
            op["x-mam-access"] = access
            description = (op.get("description") or "").rstrip()
            op["description"] = f"{description}\n\n**Accès** : {access}.".lstrip()
            auto = op.get("summary", "")
            # Résumé généré par FastAPI depuis le nom de la fonction (« List Users ») : remplacé par la docstring.
            if not auto or op.get("operationId", "").startswith(auto.lower().replace(" ", "_")):
                op["summary"] = _summary(description) or auto
            responses = op.setdefault("responses", {})
            if split:
                responses.setdefault("401", {"$ref": "#/components/responses/Unauthorized"})
                responses.setdefault("403", {"$ref": "#/components/responses/Forbidden"})
                if "{" in path:
                    responses.setdefault("404", {"$ref": "#/components/responses/NotFound"})
            example = EXAMPLES.get((method, path))
            if example and "request" in example:
                content = op.get("requestBody", {}).get("content", {}).get("application/json")
                if content is not None:
                    content["example"] = example["request"]
            if example and "response" in example:
                code, body = example["response"]
                content = responses.get(code, {}).setdefault("content", {}).setdefault("application/json", {})
                content["example"] = body
    return schema


def setup_openapi(app: FastAPI) -> None:
    """Schéma généré depuis le code puis enrichi ; mis en cache (même contenu tant que le code ne change pas)."""
    def custom_openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = enrich(get_openapi(title=app.title, version=app.version, description=app.description,
                                                    routes=app.routes, tags=app.openapi_tags))
        return app.openapi_schema
    app.openapi = custom_openapi


def swagger_page(openapi_url: str) -> str:
    """Page Swagger UI : fichiers servis par l'API, initialisation dans un fichier séparé (aucun script en ligne)."""
    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Theia API — documentation (Swagger UI)</title>
<link rel="stylesheet" href="/docs/static/swagger-ui.css">
<link rel="stylesheet" href="/docs/static/mam-docs.css">
<link rel="icon" href="/ui/favicon.svg" type="image/svg+xml">
</head>
<body>
<header class="mam-docs-bar"><a href="/ui/">← Retour à Theia</a> · <a href="{openapi_url}" download="theia-openapi.json">Télécharger le schéma OpenAPI (JSON)</a></header>
<div id="swagger-ui" data-openapi-url="{openapi_url}"></div>
<script src="/docs/static/swagger-ui-bundle.js"></script>
<script src="/docs/static/mam-docs.js"></script>
</body>
</html>"""
