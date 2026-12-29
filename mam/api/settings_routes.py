"""Paramètres de l'application. Format pivot : profil (MXF XDCAM HD422 par défaut) et génération automatique.

Lecture : toute personne connectée (l'interface affiche le format attendu). Modification : administrateurs
connectés par session ; auditée. Changer de profil ne retraite pas les médias existants (charge et espace
disque) : leur pivot reste dans l'ancien format jusqu'à une régénération demandée depuis la fiche.

Contrôle PAD (« Send to ») : moteur de l'analyse EBU R 103 (automatique : GPU OpenCL si réellement utilisable, sinon
CPU ; ou CPU imposé) et images analysées. Lecture et modification : droit « Paramètres → Gérer » ; modification
auditée. L'état des accélérations est celui publié par le transcoder (mam.transcoder.accel), sans donnée sensible."""
import uuid
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_admin, require_capability, require_scope
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam import pad
from mam.config import get_settings
from mam.models import AppSetting
from mam.pivot import DEFAULT_SETTING, NONE, PROFILES, SETTINGS_KEY, get_pivot_settings
from mam.queue import TaskQueue, get_queue
from mam.transcoder import accel

router = APIRouter(prefix="/settings", tags=["settings"])


class ProfileOut(BaseModel):
    id: str
    label: str
    description: str
    container: str
    extension: str
    mb_per_minute: int = Field(description="taille approximative par minute de vidéo (Mo)")


class PivotOut(BaseModel):
    profile: str = Field(description="identifiant du profil, ou « none » (pas de format pivot)")
    auto: bool = Field(description="générer automatiquement le pivot des nouvelles vidéos")
    default_profile: str = Field(description="réglage par défaut : « none » (aucun format pivot)")
    profiles: list[ProfileOut]


class PivotIn(BaseModel):
    profile: str = Field(max_length=32)
    auto: bool = True


def _out(db: Session) -> PivotOut:
    current = get_pivot_settings(db)
    return PivotOut(profile=current["profile"], auto=current["auto"], default_profile=DEFAULT_SETTING,
                    profiles=[ProfileOut(id=p.id, label=p.label, description=p.description, container=p.container,
                                         extension=p.extension, mb_per_minute=round(p.bytes_per_second() * 60 / 1e6))
                              for p in PROFILES.values()])


@router.get("/pivot", response_model=PivotOut)
def get_pivot(db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_scope("read"))]) -> PivotOut:
    """Format pivot de Theia : profil choisi (aucun par défaut), génération automatique, profils
    disponibles."""
    return _out(db)


@router.put("/pivot", response_model=PivotOut)
def put_pivot(body: PivotIn, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> PivotOut:
    """Change le format pivot et la génération automatique (les médias existants ne sont pas retraités)."""
    if body.profile != NONE and body.profile not in PROFILES:
        raise field_error(["profile"], f"profil inconnu ; valeurs : {', '.join([*PROFILES, NONE])}")
    before = get_pivot_settings(db)
    row = db.get(AppSetting, SETTINGS_KEY)
    value = {"profile": body.profile, "auto": body.auto}
    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    if before != value:
        audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTINGS_KEY,
                    before=before, after=value)
    return _out(db)


# --- Contrôle PAD (« Send to ») : analyse EBU R 103 ------------------------------------------------------------

class AccelOut(BaseModel):
    available: bool = Field(description="accélération réellement utilisable à la dernière vérification (essai réel)")
    reason: str = Field(description="résultat de la vérification, lisible")
    checked_at: float | None = Field(None, description="date de la vérification (secondes depuis 1970)")


class ResourcesOut(BaseModel):
    runner: str | None = Field(None, description="docker (conteneurs dédiés) ou local")
    container_cpus: float | None = Field(None, description="CPU attribués à chaque conteneur FFmpeg (FFMPEG_CONTAINER_CPUS)")
    qc_threads: int | None = Field(None, description="fils de décodage et de filtrage du contrôle PAD")
    effective_limit: int | None = Field(None, description="places FFmpeg effectives (24 au plus par serveur)")
    host_cpus: int | None = Field(None, description="CPU du serveur des conteneurs FFmpeg")


class GpuOut(BaseModel):
    models: list[str] = Field(default_factory=list, description="cartes NVIDIA vues par le pilote ; vide : aucune")
    driver: str | None = Field(None, description="version du pilote NVIDIA")
    responding: bool = Field(True, description="False : carte vue par le pilote, mais introuvable à tous les essais (décrochée)")


class RefreshOut(BaseModel):
    id: str
    done: bool = Field(True, description="False : un essai n'a pas pu être fait (service en redémarrage, conteneurs occupés)")


class NodeAccelOut(BaseModel):
    node: str = Field(description="nom du worker")
    online: bool = Field(description="False : ce worker ne répond plus ; ses derniers résultats connus")
    gpu: GpuOut | None = None
    opencl: AccelOut | None = None
    nvenc: AccelOut | None = None
    resources: ResourcesOut | None = None


class AccelStateOut(BaseModel):
    nodes: list[NodeAccelOut] = Field(default_factory=list, description="état de chaque worker FFmpeg ; les champs ci-dessous sont ceux du dernier qui a publié")
    refresh: RefreshOut | None = Field(None, description="dernier essai demandé et terminé")
    gpu: GpuOut | None = Field(None, description="carte graphique du serveur de transcodage ; None : transcoder pas encore démarré")
    opencl: AccelOut | None = Field(None, description="analyse EBU R 103 sur GPU NVIDIA (OpenCL) ; None : jamais vérifiée")
    nvenc: AccelOut | None = Field(None, description="encodage NVIDIA des proxys (NVENC) ; None : jamais vérifié")
    resources: ResourcesOut | None = Field(None, description="ressources FFmpeg ; None : transcoder pas encore démarré")
    opencl_enabled: bool = Field(description="FFMPEG_OPENCL n'est pas « off » (installation sans GPU : off)")


class PadQcOut(BaseModel):
    engine: Literal["auto", "cpu"] = Field(description="auto : GPU OpenCL si réellement utilisable, sinon CPU ; cpu : CPU imposé")
    fps: float = Field(description="images analysées par seconde (0 : toutes ; sinon images clés seulement)")
    short_all: bool = Field(description="analyser toutes les images des programmes courts (≤ 2 min)")
    default_fps: float = Field(description="valeur par défaut (PAD_QC_FPS)")
    state: AccelStateOut


class PadQcIn(BaseModel):
    engine: Literal["auto", "cpu"]
    fps: float = Field(ge=0, le=pad.QC_FPS_MAX)
    short_all: bool = False


def _accel_state(queue: TaskQueue) -> AccelStateOut:
    try:
        data = accel.read(queue.r)
    except Exception:
        data = {}

    def gpu(d: dict) -> dict | None:
        return {**d["gpu"], "responding": accel.gpu_responding(d)} if d.get("gpu") else None
    nodes = [NodeAccelOut(node=n["node"], online=n["online"], gpu=gpu(n), opencl=n["opencl"], nvenc=n["nvenc"], resources=n["resources"])
             for n in data.get("nodes", [])]
    return AccelStateOut(nodes=nodes, refresh=data.get("refresh"), gpu=gpu(data), opencl=data.get("opencl"), nvenc=data.get("nvenc"), resources=data.get("resources"),
                         opencl_enabled=get_settings().ffmpeg_opencl != "off")


def _pad_out(db: Session, queue: TaskQueue) -> PadQcOut:
    default = get_settings().pad_qc_fps
    return PadQcOut(**pad.get_qc_settings(db, default), default_fps=default, state=_accel_state(queue))


@router.get("/pad-qc", response_model=PadQcOut)
def get_pad_qc(db: Annotated[Session, Depends(get_db)], queue: Annotated[TaskQueue, Depends(get_queue)],
               _: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> PadQcOut:
    """Réglage de l'analyse EBU R 103 du contrôle PAD et état des accélérations (GPU OpenCL, NVENC, CPU par conteneur)."""
    return _pad_out(db, queue)


@router.post("/pad-qc/gpu-check", status_code=status.HTTP_202_ACCEPTED)
def check_gpu(queue: Annotated[TaskQueue, Depends(get_queue)],
              _: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> dict:
    """Demande au transcoder un nouvel essai réel du GPU (OpenCL et NVENC). Terminé quand `state.refresh.id` de
    `GET /settings/pad-qc` vaut l'identifiant renvoyé."""
    return {"id": accel.request_refresh(queue.r)}


@router.put("/pad-qc", response_model=PadQcOut)
def put_pad_qc(body: PadQcIn, db: Annotated[Session, Depends(get_db)], queue: Annotated[TaskQueue, Depends(get_queue)],
               principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> PadQcOut:
    """Change le moteur et l'échantillonnage de l'analyse EBU R 103 (envois suivants seulement)."""
    default = get_settings().pad_qc_fps
    before = pad.get_qc_settings(db, default)
    value = pad.qc_settings(body.model_dump(), default)
    row = db.get(AppSetting, pad.QC_SETTINGS_KEY)
    if row is None:
        db.add(AppSetting(key=pad.QC_SETTINGS_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    if before != value:
        audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings",
                    target_id=pad.QC_SETTINGS_KEY, before=before, after=value)
    return _pad_out(db, queue)


class ToolLink(BaseModel):
    label: str
    path: str = Field(description="chemin dans l'outil (ex. /d/mam-overview)")


class ToolOut(BaseModel):
    id: str
    label: str
    description: str
    url: str | None = Field(None, description="adresse publique de l'outil ; absente : port sur l'hôte de l'interface, "
                                              "ou chemin de l'API elle-même")
    port: int | None = Field(None, description="port publié sur l'hôte de l'interface (si l'adresse n'est pas connue)")
    ip_port: int | None = Field(None, description="interface consultée par adresse IP : port de l'outil sur cette adresse "
                                                  "(prioritaire sur l'adresse publique, qui demande le nom DNS)")
    path: str = Field("/", description="page d'accueil de l'outil")
    links: list[ToolLink] = []


class ToolsOut(BaseModel):
    tools: list[ToolOut]


GRAFANA_LINKS = [ToolLink(label="Vue d’ensemble", path="/d/mam-overview"), ToolLink(label="Logs", path="/d/mam-logs"),
                 ToolLink(label="Traces", path="/d/mam-traces"), ToolLink(label="Alertes", path="/alerting/list")]


TRAEFIK_LINKS = [ToolLink(label="Routeurs", path="/dashboard/#/http/routers"),
                 ToolLink(label="Services", path="/dashboard/#/http/services")]


def _public(url: str) -> bool:
    """Adresse publique utilisable : http(s), jamais localhost (inaccessible depuis le poste)."""
    return bool(url) and urlparse(url).scheme in ("http", "https") \
        and urlparse(url).hostname not in (None, "localhost", "127.0.0.1", "::1")


def _port(value: str) -> int | None:
    return int(value) if value.isdigit() and 0 < int(value) < 65536 else None


def tools_for(settings) -> list[ToolOut]:
    """Outils tiers réellement installés : Grafana si la supervision l'a déclaré (adresse publique ou port), tableau de
    bord de Traefik en production, Swagger si la documentation de l'API est activée. Aucune adresse inventée : sans
    réglage, l'outil n'est pas listé."""
    tools: list[ToolOut] = []
    url = settings.grafana_public_url.rstrip("/")
    public = _public(url)
    port = _port(settings.grafana_port)
    if public or port:
        tools.append(ToolOut(id="grafana", label="Grafana",
                             description="Supervision : métriques (Prometheus), logs (Loki), traces (Jaeger) et alertes. "
                                         "Identifiant propre à Grafana.",
                             url=url if public else None, port=None if public else port,
                             ip_port=_port(getattr(settings, "grafana_ip_port", "")), links=GRAFANA_LINKS))
    turl = getattr(settings, "traefik_public_url", "").rstrip("/")
    if _public(turl):
        tools.append(ToolOut(id="traefik", label="Traefik",
                             description="Proxy HTTPS : routes, services et certificats (lecture seule). Identifiant propre "
                                         "au tableau de bord (secrets/traefik_dashboard_password sur le manager).",
                             url=turl, ip_port=_port(getattr(settings, "traefik_ip_port", "")), path="/dashboard/",
                             links=TRAEFIK_LINKS))
    if settings.api_docs_enabled:
        tools.append(ToolOut(id="api-docs", label="Documentation de l’API",
                             description="Swagger UI : routes de l’API Theia, essais avec votre session.", path="/docs"))
    return tools


@router.get("/tools", response_model=ToolsOut)
def get_tools(_: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> ToolsOut:
    """Outils tiers d'administration (Grafana, documentation de l'API) et leurs pages utiles."""
    return ToolsOut(tools=tools_for(get_settings()))


# --- Conventions de nommage (brique de workflow « Renommer selon une convention ») -------------------------------

NAMING_KEY = "naming"
NAMING_MAX = 50


class NamingConvention(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$", description="identifiant stable (utilisé par les workflows)")
    name: str = Field(min_length=1, max_length=100)
    pattern: str = Field(min_length=1, max_length=255, description="gabarit du titre : {asset.code}, {asset.fields.<clé>}, {date}…")


class NamingOut(BaseModel):
    items: list[NamingConvention]
    variables: dict[str, str] = Field(description="variables utilisables dans un gabarit")


class NamingIn(BaseModel):
    items: list[NamingConvention] = Field(max_length=NAMING_MAX)


def get_naming(db: Session) -> list[dict]:
    row = db.get(AppSetting, NAMING_KEY)
    return list(((row.value or {}) if row else {}).get("items") or [])


def _naming_out(db: Session) -> NamingOut:
    from mam.workflows.bricks import TEMPLATE_VARS
    return NamingOut(items=[NamingConvention(**c) for c in get_naming(db)],
                     variables={**{f"{{{k}}}": v for k, v in TEMPLATE_VARS.items()}, "{asset.fields.<clé>}": "valeur d'un champ"})


@router.get("/naming", response_model=NamingOut)
def get_naming_conventions(db: Annotated[Session, Depends(get_db)],
                           principal: Annotated[Principal, Depends(require_scope("read"))]) -> NamingOut:
    """Conventions de nommage des médias (gabarits de titre) utilisées par la brique « Renommer »."""
    return _naming_out(db)


@router.put("/naming", response_model=NamingOut)
def put_naming_conventions(body: NamingIn, db: Annotated[Session, Depends(get_db)],
                           principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> NamingOut:
    """Remplace la liste des conventions. Gabarit vérifié (variables connues) ; identifiants uniques. Retirer une
    convention utilisée par un workflow fait échouer sa brique « Renommer » (message clair) jusqu'à correction."""
    from mam.workflows.bricks import template_errors
    ids = set()
    for i, c in enumerate(body.items):
        if c.id in ids:
            raise field_error(["items", i, "id"], "identifiant en double")
        ids.add(c.id)
        bad = template_errors(c.pattern)
        if bad:
            raise field_error(["items", i, "pattern"], f"variable inconnue : {', '.join(bad)}")
    before = get_naming(db)
    value = {"items": [c.model_dump() for c in body.items]}
    row = db.get(AppSetting, NAMING_KEY)
    if row is None:
        db.add(AppSetting(key=NAMING_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    if before != value["items"]:
        audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=NAMING_KEY,
                    conventions=len(body.items))
    return _naming_out(db)


# --- Hôtes d'API autorisés (brique de workflow « Appel d'API ») -----------------------------------------------------

API_KEY = "api_endpoints"
API_MAX = 50
API_AUTH = ("none", "bearer", "header", "basic")


class ApiEndpointIn(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$", description="identifiant stable (utilisé par les workflows)")
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=8, max_length=500, description="adresse de base : https://hôte[:port][/chemin] ; "
                                                                     "les workflows n'appellent que des adresses sous celle-ci")
    auth: Literal["none", "bearer", "header", "basic"] = "none"
    header_name: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9-]+$", description="en-tête du secret (auth « header »)")
    username: str | None = Field(None, max_length=200, description="identifiant (auth « basic »)")
    secret: str | None = Field(None, max_length=4000, description="jeton ou mot de passe, en écriture seule : absent = inchangé, "
                                                                  "vide = retiré. Chiffré en base, jamais renvoyé")
    verify_tls: bool = True


class ApiEndpointOut(BaseModel):
    id: str
    name: str
    base_url: str
    auth: str
    header_name: str | None = None
    username: str | None = None
    secret_set: bool = Field(description="un secret est enregistré (sa valeur n'est jamais renvoyée)")
    verify_tls: bool = True


class ApiEndpointsIn(BaseModel):
    items: list[ApiEndpointIn] = Field(max_length=API_MAX)


class ApiEndpointsOut(BaseModel):
    items: list[ApiEndpointOut]


def get_api_endpoints(db: Session) -> list[dict]:
    """Hôtes autorisés, secrets chiffrés compris (usage interne : jamais renvoyé tel quel par l'API)."""
    row = db.get(AppSetting, API_KEY)
    return list(((row.value or {}) if row else {}).get("items") or [])


def check_base_url(url: str) -> str | None:
    """None si l'adresse de base est acceptable, sinon la raison."""
    p = urlparse(url)
    if p.scheme not in ("https", "http") or not p.hostname:
        return "adresse http(s) complète attendue (https://hôte/…)"
    if p.username or p.password:
        return "identifiants interdits dans l'adresse : utilisez l'authentification"
    if p.query or p.fragment or ".." in p.path.split("/"):
        return "ni paramètres (?), ni ancre (#), ni « .. » dans l'adresse de base"
    return None


def _api_out(db: Session) -> ApiEndpointsOut:
    return ApiEndpointsOut(items=[ApiEndpointOut(**{k: v for k, v in e.items() if k != "secret"}, secret_set=bool(e.get("secret")))
                                  for e in get_api_endpoints(db)])


@router.get("/api-endpoints", response_model=ApiEndpointsOut)
def get_api_endpoint_list(db: Annotated[Session, Depends(get_db)],
                          principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> ApiEndpointsOut:
    """Hôtes d'API que les workflows peuvent appeler (brique « Appel d'API »). Les secrets ne sont jamais renvoyés."""
    return _api_out(db)


def _origin(url: str | None) -> tuple:
    """(protocole, hôte, port) d'une adresse : ce qui décide à qui part le secret."""
    u = urlparse(url or "")
    return u.scheme, u.hostname, u.port or {"https": 443, "http": 80}.get(u.scheme)


def _kept_secret(old: dict | None, item: dict, server, loc: list, needed: bool = True) -> str | None:
    """Secret déjà enregistré, gardé seulement si le serveur (`server(item)`) n'a pas changé ; sinon à ressaisir."""
    secret = (old or {}).get("secret")
    if not secret or server(old) == server(item):
        return secret
    if needed:
        raise field_error(loc, "serveur modifié : ressaisissez le secret (jamais envoyé à un autre serveur sans vous)")
    return None


@router.put("/api-endpoints", response_model=ApiEndpointsOut)
def put_api_endpoints(body: ApiEndpointsIn, db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> ApiEndpointsOut:
    """Remplace la liste des hôtes autorisés. Secret : absent = conservé, vide = retiré, sinon chiffré (MAM_SECRET_KEY
    requise). Retirer un hôte utilisé par un workflow fait échouer sa brique (message clair) jusqu'à correction."""
    from mam import secretbox
    old = {e["id"]: e for e in get_api_endpoints(db)}
    items, ids = [], set()
    for i, e in enumerate(body.items):
        if e.id in ids:
            raise field_error(["items", i, "id"], "identifiant en double")
        ids.add(e.id)
        bad = check_base_url(e.base_url)
        if bad:
            raise field_error(["items", i, "base_url"], bad)
        if e.auth == "header" and not e.header_name:
            raise field_error(["items", i, "header_name"], "nom de l'en-tête requis")
        if e.auth == "basic" and not e.username:
            raise field_error(["items", i, "username"], "identifiant requis")
        item = e.model_dump(exclude={"secret"})
        item["base_url"] = e.base_url.rstrip("/")
        if e.secret is None:
            item["secret"] = _kept_secret(old.get(e.id), item, lambda x: _origin(x.get("base_url")),
                                          ["items", i, "secret"], needed=e.auth != "none")
        elif e.secret == "":
            item["secret"] = None
        else:
            try:
                item["secret"] = secretbox.encrypt(e.secret)
            except secretbox.SecretKeyMissing as exc:
                raise field_error(["items", i, "secret"], str(exc)) from None
        if e.auth != "none" and not item["secret"]:
            raise field_error(["items", i, "secret"], "secret requis pour cette authentification")
        if e.auth == "none":
            item["secret"] = None
        items.append(item)
    row = db.get(AppSetting, API_KEY)
    value = {"items": items}
    if row is None:
        db.add(AppSetting(key=API_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=API_KEY,
                endpoints=len(items), hosts=sorted({urlparse(x["base_url"]).hostname for x in items}))
    return _api_out(db)


# --- Destinations distantes (briques « Livrer », « Archiver ») ---------------------------------------------------

class TargetIn(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$", description="identifiant stable (utilisé par les workflows)")
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["sftp", "ftps", "ftp", "s3", "aspera", "tams"]
    host: str | None = Field(None, max_length=255, description="SFTP / FTP : serveur")
    port: int | None = Field(None, ge=1, le=65535)
    username: str | None = Field(None, max_length=200, description="identifiant ; S3 : clé d'accès (access key)")
    secret: str | None = Field(None, max_length=10000, description="mot de passe, clé privée SSH (PEM / OpenSSH) ou clé "
                                                                   "secrète S3, en écriture seule : absent = inchangé, "
                                                                   "vide = retiré. Chiffré en base, jamais renvoyé")
    base_path: str | None = Field(None, max_length=500, description="dossier de base distant ; S3 : préfixe des clés")
    host_key: str | None = Field(None, max_length=100, pattern=r"^(SHA256:[A-Za-z0-9+/]{43})?$",
                                 description="SFTP : empreinte de la clé du serveur (SHA256:…), voir « Tester »")
    udp_port: int | None = Field(None, ge=1, le=65535, description="Aspera : port UDP du transfert (vide : 33001)")
    rate_mbps: int | None = Field(None, ge=1, le=100000, description="Aspera : débit maximal en Mbit/s (vide : 100)")
    passive: bool = Field(True, description="FTP : mode passif")
    verify_tls: bool = Field(True, description="FTPS / S3 : vérifier le certificat")
    endpoint_url: str | None = Field(None, max_length=500, description="S3 : adresse du service (vide : AWS) ; TAMS : adresse de l'API")
    bucket: str | None = Field(None, max_length=63, description="S3 : seau")
    region: str | None = Field(None, max_length=50, description="S3 : région")
    storage_class: str | None = Field(None, max_length=20, description="S3 : classe de stockage (archivage : GLACIER…)")


class TargetOut(BaseModel):
    id: str
    name: str
    kind: str
    host: str | None = None
    port: int | None = None
    username: str | None = None
    base_path: str | None = None
    host_key: str | None = None
    udp_port: int | None = None
    rate_mbps: int | None = None
    passive: bool = True
    verify_tls: bool = True
    endpoint_url: str | None = None
    bucket: str | None = None
    region: str | None = None
    storage_class: str | None = None
    secret_set: bool = Field(description="un secret est enregistré (sa valeur n'est jamais renvoyée)")
    used_by: list[str] = Field(default_factory=list, description="workflows qui l'emploient")


class TargetsIn(BaseModel):
    items: list[TargetIn] = Field(max_length=50)


class TargetsOut(BaseModel):
    items: list[TargetOut]


class TargetTestOut(BaseModel):
    ok: bool
    message: str
    host_key: str | None = Field(None, description="SFTP : empreinte de la clé reçue du serveur")


def _targets_usage(db: Session) -> dict[str, list[str]]:
    from sqlalchemy import func, select as _select
    from mam.models import Asset, Workflow
    usage: dict[str, list[str]] = {}
    for wf in db.scalars(_select(Workflow).order_by(Workflow.name)):
        for n in (wf.graph or {}).get("nodes") or []:
            tid = (n.get("params") or {}).get("target_id")
            if tid and n.get("brick") in ("delivery.send", "asset.archive", "tams.send", "tams.import", "folder.watch"):
                usage.setdefault(tid, [])
                if wf.name not in usage[tid]:
                    usage[tid].append(wf.name)
    from mam import dbbackup
    if (cfg := dbbackup.get_config(db))["target_id"]:
        usage.setdefault(cfg["target_id"], []).append(dbbackup.USAGE_LABEL)
    # Originaux archivés sur la destination : la retirer les rendrait impossibles à restaurer.
    target = Asset.archive["target_id"].as_string()
    for tid, n in db.execute(_select(target, func.count()).where(Asset.archive["kind"].as_string() == "remote").group_by(target)):
        if tid:
            usage.setdefault(tid, []).append(f"{n} original archivé" if n == 1 else f"{n} originaux archivés")
    return usage


def _targets_out(db: Session) -> TargetsOut:
    from mam.workflows.transfer import get_targets, public
    usage = _targets_usage(db)
    return TargetsOut(items=[TargetOut(**{k: v for k, v in public(t).items() if k in TargetOut.model_fields},
                                       used_by=usage.get(t["id"], [])) for t in get_targets(db)])


@router.get("/delivery-targets", response_model=TargetsOut)
def get_delivery_targets(db: Annotated[Session, Depends(get_db)],
                         principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> TargetsOut:
    """Destinations distantes (SFTP, FTPS, FTP, S3) des briques « Livrer » et « Archiver ». Secrets jamais renvoyés."""
    return _targets_out(db)


@router.put("/delivery-targets", response_model=TargetsOut, responses={409: {"description": "destination employée par un workflow"}})
def put_delivery_targets(body: TargetsIn, db: Annotated[Session, Depends(get_db)],
                         principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> TargetsOut:
    """Remplace la liste. Secret : absent = conservé, vide = retiré, sinon chiffré (MAM_SECRET_KEY requise). Retirer une
    destination employée par un workflow est refusé."""
    from fastapi import HTTPException, status
    from mam import secretbox
    from mam.workflows.transfer import S3_CLASSES, SETTING_KEY, get_targets
    old = {t["id"]: t for t in get_targets(db)}
    usage = _targets_usage(db)
    ids = {t.id for t in body.items}
    if removed := sorted(i for i in usage if i not in ids and i in old):
        raise HTTPException(status.HTTP_409_CONFLICT, "destination employée : " + "; ".join(
            f"{old[i]['name']} par {', '.join(usage[i][:5])}" for i in removed))
    items, seen = [], set()
    for i, t in enumerate(body.items):
        if t.id in seen:
            raise field_error(["items", i, "id"], "identifiant en double")
        seen.add(t.id)
        item = t.model_dump(exclude={"secret"})
        bp = (t.base_path or "").strip().rstrip("/")
        item["base_path"] = (bp.lstrip("/") if t.kind == "s3" else bp) or None   # SFTP / FTP : « /… » absolu
        if ".." in (item["base_path"] or "").split("/"):
            raise field_error(["items", i, "base_path"], "« .. » interdit")
        if t.kind == "s3":
            if not t.bucket:
                raise field_error(["items", i, "bucket"], "seau requis")
            if t.endpoint_url and (bad := check_base_url(t.endpoint_url)):
                raise field_error(["items", i, "endpoint_url"], bad)
            if (t.storage_class or "") not in S3_CLASSES:
                raise field_error(["items", i, "storage_class"], "classe inconnue")
            item.update(host=None, port=None, host_key=None)
        elif t.kind == "tams":
            if bad := "adresse requise" if not t.endpoint_url else check_base_url(t.endpoint_url):
                raise field_error(["items", i, "endpoint_url"], bad)
            item.update(host=None, port=None, host_key=None, base_path=None, bucket=None, region=None, storage_class=None)
        else:
            if not t.host:
                raise field_error(["items", i, "host"], "serveur requis")
            item.update(endpoint_url=None, bucket=None, region=None, storage_class=None)
            if t.kind not in ("sftp", "aspera"):
                item["host_key"] = None
        if t.kind != "aspera":
            item.update(udp_port=None, rate_mbps=None)
        if t.secret is None:
            item["secret"] = _kept_secret(old.get(t.id), item, lambda x: (
                x.get("kind"), (x.get("host") or "").lower(), x.get("port"), _origin(x.get("endpoint_url"))), ["items", i, "secret"])
        elif t.secret == "":
            item["secret"] = None
        else:
            try:
                item["secret"] = secretbox.encrypt(t.secret)
            except secretbox.SecretKeyMissing as exc:
                raise field_error(["items", i, "secret"], str(exc)) from None
        items.append(item)
    row = db.get(AppSetting, SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value={"items": items}, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = {"items": items}, principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTING_KEY,
                targets=len(items), hosts=sorted({x.get("host") or x.get("endpoint_url") or x.get("bucket") or "" for x in items}))
    return _targets_out(db)


@router.post("/delivery-targets/{target_id}/test", response_model=TargetTestOut)
def test_delivery_target(target_id: str, db: Annotated[Session, Depends(get_db)],
                         principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> TargetTestOut:
    """Essai de connexion à une destination enregistrée (liste du dossier de base) ; SFTP : empreinte de la clé du
    serveur, à approuver (« Faire confiance ») avant tout envoi."""
    from fastapi import HTTPException, status
    from mam.workflows.transfer import get_target, test_target
    t = get_target(db, target_id)
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "destination introuvable (enregistrez-la d'abord)")
    out = test_target(t)
    audit_event(db, "delivery_target_tested", user_id=str(principal.user.id), target_type="settings", target_id=target_id,
                ok=out["ok"])
    return TargetTestOut(**out)


# --- Variables globales des workflows ({const.<nom>}) -------------------------------------------------------------

class ConstantIn(BaseModel):
    name: str = Field(min_length=1, max_length=40, pattern=r"^[a-z][a-z0-9_]{0,39}$",
                      description="nom (minuscules, chiffres, _) : {const.<nom>} dans les briques")
    value: str = Field("", max_length=2000, description="valeur insérée telle quelle (pas de secret : visible des "
                                                        "gestionnaires des workflows et dans l'historique des jobs)")
    description: str | None = Field(None, max_length=300)


class ConstantsIn(BaseModel):
    items: list[ConstantIn] = Field(max_length=200)


class ConstantOut(ConstantIn):
    used_by: list[str] = Field(default_factory=list, description="workflows qui l'emploient")


class ConstantsOut(BaseModel):
    items: list[ConstantOut]


def _constants_usage(db: Session) -> dict[str, list[str]]:
    from sqlalchemy import select as _select
    from mam.models import Workflow
    from mam.workflows.bricks import _strings
    from mam.workflows.constants import used_constants
    usage: dict[str, list[str]] = {}
    for wf in db.scalars(_select(Workflow).order_by(Workflow.name)):
        nodes = (wf.graph or {}).get("nodes") or []
        for name in used_constants(_strings([[n.get("params") or {}, n.get("routes") or []] for n in nodes])):
            usage.setdefault(name, []).append(wf.name)
    return usage


def _constants_out(db: Session) -> ConstantsOut:
    from mam.workflows.constants import get_constants
    usage = _constants_usage(db)
    return ConstantsOut(items=[ConstantOut(**c, used_by=usage.get(c["name"], [])) for c in get_constants(db)])


def _constants_reader(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))]) -> Principal:
    from fastapi import HTTPException, status
    from mam.api.deps import has_capability
    if not (has_capability(db, principal, "settings.manage") or has_capability(db, principal, "workflows.manage")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « Gérer les paramètres » ou « Gérer les workflows » requis")
    return principal


@router.get("/workflow-constants", response_model=ConstantsOut)
def get_workflow_constants(db: Annotated[Session, Depends(get_db)],
                           principal: Annotated[Principal, Depends(_constants_reader)]) -> ConstantsOut:
    """Variables globales des workflows : {const.<nom>} dans toutes les briques, avec les workflows qui les emploient."""
    return _constants_out(db)


@router.put("/workflow-constants", response_model=ConstantsOut, responses={409: {"description": "variable employée par un workflow"}})
def put_workflow_constants(body: ConstantsIn, db: Annotated[Session, Depends(get_db)],
                           principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> ConstantsOut:
    """Remplace la liste. Une nouvelle valeur s'applique aux étapes suivantes de tous les workflows. Retirer une
    variable employée par un workflow est refusé (409, workflows nommés)."""
    from fastapi import HTTPException, status
    from mam.workflows.constants import SETTING_KEY, get_constants
    names = set()
    for i, c in enumerate(body.items):
        if c.name in names:
            raise field_error(["items", i, "name"], "nom en double")
        names.add(c.name)
    usage = _constants_usage(db)
    if removed := sorted(n for n in usage if n not in names):
        raise HTTPException(status.HTTP_409_CONFLICT, "variable employée : " + "; ".join(
            f"{{const.{n}}} par {', '.join(usage[n][:5])}" for n in removed))
    before = {c["name"]: c.get("value") for c in get_constants(db)}
    items = [{"name": c.name, "value": c.value.replace("\r", ""), "description": (c.description or "").strip() or None}
             for c in body.items]
    row = db.get(AppSetting, SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value={"items": items}, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = {"items": items}, principal.user.id
    db.commit()
    after = {c["name"]: c["value"] for c in items}
    changed = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
    if changed:
        audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTING_KEY,
                    constants=len(items), changed=changed[:50])
    return _constants_out(db)


# --- Notifications (brique de workflow « Notification ») ---------------------------------------------------------

NOTIFY_MAX = 20


class NotifyChannelIn(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$", description="identifiant stable (utilisé par les workflows)")
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["smtp", "matrix"]
    host: str | None = Field(None, max_length=255, description="SMTP : serveur")
    port: int | None = Field(None, ge=1, le=65535, description="SMTP : port (587 STARTTLS, 465 TLS)")
    security: Literal["starttls", "tls", "none"] = "starttls"
    username: str | None = Field(None, max_length=200, description="SMTP : identifiant (vide : sans authentification)")
    from_addr: str | None = Field(None, max_length=320, description="SMTP : adresse d'expéditeur")
    from_name: str | None = Field(None, max_length=100)
    homeserver: str | None = Field(None, max_length=500, description="Matrix : adresse du serveur (https://matrix.exemple.org)")
    room_id: str | None = Field(None, max_length=400, description="Matrix : salon (!identifiant:serveur ou #alias:serveur)")
    secret: str | None = Field(None, max_length=4000, description="mot de passe SMTP ou jeton d'accès Matrix, en écriture "
                                                                  "seule : absent = inchangé, vide = retiré. Chiffré en base")


class NotifyChannelOut(BaseModel):
    id: str
    name: str
    kind: str
    host: str | None = None
    port: int | None = None
    security: str = "starttls"
    username: str | None = None
    from_addr: str | None = None
    from_name: str | None = None
    homeserver: str | None = None
    room_id: str | None = None
    secret_set: bool = Field(description="un secret est enregistré (sa valeur n'est jamais renvoyée)")


class NotifyChannelsIn(BaseModel):
    items: list[NotifyChannelIn] = Field(max_length=NOTIFY_MAX)


class NotifyChannelsOut(BaseModel):
    items: list[NotifyChannelOut]


def _notify_out(db: Session) -> NotifyChannelsOut:
    from mam.workflows.notify import get_channels
    return NotifyChannelsOut(items=[NotifyChannelOut(**{k: v for k, v in c.items() if k != "secret"}, secret_set=bool(c.get("secret")))
                                    for c in get_channels(db)])


@router.get("/notify-channels", response_model=NotifyChannelsOut)
def get_notify_channels(db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> NotifyChannelsOut:
    """Canaux de la brique « Notification » (SMTP, Matrix). Les secrets ne sont jamais renvoyés."""
    return _notify_out(db)


@router.put("/notify-channels", response_model=NotifyChannelsOut)
def put_notify_channels(body: NotifyChannelsIn, db: Annotated[Session, Depends(get_db)],
                        principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> NotifyChannelsOut:
    """Remplace les canaux. Secret : absent = conservé, vide = retiré, sinon chiffré (MAM_SECRET_KEY requise)."""
    from mam import secretbox
    from mam.workflows.notify import EMAIL_RE, ROOM_RE, SETTING_KEY, get_channels
    old = {c["id"]: c for c in get_channels(db)}
    items, ids = [], set()
    for i, c in enumerate(body.items):
        if c.id in ids:
            raise field_error(["items", i, "id"], "identifiant en double")
        ids.add(c.id)
        item = c.model_dump(exclude={"secret"})
        if c.kind == "smtp":
            if not (c.host or "").strip():
                raise field_error(["items", i, "host"], "serveur SMTP requis")
            if not c.from_addr or not EMAIL_RE.match(c.from_addr):
                raise field_error(["items", i, "from_addr"], "adresse d'expéditeur valide requise")
            item.update(homeserver=None, room_id=None, host=c.host.strip(),
                        port=c.port or (465 if c.security == "tls" else 587))
        else:
            bad = check_base_url(c.homeserver or "")
            if bad:
                raise field_error(["items", i, "homeserver"], bad)
            if not c.room_id or not ROOM_RE.match(c.room_id):
                raise field_error(["items", i, "room_id"], "salon attendu : !identifiant:serveur ou #alias:serveur")
            item.update(host=None, port=None, username=None, from_addr=None, from_name=None,
                        homeserver=c.homeserver.rstrip("/"))
        if c.secret is None:
            item["secret"] = _kept_secret(old.get(c.id), item, lambda x: (
                x.get("kind"), (x.get("host") or "").lower(), x.get("port"), x.get("security") if x.get("kind") == "smtp" else None,
                _origin(x.get("homeserver"))), ["items", i, "secret"], needed=c.kind == "matrix" or bool(c.username))
        elif c.secret == "":
            item["secret"] = None
        else:
            try:
                item["secret"] = secretbox.encrypt(c.secret)
            except secretbox.SecretKeyMissing as exc:
                raise field_error(["items", i, "secret"], str(exc)) from None
        if (c.kind == "matrix" or c.username) and not item["secret"]:
            raise field_error(["items", i, "secret"], "jeton d'accès Matrix requis" if c.kind == "matrix" else "mot de passe SMTP requis")
        items.append(item)
    row = db.get(AppSetting, SETTING_KEY)
    value = {"items": items}
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTING_KEY,
                channels=len(items), kinds=sorted({x["kind"] for x in items}))
    return _notify_out(db)


# --- Alertes (mam.alerts) ------------------------------------------------------------------------------------------

class AlertsIn(BaseModel):
    enabled: bool = False
    channel: str | None = Field(None, max_length=32, description="canal de Paramètres → Notifications")
    to: str = Field("", max_length=2000, description="courriel : adresses des alertes de la supervision ; vide = comptes administrateurs")
    level: Literal["critical", "warning"] = Field("critical", description="critical : alertes graves seulement ; warning : toutes")
    failures: bool = Field(False, description="envoyer aussi un message à l'utilisateur dont le workflow ou le proxy échoue (canal courriel) ; la pop-up de l'interface ne dépend pas de ce réglage")


class AlertsOut(AlertsIn):
    admins: int = Field(description="administrateurs actifs ayant une adresse")


def _alerts_out(db: Session) -> AlertsOut:
    from mam import alerts
    cfg = alerts.get_config(db)
    return AlertsOut(**{k: cfg[k] for k in alerts.DEFAULTS}, admins=len(alerts.admin_addresses(db, {})))


def _alerts_checked(body: AlertsIn, db: Session) -> dict:
    from mam import alerts
    from mam.workflows.notify import EMAIL_RE, MAX_RECIPIENTS, get_channels, split_recipients
    cfg = body.model_dump()
    channel = next((c for c in get_channels(db) if c["id"] == body.channel), None)
    if body.enabled and channel is None:
        raise field_error(["channel"], "choisissez un canal (enregistrez-le d'abord ci-dessus)")
    to = split_recipients(body.to)
    if len(to) > MAX_RECIPIENTS:
        raise field_error(["to"], f"{MAX_RECIPIENTS} destinataires au plus")
    if bad := [x for x in to if not EMAIL_RE.match(x)]:
        raise field_error(["to"], f"adresse invalide : {bad[0]}")
    cfg["to"] = ", ".join(to)
    if body.enabled and channel["kind"] == "smtp" and not alerts.admin_addresses(db, cfg):
        raise field_error(["to"], "indiquez une adresse : aucun administrateur n'en a")
    return cfg


@router.get("/alerts", response_model=AlertsOut)
def get_alerts(db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> AlertsOut:
    """Alertes envoyées : aux administrateurs (supervision), à l'utilisateur concerné (workflow ou proxy en échec)."""
    return _alerts_out(db)


@router.put("/alerts", response_model=AlertsOut)
def put_alerts(body: AlertsIn, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> AlertsOut:
    """Enregistre les alertes. Désactivées par défaut ; rien n'est envoyé pour ce qui précède l'activation."""
    from mam import alerts
    cfg = _alerts_checked(body, db)
    row = db.get(AppSetting, alerts.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=alerts.SETTING_KEY, value=cfg, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = cfg, principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=alerts.SETTING_KEY, enabled=cfg["enabled"], level=cfg["level"])
    return _alerts_out(db)


@router.post("/alerts/test", status_code=status.HTTP_204_NO_CONTENT, responses={502: {"description": "message non envoyé"}})
def test_alerts(body: AlertsIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> None:
    """Envoie un message d'essai aux administrateurs avec les réglages donnés, sans les enregistrer."""
    from mam import alerts
    cfg = _alerts_checked(body.model_copy(update={"enabled": True}), db)
    try:
        alerts.send(db, cfg, alerts.admin_addresses(db, cfg), "Theia : message d'essai", "Les alertes de Theia arriveront ici.")
    except alerts.NotSent as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None


# --- Anti-boucle des workflows (mam.workflows.loops) ----------------------------------------------------------------

class LoopsIn(BaseModel):
    enabled: bool = True
    max_runs: int = Field(5, ge=1, le=1000, description="passages autorisés d'un même média dans un même workflow ; le suivant est arrêté")
    minutes: int = Field(5, ge=1, le=1440, description="durée sur laquelle les passages sont comptés")


@router.get("/workflow-loops", response_model=LoopsIn)
def get_loops(db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> LoopsIn:
    """Anti-boucle des workflows : un média qui repasse trop souvent dans le même workflow est arrêté."""
    from mam.workflows import loops
    return LoopsIn(**loops.get_config(db))


@router.put("/workflow-loops", response_model=LoopsIn)
def put_loops(body: LoopsIn, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> LoopsIn:
    """Enregistre l'anti-boucle ; pris en compte dès le lancement suivant."""
    from mam.workflows import loops
    row = db.get(AppSetting, loops.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=loops.SETTING_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=loops.SETTING_KEY, **body.model_dump())
    return body


# --- Suppression des jobs (mam.retention) --------------------------------------------------------------------------

class RetentionIn(BaseModel):
    jobs_days: int = Field(ge=0, le=3650, description="vignettes, proxys, formes d'onde, pivots (retirés de la page Jobs, fichiers gardés), envois Send to et scans "
                                                    "terminés, en jours ; 0 : conservés")
    workflow_days: int = Field(ge=0, le=3650, description="jobs de workflow terminés, avec leurs étapes et les fichiers produits, en jours ; 0 : conservés")


class RetentionPreview(BaseModel):
    jobs: int = Field(description="autres jobs (vignettes, proxys, pivots, envois) supprimés de la page Jobs au prochain passage")
    workflows: int = Field(description="jobs de workflow supprimés au prochain passage")


@router.get("/retention", response_model=RetentionIn)
def get_retention(db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> RetentionIn:
    """Durée de conservation des jobs terminés."""
    from mam import retention
    return RetentionIn(**retention.get_config(db))


@router.get("/retention/preview", response_model=RetentionPreview)
def preview_retention(jobs_days: Annotated[int, Query(ge=0, le=3650)], workflow_days: Annotated[int, Query(ge=0, le=3650)],
                      db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> RetentionPreview:
    """Ce que ces durées feraient supprimer, sans rien changer."""
    from mam import retention
    return RetentionPreview(**retention.preview(db, jobs_days, workflow_days))


@router.put("/retention", response_model=RetentionIn)
def put_retention(body: RetentionIn, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> RetentionIn:
    """Enregistre la durée de conservation ; appliquée au passage suivant de la purge (une fois par heure)."""
    from mam import retention
    row = db.get(AppSetting, retention.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=retention.SETTING_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=retention.SETTING_KEY, **body.model_dump())
    return body


# --- Sessions simultanées (mam.auth) --------------------------------------------------------------------------------

class SessionsIn(BaseModel):
    single: bool = Field(description="true : une seule session par compte, une connexion ferme la précédente ; false : autant que l'on veut")


@router.get("/sessions", response_model=SessionsIn)
def get_sessions_setting(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> SessionsIn:
    """Une seule session par compte, ou plusieurs."""
    from mam.auth import single_session
    return SessionsIn(single=single_session(db))


@router.put("/sessions", response_model=SessionsIn)
def put_sessions_setting(body: SessionsIn, db: Annotated[Session, Depends(get_db)],
                         principal: Annotated[Principal, Depends(require_admin)]) -> SessionsIn:
    """Choisit une ou plusieurs sessions par compte ; appliqué à la prochaine connexion de chacun. Tokens d'API non concernés."""
    from mam.auth import SESSIONS_KEY
    row = db.get(AppSetting, SESSIONS_KEY)
    if row is None:
        db.add(AppSetting(key=SESSIONS_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SESSIONS_KEY, **body.model_dump())
    return body


# --- Intégrité des médias (mam.fixity) ------------------------------------------------------------------------------

class FixityIn(BaseModel):
    enabled: bool = True
    days: int = Field(90, ge=1, le=3650, description="chaque fichier est relu au moins une fois dans ce délai, si la vitesse le permet")
    mbps: int = Field(20, ge=1, le=1000, description="vitesse de lecture, en Mo par seconde ; quatre fois moins pendant les traitements")


class DamagedFile(BaseModel):
    key: str
    state: str = Field(description="changed : contenu différent | missing : disparu | unreadable : illisible")
    found_at: datetime | None
    asset_id: uuid.UUID | None = None
    title: str | None = None


class FixityOut(FixityIn):
    total: int = Field(description="fichiers originaux à surveiller, versions remplacées comprises")
    ok: int
    problems: int
    oldest: datetime | None = Field(description="contrôle le plus ancien")
    damaged: list[DamagedFile] = Field(description="200 au plus")


class FixityActionIn(BaseModel):
    key: str = Field(max_length=512)
    action: Literal["recheck", "accept"] = Field(description="recheck : relire dès que possible ; accept : garder le fichier actuel comme référence")


def _fixity_out(db: Session) -> FixityOut:
    from mam import fixity
    return FixityOut(**{k: v for k, v in fixity.get_config(db).items() if k in fixity.DEFAULTS}, **fixity.summary(db),
                     damaged=[DamagedFile(key=r.storage_key, state=r.state, found_at=r.found_at, asset_id=a and a.id, title=a and a.title) for r, a in fixity.problems(db)])


@router.get("/fixity", response_model=FixityOut)
def get_fixity(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> FixityOut:
    """Contrôle d'intégrité des fichiers originaux : réglages, avancement, fichiers en défaut."""
    return _fixity_out(db)


@router.put("/fixity", response_model=FixityOut)
def put_fixity(body: FixityIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> FixityOut:
    """Active, désactive ou règle le contrôle d'intégrité."""
    from mam import fixity
    row = db.get(AppSetting, fixity.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=fixity.SETTING_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=fixity.SETTING_KEY, **body.model_dump())
    return _fixity_out(db)


@router.post("/fixity/files", response_model=FixityOut, responses={404: {"description": "fichier inconnu du contrôle"}})
def act_on_file(body: FixityActionIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> FixityOut:
    """Relit un fichier en défaut, ou accepte son contenu actuel. Le fichier lui-même n'est jamais modifié."""
    from mam.models import FileCheck
    row = db.get(FileCheck, body.key)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "fichier inconnu du contrôle")
    if body.action == "accept" and row.state != "changed":
        raise HTTPException(status.HTTP_409_CONFLICT, "seul un fichier au contenu différent peut être accepté")
    if body.action == "accept":
        row.sha256 = row.size_bytes = None
        row.accepted = True
    row.checked_at, row.retry_at, row.attempts = None, None, 0
    db.commit()
    audit_event(db, "media_check_requested", user_id=str(principal.user.id), target_type="file", target_id=body.key[-64:], mode=body.action)
    return _fixity_out(db)
