"""Paramètres de l'application. Format pivot : profil (MXF XDCAM HD422 par défaut) et génération automatique.

Lecture : toute personne connectée (l'interface affiche le format attendu). Modification : administrateurs
connectés par session ; auditée. Changer de profil ne retraite pas les médias existants (charge et espace
disque) : leur pivot reste dans l'ancien format jusqu'à une régénération demandée depuis la fiche.

Contrôle PAD (« Send to ») : moteur de l'analyse EBU R 103 (automatique : GPU OpenCL si réellement utilisable, sinon
CPU ; ou CPU imposé) et images analysées. Lecture et modification : droit « Paramètres → Gérer » ; modification
auditée. L'état des accélérations est celui publié par le transcoder (mam.transcoder.accel), sans donnée sensible."""
from typing import Annotated, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_capability, require_scope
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
    effective_limit: int | None = Field(None, description="places FFmpeg effectives (12 au plus)")
    host_cpus: int | None = Field(None, description="CPU du serveur des conteneurs FFmpeg")


class AccelStateOut(BaseModel):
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
    return AccelStateOut(opencl=data.get("opencl"), nvenc=data.get("nvenc"), resources=data.get("resources"),
                         opencl_enabled=get_settings().ffmpeg_opencl != "off")


def _pad_out(db: Session, queue: TaskQueue) -> PadQcOut:
    default = get_settings().pad_qc_fps
    return PadQcOut(**pad.get_qc_settings(db, default), default_fps=default, state=_accel_state(queue))


@router.get("/pad-qc", response_model=PadQcOut)
def get_pad_qc(db: Annotated[Session, Depends(get_db)], queue: Annotated[TaskQueue, Depends(get_queue)],
               _: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> PadQcOut:
    """Réglage de l'analyse EBU R 103 du contrôle PAD et état des accélérations (GPU OpenCL, NVENC, CPU par conteneur)."""
    return _pad_out(db, queue)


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
            item["secret"] = (old.get(e.id) or {}).get("secret")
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
            item["secret"] = (old.get(c.id) or {}).get("secret")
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
