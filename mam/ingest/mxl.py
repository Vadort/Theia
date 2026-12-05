"""Connecteur MXL (Media eXchange Layer, https://github.com/dmf-mxl/mxl) : ingest de flux en mémoire partagée.

MXL n'est pas un protocole réseau : des fonctions de production (encodeur, mélangeur, carte d'acquisition…)
écrivent des flux vidéo (v210), audio (float32) ou de données dans un « domaine », dossier de fichiers mappés en
mémoire sur un tmpfs (par ex. /dev/shm/mxl), SUR LE MÊME HÔTE que le lecteur. Theia lit ces flux depuis ce
domaine ; il n'y a ni port ni émetteur distant (l'échange entre hôtes passe par l'API « Fabrics » du SDK, RDMA,
hors du périmètre de cette première étape).

- Découverte (sans le SDK) : chaque flux est un dossier `<domaine>/<uuid>.mxl-flow/` contenant `flow_def.json`
  (ressource NMOS IS-04) et `data` ; un écrivain actif garde un verrou partagé sur `data`. Theia teste le verrou
  comme le SDK (`mxlIsFlowActive` : verrou exclusif non bloquant, aussitôt relâché).
- Enregistrement (SDK requis) : GStreamer lit le flux vidéo et, facultativement, un flux audio avec l'élément
  `mxlsrc` (greffon Rust du SDK), encode en H.264 (x264, qualité constante) et AAC, multiplexe en MPEG-TS sur sa
  sortie standard ; FFmpeg reçoit ce flux et l'enregistre comme pour SRT (limites de durée et de taille,
  avancement, proxy en direct, dépôt dans la médiathèque). Sans SDK dans le service d'ingest, la source est
  signalée « MXL indisponible » et rien n'est simulé.
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass

from mam.config import get_settings
from mam.ingest.connectors import CaptureSpec, ConfigError, StreamConnector, ValidatedConfig, register

FLOW_SUFFIX = ".mxl-flow"
DOMAIN_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,250}$")          # gst-launch découpe sa description sur les espaces
# Éléments GStreamer nécessaires à l'enregistrement (vidéo, puis audio).
VIDEO_ELEMENTS = ("mxlsrc", "queue", "videoconvert", "x264enc", "h264parse", "mpegtsmux", "fdsink")
AUDIO_ELEMENTS = ("audioconvert", "audioresample", "avenc_aac", "aacparse")


@dataclass
class FlowInfo:
    id: str
    label: str
    kind: str                      # video | audio | data | other
    media_type: str | None
    active: bool                   # un écrivain tient le flux
    rate: str | None               # « 25 », « 30000/1001 », « 48000 Hz »
    width: int | None = None
    height: int | None = None
    channels: int | None = None
    error: str | None = None
    # Définition NMOS du flux (flow_def.json), affichée telle quelle dans la page MXL (aucune valeur supposée).
    description: str | None = None
    group: str | None = None        # « group hint » NMOS : fonction média qui produit le flux (ex. pipeline de l'application)
    group_role: str | None = None   # rôle du flux dans ce groupe (ex. « Video rsmxlsink0 »)
    interlace: str | None = None    # progressive, interlaced_tff…
    colorspace: str | None = None   # BT601, BT709, BT2020…
    transfer: str | None = None     # SDR, HLG, PQ
    component_range: str | None = None   # NARROW, FULL
    bit_depth: int | None = None
    sampling: str | None = None     # sous-échantillonnage chroma déduit des composantes (4:2:2…)


def allowed_domains() -> list[str]:
    return list(get_settings().mxl_domains)


def _uuid(value) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        return None


def flow_active(domain: str, flow_id: str) -> bool:
    """Même test que mxlIsFlowActive : verrou exclusif non bloquant sur `data`, refusé si un écrivain tient le flux."""
    path = os.path.join(domain, f"{flow_id}{FLOW_SUFFIX}", "data")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _rate(d: dict) -> str | None:
    if d.get("sample_rate"):
        sr = d["sample_rate"]
        n = sr.get("numerator") if isinstance(sr, dict) else sr
        return f"{n} Hz" if n else None
    gr = d.get("grain_rate") or {}
    num, den = gr.get("numerator"), gr.get("denominator", 1)
    if not num:
        return None
    return str(num) if den in (None, 1) else f"{num}/{den}"


def _text(v, n: int = 120) -> str | None:
    return str(v)[:n] if isinstance(v, (str, int, float)) and str(v).strip() else None


def signal_fields(d: dict) -> dict:
    """Caractéristiques du signal lues dans flow_def.json (NMOS IS-04) ; absentes : None, jamais devinées."""
    hint = ((d.get("tags") or {}).get("urn:x-nmos:tag:grouphint/v1.0") or [None]) if isinstance(d.get("tags"), dict) else [None]
    hint = hint[0] if isinstance(hint, list) and hint else None
    group, _, role = (str(hint).rpartition(":") if hint else ("", "", ""))
    comps = [c for c in d.get("components") or [] if isinstance(c, dict)] if isinstance(d.get("components"), list) else []
    depth = d.get("bit_depth") if isinstance(d.get("bit_depth"), int) else None
    if depth is None and comps and isinstance(comps[0].get("bit_depth"), int):
        depth = comps[0]["bit_depth"]
    sampling = None
    names = {str(c.get("name")): c for c in comps}
    if {"Y", "Cb", "Cr"} <= names.keys() and all(isinstance(names[k].get("width"), int) and isinstance(names[k].get("height"), int) for k in ("Y", "Cb", "Cr")):
        y, cb = names["Y"], names["Cb"]
        if cb["width"] * 2 == y["width"]:
            sampling = "4:2:0" if cb["height"] * 2 == y["height"] else "4:2:2"
        elif cb["width"] == y["width"] and cb["height"] == y["height"]:
            sampling = "4:4:4"
    return {"description": _text(d.get("description"), 200), "group": _text(group or hint), "group_role": _text(role) if group else None,
            "interlace": _text(d.get("interlace_mode"), 40), "colorspace": _text(d.get("colorspace"), 40),
            "transfer": _text(d.get("transfer_characteristic"), 40), "component_range": _text(d.get("component_range"), 40),
            "bit_depth": depth, "sampling": sampling}


def read_flow(domain: str, entry: str) -> FlowInfo | None:
    if not entry.endswith(FLOW_SUFFIX):
        return None
    flow_id = _uuid(entry[: -len(FLOW_SUFFIX)])
    if flow_id is None:
        return None
    path = os.path.join(domain, entry, "flow_def.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("objet JSON attendu")
    except (OSError, ValueError) as exc:
        return FlowInfo(id=flow_id, label=flow_id, kind="other", media_type=None, active=flow_active(domain, flow_id),
                        rate=None, error=f"description illisible : {type(exc).__name__}")
    fmt = str(d.get("format") or "")
    kind = fmt.rsplit(":", 1)[-1] if fmt.startswith("urn:x-nmos:format:") else "other"
    if kind not in ("video", "audio", "data"):
        kind = "other"
    label = str(d.get("label") or d.get("description") or flow_id)[:200]
    return FlowInfo(id=flow_id, label=label, kind=kind, media_type=d.get("media_type"),
                    active=flow_active(domain, flow_id), rate=_rate(d),
                    width=d.get("frame_width") if isinstance(d.get("frame_width"), int) else None,
                    height=d.get("frame_height") if isinstance(d.get("frame_height"), int) else None,
                    channels=d.get("channel_count") if isinstance(d.get("channel_count"), int) else None,
                    **signal_fields(d))


def discover(domain: str) -> dict:
    """Flux d'un domaine autorisé : {path, readable, error, flows: [FlowInfo…]} (flux actifs d'abord)."""
    if catalog_mode():
        return _catalog_discover(domain)
    return _local_discover(domain)


def _local_discover(domain: str) -> dict:
    out = {"path": domain, "readable": False, "error": None, "flows": []}
    try:
        entries = sorted(os.listdir(domain))
    except FileNotFoundError:
        out["error"] = "domaine absent sur ce serveur (dossier inexistant ou non monté)"
        return out
    except OSError as exc:
        out["error"] = f"domaine illisible : {exc.strerror or type(exc).__name__}"
        return out
    out["readable"] = True
    flows = [f for f in (read_flow(domain, e) for e in entries[:500]) if f]
    flows.sort(key=lambda f: (not f.active, f.kind, f.label.lower()))
    out["flows"] = [asdict(f) for f in flows]
    return out


_SDK_CACHE: list = []          # [instant, configuration, résultat] : présence du SDK et de GStreamer (stable), relue toutes les 5 min


def capabilities(gst_inspect: str | None = None, run=subprocess.run) -> dict:
    """Enregistrement MXL possible dans ce conteneur ? {available, reason, missing} — sans rien simuler. La présence
    du SDK est relue au plus toutes les 5 min ; l'état du domaine (supprimé sur l'hôte…) à chaque appel."""
    s = get_settings()
    if s.mxl_domains and mount_deleted(s.mxl_domains[0]):
        return {"available": False, "missing": [], "reason": DELETED_REASON}
    default = gst_inspect is None and run is subprocess.run
    key = (tuple(s.mxl_domains), s.mxl_gst_inspect, s.mxl_gst_launch)
    if default and _SDK_CACHE and _SDK_CACHE[1] == key and time.monotonic() - _SDK_CACHE[0] < 300:
        return _SDK_CACHE[2]
    caps = _sdk_capabilities(s, gst_inspect, run)
    if default:
        _SDK_CACHE[:] = [time.monotonic(), key, caps]
    return caps


def _sdk_capabilities(s, gst_inspect, run) -> dict:
    inspect = gst_inspect or s.mxl_gst_inspect
    if not s.mxl_domains:
        return {"available": False, "reason": "MXL non configuré sur ce serveur (MXL_DOMAINS vide)", "missing": []}
    if not shutil.which(inspect) or not shutil.which(s.mxl_gst_launch):
        return {"available": False, "missing": ["gstreamer"],
                "reason": "GStreamer absent du service d'ingest : construire l'image d'ingest MXL (docs/installation.md, « MXL »)"}
    missing = []
    for element in VIDEO_ELEMENTS + AUDIO_ELEMENTS:
        try:
            r = run([inspect, "--exists", element], capture_output=True, timeout=20)
            if r.returncode != 0:
                missing.append(element)
        except (OSError, subprocess.TimeoutExpired):
            missing.append(element)
    if missing:
        what = "SDK MXL (greffon GStreamer mxlsrc) absent" if "mxlsrc" in missing else "éléments GStreamer absents"
        return {"available": False, "missing": missing, "reason": f"{what} : {', '.join(missing)}"}
    return {"available": True, "reason": None, "missing": []}


def feeder_args(config: dict) -> list[str]:
    """Commande GStreamer (arguments séparés, sans shell) : flux MXL → H.264/AAC → MPEG-TS sur la sortie standard.
    Toutes les valeurs viennent de la configuration validée (domaine autorisé, UUID)."""
    s = get_settings()
    domain, video, audio = config["domain"], config["video_flow_id"], config.get("audio_flow_id")
    q = ["queue", "max-size-buffers=0", "max-size-bytes=0", "max-size-time=2000000000", "!"]
    args = [s.mxl_gst_launch, "-q", "-e",
            "mpegtsmux", "name=mux", "alignment=7", "!", "fdsink", "fd=1", "sync=false",
            "mxlsrc", f"video-flow-id={video}", f"domain={domain}", "!", *q,
            "videoconvert", "!", "video/x-raw,format=I420", "!",
            "x264enc", f"speed-preset={s.mxl_x264_preset}", "pass=qual", f"quantizer={int(s.mxl_x264_quantizer)}",
            "key-int-max=50", "tune=zerolatency", "!", "h264parse", "config-interval=-1", "!", "mux."]
    if audio:
        args += ["mxlsrc", f"audio-flow-id={audio}", f"domain={domain}", "!", *q,
                 "audioconvert", "!", "audioresample", "!", "audio/x-raw,rate=48000,channels=2", "!",
                 "avenc_aac", "bitrate=192000", "!", "aacparse", "!", "mux."]
    return args


class MxlConnector(StreamConnector):
    protocol = "mxl"
    label = "MXL (Media eXchange Layer, mémoire partagée)"
    transport = ""                                  # aucun port réseau
    output_extension, output_mime = "ts", "video/mp2t"

    def validate(self, data, *, current, has_secret, ports_in_use):
        domains = allowed_domains()
        if not domains:
            raise ConfigError("domain", "MXL non configuré sur ce serveur : renseigner MXL_DOMAINS (docs/installation.md, « MXL »)")
        domain = str(data.get("domain") or (domains[0] if len(domains) == 1 else "")).rstrip("/") or "/"
        # Domaine propre à la source (« pinned », page MXL) : la racine ou un domaine sous la racine, enregistré tel quel ;
        # plusieurs domaines peuvent être enregistrés en même temps. Sans « pinned » (anciennes sources) : la source
        # enregistre la racine et suit le domaine actif appliqué par le service d'ingest, comme auparavant.
        pinned = bool(data.get("pinned"))
        under = next((d for d in domains if domain.startswith(d + "/") and ".." not in domain.split("/")), None)
        if not pinned:
            domain = under or domain
        if (domain not in domains and not under) or not DOMAIN_RE.match(domain):
            raise ConfigError("domain", f"domaine MXL non autorisé ; domaines configurés : {', '.join(domains)}")
        video = _uuid(data.get("video_flow_id"))
        if video is None:
            raise ConfigError("video_flow_id", "identifiant (UUID) du flux vidéo MXL attendu")
        audio = None
        if data.get("audio_flow_id") not in (None, ""):
            audio = _uuid(data.get("audio_flow_id"))
            if audio is None:
                raise ConfigError("audio_flow_id", "identifiant (UUID) du flux audio MXL attendu")
            if audio == video:
                raise ConfigError("audio_flow_id", "le flux audio doit être différent du flux vidéo")
        config = {"domain": domain, "video_flow_id": video, "audio_flow_id": audio}
        if pinned:
            config["pinned"] = True
        return ValidatedConfig(listen_port=None, config=config)

    def capture_args(self, listen_port, config, secret, output_path, max_seconds, max_bytes):
        # Domaine de la source s'il lui est propre (« pinned ») ; sinon (anciennes sources) domaine actif appliqué par ce
        # service (page MXL), à défaut celui de la source.
        if not config.get("pinned"):
            config = {**config, "domain": ACTIVE[0] if ACTIVE else config["domain"]}
        args = ["-f", "mpegts", "-analyzeduration", "1000000", "-probesize", "5000000", "-i", "pipe:0",
                "-map", "0", "-c", "copy", "-t", str(int(max_seconds)),
                *(["-fs", str(int(max_bytes))] if max_bytes else []),
                "-flush_packets", "1", "-f", "mpegts", output_path]
        return CaptureSpec(args=args, feeder=feeder_args(config), stall_seconds=get_settings().mxl_stall_seconds)

    def availability(self) -> tuple[bool, str | None]:
        caps = capabilities()
        return caps["available"], caps["reason"]

    def diagnose(self, line):
        low = line.lower()
        if "no such element" in low and "mxlsrc" in low:
            return "greffon GStreamer mxlsrc introuvable (SDK MXL non installé dans le service d'ingest)"
        if "flow not found" in low or "flow_not_found" in low or ("not found" in low and "flow" in low):
            return "flux MXL introuvable dans le domaine : l'écrivain n'est pas démarré ou l'identifiant a changé"
        if "permission denied" in low:
            return "accès refusé au domaine MXL (droits du dossier partagé)"
        return None

    def describe(self, config: dict) -> str:
        audio = f", audio {config['audio_flow_id']}" if config.get("audio_flow_id") else ", sans audio"
        where = f"domaine MXL {config['domain']}" if config.get("pinned") else "domaine MXL actif"
        return f"{where}, vidéo {config['video_flow_id']}{audio}"



# --- Domaines : racine montée, domaine actif choisi dans l'interface, état appliqué par l'ingest ---------------------
# La racine (MXL_DOMAINS, /mxl dans les conteneurs) est montée une fois pour toutes, en lecture seule. Elle est un
# domaine, ou contient des domaines : sous-dossiers avec un domain_def.json (identifiant, libellé), comme le font les
# applications MXL (exercice 4 de cbcrc/mxl-hands-on). Le domaine actif est enregistré en base (app_settings « mxl »)
# par l'API ; le service d'ingest l'applique à sa boucle suivante, sans redémarrage, et publie ce qu'il utilise
# réellement (STATE_KEY). L'interface n'affiche « appliqué » qu'à ce moment-là.

SETTINGS_KEY = "mxl"
STATE_KEY = "mam:ingest:mxl"                 # état appliqué, publié par l'ingest
FLOWINFO_KEY = "mam:ingest:mxl:flowinfo"     # mesures en direct des flux du domaine actif (mxl-info du SDK)
REL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
DELETED_REASON = ("le dossier du domaine MXL a été supprimé sur l'hôte après le démarrage des services (tmpfs vidé, ou "
                  "nettoyage systemd RemoveIPC d'un dossier appartenant à un utilisateur) : recréer les conteneurs api et "
                  "ingest (docker compose up -d --no-deps --force-recreate api ingest)")
ACTIVE: list[str] = []                       # [chemin] appliqué dans ce processus (service d'ingest)


def root() -> str | None:
    d = allowed_domains()
    return d[0] if d else None


def mount_deleted(path: str, mountinfo: str = "/proc/self/mountinfo") -> bool:
    """Point de montage dont la source a été supprimée sur l'hôte : le conteneur voit un dossier fantôme, qu'aucune
    application de l'hôte ne peut plus atteindre (« //deleted » dans mountinfo)."""
    try:
        with open(mountinfo, encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 4 and parts[4] == path and parts[3].endswith("//deleted"):
                    return True
    except OSError:
        pass
    return False


def root_state(path: str | None) -> tuple[str, str | None]:
    """ok | absent | deleted | unreadable | not_configured | unavailable (catalogue de l'ingest absent ou périmé),
    et l'explication."""
    if path and catalog_mode():
        return _catalog_root_state()
    return _local_root_state(path)


def _local_root_state(path: str | None) -> tuple[str, str | None]:
    if not path:
        return "not_configured", "MXL non configuré sur ce serveur (MXL_DOMAINS vide)"
    if mount_deleted(path):
        return "deleted", DELETED_REASON
    if not os.path.isdir(path):
        return "absent", "racine des domaines MXL absente sur ce serveur (dossier inexistant ou non monté)"
    if not os.access(path, os.R_OK | os.X_OK):
        return "unreadable", "racine des domaines MXL illisible par l'utilisateur des services (10001)"
    return "ok", None


def domain_path(rel: str) -> str:
    """Chemin d'un domaine (« » = la racine) ; lève ValueError (message affichable) s'il est invalide ou absent."""
    if catalog_mode():
        return _catalog_domain_path(rel)
    return _local_domain_path(rel)


def _check_rel(rel: str) -> str:
    rel = (rel or "").strip().strip("/")
    if rel and (not REL_RE.match(rel) or ".." in rel.split("/")):
        raise ValueError("chemin relatif à la racine attendu : 1 ou 2 niveaux, lettres sans accent, chiffres, . _ - "
                         "(ex. domain_1)")
    if rel.endswith(FLOW_SUFFIX):
        raise ValueError("c'est un flux, pas un domaine")
    return rel


def _local_domain_path(rel: str) -> str:
    base = root()
    if not base:
        raise ValueError("MXL non configuré sur ce serveur")
    rel = (rel or "").strip().strip("/")
    if rel and (not REL_RE.match(rel) or ".." in rel.split("/")):
        raise ValueError("chemin relatif à la racine attendu : 1 ou 2 niveaux, lettres sans accent, chiffres, . _ - "
                         "(ex. domain_1)")
    path = os.path.join(base, rel) if rel else base
    real = os.path.realpath(path)
    if real != os.path.realpath(base) and not real.startswith(os.path.realpath(base) + os.sep):
        raise ValueError("le domaine doit se trouver sous la racine MXL")
    if rel.endswith(FLOW_SUFFIX):
        raise ValueError("c'est un flux, pas un domaine")
    if not os.path.isdir(path):
        raise ValueError(f"domaine « {rel or '(racine)'} » introuvable sous la racine MXL")
    if not os.access(path, os.R_OK | os.X_OK):
        raise ValueError(f"domaine « {rel or '(racine)'} » illisible par l'utilisateur des services (10001)")
    return path


def domain_def(path: str) -> dict:
    try:
        with open(os.path.join(path, "domain_def.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _flow_counts(path: str) -> tuple[int, int]:
    try:
        flows = [e[: -len(FLOW_SUFFIX)] for e in os.listdir(path) if e.endswith(FLOW_SUFFIX)][:500]
    except OSError:
        return 0, 0
    return len(flows), sum(1 for f in flows if flow_active(path, f))


def list_domains() -> list[dict]:
    """Domaines sous la racine : la racine elle-même si elle contient des flux ou un domain_def.json, puis les
    sous-dossiers (2 niveaux au plus) qui en contiennent. {domain (relatif), path, id, label, description, flows,
    active_flows}."""
    if catalog_mode():
        snap, _ = catalog()
        return list((snap or {}).get("domains") or []) if snap and snap.get("root_state") == "ok" else []
    return _local_list_domains()


def _local_list_domains() -> list[dict]:
    base = root()
    if not base or root_state(base)[0] != "ok":
        return []
    found = []

    def add(rel: str, path: str) -> None:
        d = domain_def(path)
        flows, active = _flow_counts(path)
        if not d and not flows and rel:
            return
        found.append({"domain": rel, "path": path, "id": str(d.get("id") or "") or None,
                      "label": str(d.get("label") or "") or (rel or "racine"), "description": d.get("description"),
                      "flows": flows, "active_flows": active, "has_definition": bool(d)})
    add("", base)
    try:
        level1 = sorted(e for e in os.listdir(base) if not e.endswith(FLOW_SUFFIX) and REL_RE.match(e))[:200]
    except OSError:
        level1 = []
    for e in level1:
        p = os.path.join(base, e)
        if not os.path.isdir(p):
            continue
        add(e, p)
        try:
            level2 = sorted(x for x in os.listdir(p) if not x.endswith(FLOW_SUFFIX) and REL_RE.match(x))[:200]
        except OSError:
            level2 = []
        for x in level2:
            if os.path.isdir(os.path.join(p, x)):
                add(f"{e}/{x}", os.path.join(p, x))
    if found and found[0]["domain"] == "" and not found[0]["flows"] and not found[0]["has_definition"] and len(found) > 1:
        found = found[1:]                       # racine vide qui ne sert que de conteneur à des domaines
    return found


def requested(db) -> dict:
    """Domaine demandé (enregistré par l'API) : {domain, previous, requested_by, requested_at} ; défaut : la racine."""
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTINGS_KEY)
    v = dict(row.value or {}) if row else {}
    return {"domain": v.get("domain", ""), "previous": v.get("previous"), "requested_by": v.get("requested_by"),
            "requested_at": v.get("requested_at")}


def parse_mxl_info(text: str) -> dict:
    """Sortie « clé : valeur » de mxl-info -f (format, cadence, index de tête, latence, actif…)."""
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip()
            if k and v and len(out) < 40:
                out[k] = v[:200]
    return out


def flow_live_info(path: str, flow_ids: list[str], run=subprocess.run) -> dict:
    """Mesures en direct par flux, avec l'outil mxl-info du SDK (présent dans l'image d'ingest MXL)."""
    tool = shutil.which("mxl-info")
    if not tool:
        return {}
    out = {}
    for fid in flow_ids[:32]:
        try:
            r = run([tool, "-d", path, "-f", fid], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            out[fid] = parse_mxl_info(r.stdout)
    return out


STALE_SECONDS = 3.0                         # écrivain présent mais plus aucune écriture : interruption


def grain_bytes(flow: dict) -> int | None:
    """Taille d'un grain (vidéo : une image) ou d'un échantillon (audio, toutes voies), d'après la définition du
    flux ; None si le format n'est pas connu (le débit est alors affiché inconnu, jamais estimé)."""
    mt = (flow.get("media_type") or "").lower()
    if mt == "video/v210" and flow.get("width") and flow.get("height"):
        return -(-int(flow["width"]) // 48) * 128 * int(flow["height"])     # v210 : 128 octets par groupe de 48 pixels
    if mt == "audio/float32" and flow.get("channels"):
        return 4 * int(flow["channels"])
    return None


def measure(prev: dict | None, head: int | None, at: float, size: int | None, history: list) -> dict | None:
    """Débit mesuré entre deux relevés de l'index de tête : {grain_rate, bytes_per_second, history}."""
    if head is None:
        return None
    out = {"head": head, "at": at, "grain_rate": None, "bytes_per_second": None, "history": history[-24:]}
    if prev and prev.get("head") is not None and at > prev["at"] and head >= prev["head"]:
        rate = (head - prev["head"]) / (at - prev["at"])
        out["grain_rate"] = round(rate, 3)
        if size:
            out["bytes_per_second"] = round(rate * size)
            out["history"] = (history + [[round(at, 1), out["bytes_per_second"]]])[-24:]
    return out


# --- Catalogue publié par le service d'ingest (api sur un autre nœud, Swarm) ----------------------------------------
# MXL est une mémoire partagée d'UN serveur : sous Swarm, l'ingest tourne sur le nœud des applications MXL (worker),
# l'api ailleurs, sans accès au domaine. L'ingest publie alors toutes les CATALOG_INTERVAL s l'état de la racine, les
# domaines et leurs flux (CATALOG_KEY) ; l'api (MXL_CATALOG=1) les lit au lieu du disque. Un catalogue absent ou plus
# vieux que CATALOG_MAX_AGE s n'est jamais présenté comme à jour : racine « unavailable », aucun flux proposé.
# Limite : seuls les domaines listés (avec des flux ou un domain_def.json) et la racine sont sélectionnables.
CATALOG_KEY = "mam:ingest:mxl:catalog"
CATALOG_INTERVAL = 3.0
CATALOG_MAX_AGE = 20.0
CATALOG_MAX_DOMAINS = 32
_CATALOG_CACHE: list = []                   # [instant, (catalogue, âge)] : relu au plus une fois par seconde
_REDIS: list = []


def catalog_mode() -> bool:
    return bool(get_settings().mxl_catalog)


def build_catalog() -> dict:
    """Instantané publié par l'ingest : racine, domaines (comme list_domains) et flux de chacun (comme discover)."""
    base = root()
    state, msg = _local_root_state(base)
    domains = _local_list_domains() if state == "ok" else []
    paths = list(dict.fromkeys([base] + [d["path"] for d in domains]))[:CATALOG_MAX_DOMAINS + 1] if state == "ok" else []
    return {"ts": time.time(), "root": base, "root_state": state, "root_message": msg,
            "domains": domains[:CATALOG_MAX_DOMAINS], "discover": {p: _local_discover(p) for p in paths}}


def _redis():
    if not _REDIS:
        import redis
        _REDIS.append(redis.Redis.from_url(get_settings().redis_url, decode_responses=True,
                                           socket_connect_timeout=2, socket_timeout=2))
    return _REDIS[0]


def catalog(now: float | None = None) -> tuple[dict | None, str | None]:
    """(catalogue à jour, None) ou (None, raison) : absent, périmé ou Redis injoignable."""
    mono = time.monotonic()
    if _CATALOG_CACHE and mono - _CATALOG_CACHE[0] < 1.0:
        return _CATALOG_CACHE[1]
    try:
        raw = _redis().get(CATALOG_KEY)
        snap = json.loads(raw) if raw else None
    except Exception:                           # redis.RedisError, JSON invalide
        result = (None, "catalogue MXL illisible : file de tâches (Redis) injoignable")
    else:
        age = (now or time.time()) - float((snap or {}).get("ts") or 0)
        if not snap:
            result = (None, "service d'ingest MXL hors ligne : aucun catalogue des domaines publié")
        elif age > CATALOG_MAX_AGE:
            result = (None, f"service d'ingest MXL hors ligne : catalogue des domaines non mis à jour depuis {int(age)} s")
        else:
            result = (snap, None)
    _CATALOG_CACHE[:] = [mono, result]
    return result


def _catalog_root_state() -> tuple[str, str | None]:
    snap, why = catalog()
    if snap is None:
        return "unavailable", why
    return snap.get("root_state") or "unavailable", snap.get("root_message")


def _catalog_domain_path(rel: str) -> str:
    base = root()
    if not base:
        raise ValueError("MXL non configuré sur ce serveur")
    rel = _check_rel(rel)
    snap, why = catalog()
    if snap is None:
        raise ValueError(why)
    if snap.get("root_state") != "ok":
        raise ValueError(snap.get("root_message") or "racine des domaines MXL indisponible")
    path = os.path.join(base, rel) if rel else base          # même forme que _local_list_domains
    if path not in (snap.get("discover") or {}):
        raise ValueError(f"domaine « {rel or '(racine)'} » introuvable sous la racine MXL (domaines publiés par le "
                         "service d'ingest : ceux qui contiennent des flux ou un domain_def.json)")
    return path


def _catalog_discover(path: str) -> dict:
    snap, why = catalog()
    if snap is None:
        return {"path": path, "readable": False, "error": why, "flows": []}
    found = (snap.get("discover") or {}).get(path)
    if found is None:
        return {"path": path, "readable": False, "error": "domaine non publié par le service d'ingest MXL", "flows": []}
    return found


# --- Lecture vidéo en direct d'un flux (aperçu, sans enregistrement) ----------------------------------------------
# Session à la demande : le service d'ingest (SDK) lit le flux vidéo avec GStreamer, l'encode en H.264 d'aperçu
# volontairement léger (288 lignes, 12,5 i/s, sans son : démarrage rapide, peu de CPU) et FFmpeg le découpe en HLS
# fMP4 (segments de 1 s, image clé chaque seconde : premiers segments ~2 s après l'ouverture du lecteur) ;
# les segments vont dans le stockage objet (live/mxl-<session>/) et l'API les sert au lecteur du proxy en direct.
# Arrêt : lecteur fermé, plus de spectateur depuis LIVE_KEEPALIVE s, ou LIVE_MAX_SECONDS atteint ; 2 au plus.
LIVE_WANT = "mam:mxl:live:want:"            # + id du flux : {session, path} tant qu'un lecteur le regarde
LIVE_STATE = "mam:mxl:live:state:"          # + session : {flow_id, state, durations, error, started_at}
LIVE_KEEPALIVE = 30
LIVE_MAX_SECONDS = 600
LIVE_MAX_SESSIONS = 2
LIVE_CODECS = "avc1.42E01F"                 # H.264 Constrained Baseline (x264 ultrafast), vidéo seule
LIVE_HEIGHT = 288                           # lignes de l'aperçu (largeur selon le rapport d'image de la source)
LIVE_FRAMERATE = "25/2"                     # 12,5 i/s : images en trop abandonnées avant la conversion (moins de CPU)
LIVE_KEYINT = 13                            # une image clé par seconde à 12,5 i/s : segments de 1 s
LIVE_SEGMENT_SECONDS = 1
LIVE_BITRATE_KBPS = 400


def live_key(session: str, name: str) -> str:
    return f"live/mxl-{session}/{name}"


def live_feeder_args(path: str, flow_id: str) -> list[str]:
    """GStreamer (arguments séparés, sans shell) : flux vidéo MXL → aperçu H.264 léger temps réel → MPEG-TS. La file
    abandonne les images en retard (jamais de retard cumulé si le CPU manque) ; la cadence est réduite avant la
    conversion de couleur et la mise à l'échelle, qui sont les étapes coûteuses sur une source non compressée."""
    s = get_settings()
    return [s.mxl_gst_launch, "-q", "mxlsrc", f"video-flow-id={flow_id}", f"domain={path}", "!",
            "queue", "leaky=downstream", "max-size-buffers=3", "!",
            "videorate", "drop-only=true", "!", f"video/x-raw,framerate={LIVE_FRAMERATE}", "!",
            "videoconvert", "!", "videoscale", "!",
            # 4:2:0 8 bits imposé : une source MXL est en 4:2:2 10 bits (v210) et x264 la garderait (profil High 4:2:2),
            # que les navigateurs ne décodent pas ; le profil annoncé au lecteur est Constrained Baseline (LIVE_CODECS).
            f"video/x-raw,format=I420,height={LIVE_HEIGHT},pixel-aspect-ratio=1/1", "!",
            "x264enc", "speed-preset=ultrafast", "tune=zerolatency", f"key-int-max={LIVE_KEYINT}", f"bitrate={LIVE_BITRATE_KBPS}", "!",
            "video/x-h264,profile=constrained-baseline", "!",
            "h264parse", "config-interval=-1", "!", "mpegtsmux", "!", "fdsink", "fd=1", "sync=false"]


def live_hls_args(out_dir: str) -> list[str]:
    """FFmpeg : MPEG-TS sur l'entrée standard → HLS fMP4 (init.mp4 + segments de 2 s, liste « EVENT »)."""
    from mam import live
    # Analyse d'entrée réduite (défaut : ~5 s de flux lues avant de commencer) : l'entrée est connue (H.264 seul,
    # SPS répété à chaque image clé), les premiers segments sortent ainsi ~1 s après les premières images.
    return ["ffmpeg", "-nostdin", "-v", "error", "-fflags", "nobuffer", "-probesize", "65536", "-analyzeduration", "500000",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-c", "copy",
            "-f", "hls", "-hls_time", str(LIVE_SEGMENT_SECONDS), "-hls_playlist_type", "event",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", live.INIT,
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", f"{out_dir}/seg_%05d.m4s", f"{out_dir}/{live.PLAYLIST}"]


register(MxlConnector())
