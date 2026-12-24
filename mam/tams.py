"""TAMS (Time-addressable Media Store, API ouverte de la BBC, github.com/bbc/tams) : correspondance avec Theia.

Source = le média ; Flow = une de ses versions techniques (original, proxy, direct) ; Segment = un fichier posé sur la ligne de
temps du Flow, qui commence à 0:0. Rien n'est copié ni enregistré en plus : tout se déduit des assets, des dérivés et des
enregistrements d'ingest. Un fichier déposé forme un seul segment ; un direct, un segment toutes les 2 s environ.

Identifiants : la Source d'un média porte l'identifiant de l'asset ; les autres (image, sons, Flows) s'en déduisent par un masque
fixe, réversible : retrouver l'asset d'un Flow ne demande aucune table."""
from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from fractions import Fraction

from mam import live
from mam.models import AppSetting, Asset, DerivativeKind, DerivativeStatus, IngestRecording

API_VERSION = "8.2"
SETTING_KEY = "tams"
DEFAULTS = {"enabled": False, "live_days": 0}
KEPT = "kept"                        # direct terminé dont les segments sont gardés pour TAMS (ingest_recordings.live_status)
LIVE_STATES = (*live.PLAYABLE, KEPT)
MULTI, VIDEO, AUDIO = (f"urn:x-nmos:format:{k}" for k in ("multi", "video", "audio"))
IMAGE = "urn:x-tam:format:image"
RENDITIONS = {"original": "Original", "proxy": "Proxy", "live": "Direct"}
MAX_AUDIO = 16
NS = 1_000_000_000
STORAGE_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:theia:tams:storage"))

CODECS = {"h264": "video/h264", "hevc": "video/h265", "mpeg2video": "video/mpeg", "av1": "video/av1", "vp9": "video/vp9", "vp8": "video/vp8",
          "prores": "video/prores", "dnxhd": "video/vc3", "mjpeg": "video/jpeg", "jpeg2000": "video/jp2", "rawvideo": "video/raw",
          "aac": "audio/aac", "mp2": "audio/mpeg", "mp3": "audio/mpeg", "ac3": "audio/ac3", "eac3": "audio/eac3", "opus": "audio/opus",
          "flac": "audio/flac", "vorbis": "audio/vorbis"}
CONTAINERS = {"mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "mxf": "application/mxf", "ts": "video/mp2t", "m2ts": "video/mp2t",
              "mts": "video/mp2t", "mkv": "video/x-matroska", "webm": "video/webm", "avi": "video/x-msvideo", "mpg": "video/mpeg", "mpeg": "video/mpeg",
              "m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg", "aac": "audio/aac",
              "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "tif": "image/tiff", "tiff": "image/tiff", "webp": "image/webp", "gif": "image/gif"}
INTERLACE = {"progressive": "progressive", "tt": "interlaced_tff", "tb": "interlaced_tff", "bb": "interlaced_bff", "bt": "interlaced_bff"}
COVERS = ("png", "mjpeg", "bmp", "gif")      # pochette jointe à un fichier : flux « vidéo » qui n'est pas une vidéo
TS_RE = re.compile(r"^(-?)(\d+):(\d{1,9})$")
RANGE_RE = re.compile(r"^([\[(])?(-?\d+:\d{1,9})?(_(-?\d+:\d{1,9})?)?([\])])?$")


def get_config(db) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


# --- Temps ----------------------------------------------------------------------------------------------------------

def nanos(seconds: float) -> int:
    return round(float(seconds) * NS)


def ts(ns: int) -> str:
    """Nanosecondes → « secondes:nanosecondes »."""
    sign, ns = ("-" if ns < 0 else ""), abs(ns)
    return f"{sign}{ns // NS}:{ns % NS}"


def parse_ts(text: str) -> int:
    m = TS_RE.match(text)
    if m is None:
        raise ValueError(f"instant TAMS illisible : {text!r}")
    ns = int(m.group(2)) * NS + int(m.group(3))
    return -ns if m.group(1) else ns


def timerange(start: int, end: int) -> str:
    return f"[{ts(start)}_{ts(end)})" if end > start else "()"


def parse_range(text: str) -> tuple[int | None, bool, int | None, bool] | None:
    """« [a_b) » → (début, inclus, fin, incluse) ; borne absente : None, sans limite. Intervalle vide « () » : None."""
    m = RANGE_RE.match(text or "")
    if m is None:
        raise ValueError(f"intervalle TAMS illisible : {text!r}")
    opening, a, tail, b, closing = m.groups()
    if a is None and tail is None:
        if not text or text in ("()", "(", ")"):
            return None
        raise ValueError(f"intervalle TAMS illisible : {text!r}")
    start = parse_ts(a) if a else None
    end = start if tail is None else (parse_ts(b) if b else None)
    return start, opening != "(", end, closing != ")"


def overlaps(wanted: tuple | None, start: int, end: int) -> bool:
    """Le segment [start, end[ (instant [start] si end == start) touche-t-il l'intervalle demandé ?"""
    if wanted is None:
        return False
    a, a_in, b, b_in = wanted
    last = end if end == start else end - 1                      # dernier instant du segment, en nanosecondes
    return (b is None or start < b or (b_in and start == b)) and (a is None or last > a or (a_in and last == a))


# --- Identifiants ---------------------------------------------------------------------------------------------------

def _mask(label: str) -> int:
    raw = bytearray(hashlib.sha256(f"theia:tams:{label}".encode()).digest()[:16])
    raw[6] &= 0x0F                                               # version et variante de l'UUID inchangées
    raw[8] &= 0x3F
    return int.from_bytes(raw, "big")


PARTS = ("", "v", *(f"a{i}" for i in range(MAX_AUDIO)))
SOURCE_MASKS = {p: _mask(f"source:{p}") if p else 0 for p in PARTS}
FLOW_MASKS = {(r, p): _mask(f"flow:{r}:{p}") for r in RENDITIONS for p in PARTS}


def source_uuid(asset_id: uuid.UUID, part: str = "") -> str:
    return str(uuid.UUID(int=asset_id.int ^ SOURCE_MASKS[part]))


def flow_uuid(asset_id: uuid.UUID, rendition: str, part: str = "") -> str:
    return str(uuid.UUID(int=asset_id.int ^ FLOW_MASKS[rendition, part]))


def asset_candidates(entity_id: uuid.UUID, flows: bool) -> list[uuid.UUID]:
    """Assets dont cette Source (ou ce Flow) pourrait venir ; un seul existe, les autres sont des tirages au hasard."""
    return [uuid.UUID(int=entity_id.int ^ m) for m in (FLOW_MASKS if flows else SOURCE_MASKS).values()]


# --- Contenu technique ----------------------------------------------------------------------------------------------

def _rate(value) -> Fraction | None:
    try:
        rate = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if 0 < rate <= 1000 else None


def _positive(value) -> int | None:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def codec(name: str | None, kind: str) -> str:
    if name in CODECS:
        return CODECS[name]
    if name and name.startswith("pcm_"):
        return "audio/x-raw-float" if name.startswith("pcm_f") else "audio/x-raw-int"
    return f"{kind}/x-{re.sub(r'[^a-z0-9.-]', '-', (name or 'unknown').lower())}"


def container(filename: str | None, mime: str | None = None) -> str:
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return CONTAINERS.get(ext) or (mime if mime and re.fullmatch(r"[^\s/]+/[^\s/;]+", mime) else "application/octet-stream")


@dataclass
class Essence:
    part: str                        # « » (seul) | v | a0…
    format: str
    codec: str
    parameters: dict
    index: int = 0                   # rang parmi les pistes du même type


def _video(s: dict) -> Essence | None:
    w, h = _positive(s.get("width")), _positive(s.get("height"))
    if not w or not h:
        return None
    p: dict = {"frame_width": w, "frame_height": h}
    rate = _rate(s.get("r_frame_rate"))
    p.update({"frame_rate": {"numerator": rate.numerator, "denominator": rate.denominator}} if rate else {"vfr": True})
    if mode := INTERLACE.get(s.get("field_order")):
        p["interlace_mode"] = mode
    pix = s.get("pix_fmt") or ""
    if m := re.match(r"yuvj?(4\d\d)p(\d{2})?", pix):
        p.update(bit_depth=int(m.group(2) or 8), component_type="YCbCr")
        if m.group(1) in ("420", "422", "444"):
            p.update(zip(("horiz_chroma_subs", "vert_chroma_subs"), {"420": (2, 2), "422": (2, 1), "444": (1, 1)}[m.group(1)]))
    return Essence("v", VIDEO, codec(s.get("codec_name"), "video"), p)


def essences(metadata: dict | None) -> list[Essence]:
    """Pistes d'un fichier, d'après l'analyse de l'indexation (ou ffprobe résumé) : une image au plus, puis les sons."""
    meta = metadata or {}
    streams = [s for s in meta.get("streams") or [] if isinstance(s, dict)]
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if meta.get("detected_kind") == "image":
        v = _video(videos[0]) if videos else None
        return [Essence("", IMAGE, v.codec.replace("video/", "image/"), {k: v.parameters[k] for k in ("frame_width", "frame_height")})] if v else []
    out = [e for s in videos if s.get("codec_name") not in COVERS or len(videos) == 1 and s.get("r_frame_rate") != "90000/1"
           for e in [_video(s)] if e][:1]
    for i, s in enumerate([s for s in streams if s.get("codec_type") == "audio"][:MAX_AUDIO]):
        rate, channels = _positive(s.get("sample_rate")), _positive(s.get("channels"))
        if rate and channels:
            out.append(Essence(f"a{i}", AUDIO, codec(s.get("codec_name"), "audio"), {"sample_rate": rate, "channels": channels}, i))
    if len(out) == 1:
        out[0].part = ""
    return out


def flow_documents(ids, source_ids, tracks: list[Essence], container_type: str, common: dict, init_segments: bool = False) -> list[dict]:
    """Flows d'un fichier : un seul s'il n'a qu'une piste ; sinon un Flow « multi » qui porte les segments, suivi d'un Flow par
    piste. `ids` et `source_ids` : fonctions partie → identifiant."""
    init = {"init_segments": True} if init_segments else {}
    if len(tracks) == 1:
        t = tracks[0]
        return [{"id": ids(""), "source_id": source_ids(""), **common, "format": t.format, "codec": t.codec, "container": container_type,
                 "essence_parameters": {**t.parameters, **init}}]
    items = [{"id": ids(t.part), "role": "video" if t.part == "v" else f"audio {t.index + 1}", "container_mapping": {"format_track_index": t.index}}
             for t in tracks]
    main = {"id": ids(""), "source_id": source_ids(""), **common, "format": MULTI, "container": container_type, "flow_collection": items}
    if init:
        main["essence_parameters"] = init
    shared = {k: v for k, v in common.items() if k not in ("avg_bit_rate", "segment_duration")}
    return [main, *({"id": ids(t.part), "source_id": source_ids(t.part), **shared, "format": t.format, "codec": t.codec,
                     "essence_parameters": dict(t.parameters), "collected_by": [main["id"]]} for t in tracks)]


# --- Médias de Theia ------------------------------------------------------------------------------------------------

@dataclass
class Segment:
    object_id: str
    start: int
    end: int
    offset: int | None = None        # ts_offset, s'il est connu et non nul
    init_id: str | None = None


@dataclass
class Item:
    """Un média vu par TAMS : asset (s'il existe déjà) et direct lisible (en cours, ou gardé)."""
    asset_id: uuid.UUID
    folder_id: uuid.UUID | None
    asset: Asset | None = None
    recording: IngestRecording | None = None
    live_audio: bool = True          # piste son du direct (lue dans le segment d'initialisation)
    segments: dict[str, list[Segment]] = field(default_factory=dict)     # par Flow porteur de segments

    @property
    def title(self) -> str:
        return self.asset.title if self.asset is not None else self.recording.title or self.recording.source_name

    @property
    def created(self):
        return self.asset.created_at if self.asset is not None else self.recording.started_at


def _iso(value) -> str | None:
    if value is None:
        return None
    from datetime import timezone
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def tags_of(item: Item, rendition: str | None = None) -> dict:
    out: dict = {"_theia_rendition": rendition} if rendition else {}
    a = item.asset
    if a is not None:
        out.update(_theia_code=a.code, _theia_filename=a.filename)
        for key, value in (a.fields or {}).items():
            if isinstance(value, list):
                out[f"_theia_field_{key}"] = [str(v) for v in value]
            elif value not in (None, "") and not isinstance(value, dict):
                out[f"_theia_field_{key}"] = str(value).lower() if isinstance(value, bool) else str(value)
    return out


def object_id(rendition: str, owner: uuid.UUID, number: int | str) -> str:
    return f"{rendition}-{owner}-{number}"


OBJECT_RE = re.compile(r"^(original|proxy|live)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})-(\d{1,7}|init)$")


def parse_object(value: str) -> tuple[str, uuid.UUID, str] | None:
    m = OBJECT_RE.match(value)
    return (m.group(1), uuid.UUID(m.group(2)), m.group(3)) if m and (m.group(3) != "init" or m.group(1) == "live") else None


def proxy_of(asset: Asset):
    return next((d for d in asset.derivatives if d.kind is DerivativeKind.PROXY and d.status is DerivativeStatus.READY), None)


def _live_tracks(item: Item, reference: list[Essence]) -> list[Essence]:
    """Pistes du proxy en direct (mam.live.live_args) : H.264 et AAC stéréo ; taille et cadence connues une fois le média analysé."""
    video = next((e for e in reference if e.format == VIDEO), None)
    params = dict(video.parameters) if video else {}
    from mam.config import get_settings
    height = min(get_settings().proxy_max_height, params.get("frame_height") or 1080)
    width = round((params.get("frame_width") or 1920) * height / (params.get("frame_height") or 1080) / 2) * 2
    p = {"frame_width": width, "frame_height": height // 2 * 2, "interlace_mode": "progressive",
         **({"frame_rate": params["frame_rate"]} if params.get("frame_rate") else {"vfr": True})}
    out = [Essence("v", VIDEO, "video/h264", p)]
    if item.live_audio:
        out.append(Essence("a0", AUDIO, "audio/aac", {"sample_rate": 48000, "channels": 2}))
    else:
        out[0].part = ""
    return out


def flows_of(item: Item) -> list[dict]:
    """Flows du média, celui qui porte les segments en premier pour chaque version ; remplit `item.segments`."""
    out: list[dict] = []
    aid, a, r = item.asset_id, item.asset, item.recording
    tracks = essences(a.media_metadata) if a is not None else []
    duration = nanos(a.duration_seconds or 0) if a is not None else 0

    def add(rendition: str, parts: list[Essence], container_type: str, segments: list[Segment], size: int | None, status: str, **extra) -> None:
        end = segments[-1].end if segments else 0
        common = {"label": item.title, "description": RENDITIONS[rendition], "created": _iso(item.created), "read_only": True, "status": status,
                  "timerange": "[0:0]" if segments and not end else timerange(0, end), "tags": tags_of(item, rendition), **extra}
        if size and end:
            common["avg_bit_rate"] = max(1, round(size * 8 / (end / NS) / 1000))
        docs = flow_documents(lambda p: flow_uuid(aid, rendition, p), lambda p: source_uuid(aid, p), parts, container_type, common, rendition == "live")
        item.segments[docs[0]["id"]] = segments
        out.extend(docs)

    if a is not None and tracks:
        still = tracks[0].format == IMAGE
        stamp = {"metadata_updated": _iso(a.updated_at), "segments_updated": _iso(a.file_version_at or a.created_at)}
        start = (a.media_metadata or {}).get("start_time")
        whole = [Segment(object_id("original", aid, a.file_version), 0, 0 if still else duration, -nanos(start) if start else None)] if still or duration else []
        add("original", tracks, container(a.filename, a.mime_type), whole, a.size_bytes, "closed_complete", generation=0, metadata_version=str(a.file_version), **stamp)
        proxy = proxy_of(a)
        if proxy is not None and duration and (proxy.format or "").lower() in CONTAINERS:
            parts = []
            video = next((e for e in tracks if e.format == VIDEO), None)
            if video and proxy.width and proxy.height:
                keep = {k: video.parameters[k] for k in ("frame_rate", "vfr") if k in video.parameters}
                parts.append(Essence("v", VIDEO, "video/h264", {"frame_width": proxy.width, "frame_height": proxy.height, "interlace_mode": "progressive", **keep}))
            if any(e.format == AUDIO for e in tracks):
                parts.append(Essence("a0", AUDIO, "audio/aac", {"sample_rate": 48000, "channels": 2}))
            if len(parts) == 1:
                parts[0].part = ""
            if parts:
                add("proxy", parts, CONTAINERS[proxy.format.lower()], [Segment(object_id("proxy", aid, a.file_version), 0, duration)], proxy.size_bytes,
                    "closed_complete", generation=1, metadata_version=str(a.file_version), **{**stamp, "segments_updated": _iso(proxy.updated_at)})
    if r is not None and r.live_segments and r.live_status in LIVE_STATES:
        segments, at, init = [], 0, object_id("live", r.id, "init")
        for i, d in enumerate(r.live_segments):
            segments.append(Segment(object_id("live", r.id, i), at, at + nanos(d), None, init))
            at += nanos(d)
        add("live", _live_tracks(item, tracks), "video/iso.segment", segments, None, "ingesting" if r.live_status == "live" else "closed_complete",
            generation=1, segment_duration={"numerator": live.SEGMENT_SECONDS, "denominator": 1}, segments_updated=_iso(r.updated_at))
    return out


def sources_of(item: Item, flows: list[dict]) -> list[dict]:
    """Sources du média : la principale (identifiant de l'asset), puis une par piste s'il y en a plusieurs."""
    seen: dict[str, dict] = {}
    updated = item.asset.updated_at if item.asset is not None else item.recording.updated_at
    main = str(item.asset_id)
    for f in flows:
        doc = seen.setdefault(f["source_id"], {
            "id": f["source_id"], "format": f["format"], "label": item.title, "created": _iso(item.created), "updated": _iso(updated), "tags": tags_of(item)})
        if f["source_id"] != main:
            doc["collected_by"] = [main]
        for c in f.get("flow_collection") or []:
            child = next(x for x in flows if x["id"] == c["id"])
            items = doc.setdefault("source_collection", [])
            if child["source_id"] not in [x["id"] for x in items]:
                items.append({"id": child["source_id"], "role": c["role"]})
        if f["format"] == MULTI:
            doc["format"] = MULTI
    return sorted(seen.values(), key=lambda s: s["id"] != main)


# --- Segments du direct gardés --------------------------------------------------------------------------------------

def release_live(db, storage, recording: IngestRecording) -> None:
    """Proxy définitif prêt : segments du direct supprimés, ou gardés le temps demandé dans Paramètres → TAMS."""
    cfg = get_config(db)
    if cfg["enabled"] and cfg["live_days"] and recording.live_status == "complete" and recording.live_segments:
        recording.live_status = KEPT
    else:
        live.drop_live(storage, recording)


def sweep_live(session_factory, storage=None, now=None) -> int:
    """Segments gardés au-delà du délai (ou réglage désactivé) : supprimés."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import func, select
    with session_factory() as db:
        cfg = get_config(db)
        q = select(IngestRecording).where(IngestRecording.live_status == KEPT)
        if cfg["enabled"] and cfg["live_days"]:
            limit = (now or datetime.now(timezone.utc)) - timedelta(days=cfg["live_days"])
            q = q.where(func.coalesce(IngestRecording.ended_at, IngestRecording.started_at) < limit)
        rows = list(db.scalars(q.limit(200)))
        if rows and storage is None:
            from mam.storage import get_storage
            storage = get_storage()
        for r in rows:
            live.drop_live(storage, r)
        db.commit()
        return len(rows)
