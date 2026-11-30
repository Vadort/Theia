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
                    channels=d.get("channel_count") if isinstance(d.get("channel_count"), int) else None)


def discover(domain: str) -> dict:
    """Flux d'un domaine autorisé : {path, readable, error, flows: [FlowInfo…]} (flux actifs d'abord)."""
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


def capabilities(gst_inspect: str | None = None, run=subprocess.run) -> dict:
    """Enregistrement MXL possible dans ce conteneur ? {available, reason, missing} — sans rien simuler."""
    s = get_settings()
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
        if domain not in domains or not DOMAIN_RE.match(domain):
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
        return ValidatedConfig(listen_port=None, config={"domain": domain, "video_flow_id": video, "audio_flow_id": audio})

    def capture_args(self, listen_port, config, secret, output_path, max_seconds, max_bytes):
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
        return f"domaine {config['domain']}, vidéo {config['video_flow_id']}{audio}"


register(MxlConnector())
