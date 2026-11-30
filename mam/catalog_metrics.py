"""Indicateurs métier de la médiathèque (tableau de bord Grafana « Theia — Médiathèque »).

Calculés depuis PostgreSQL par l'API (collecteur d'état, mam.metrics), mis en cache METRICS_CATALOG_TTL secondes
(300 par défaut) : une requête légère par période, quelle que soit la fréquence de collecte de Prometheus.

Sous PostgreSQL, l'extraction du codec, du format et de la hauteur se fait en SQL (seules quelques colonnes par
média transitent) ; sur un autre moteur (tests), depuis le JSON des métadonnées. Les regroupements sont communs.

Cardinalité bornée : codecs (15 premiers) et formats (12 premiers), le reste dans « autre » ; classes fixes pour la
résolution et la durée ; 30 jours glissants pour les créations quotidiennes.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from prometheus_client.core import GaugeMetricFamily

TOP_CODECS = 15
TOP_FORMATS = 12
DAYS = 30
OTHER = "autre"
UNKNOWN = "inconnu"

# Noms de conteneur ffprobe (format_name) → libellé lisible.
FORMATS = {
    "mov,mp4,m4a,3gp,3g2,mj2": "MP4 / MOV", "mxf": "MXF", "matroska,webm": "Matroska / WebM", "mpegts": "MPEG-TS",
    "mpeg": "MPEG-PS", "avi": "AVI", "asf": "WMV / ASF", "flv": "FLV", "dv": "DV", "gxf": "GXF", "wav": "WAV",
    "aiff": "AIFF", "mp3": "MP3", "flac": "FLAC", "ogg": "Ogg", "image2": "Image", "png_pipe": "PNG",
    "jpeg_pipe": "JPEG", "gif": "GIF", "webp_pipe": "WebP", "tiff_pipe": "TIFF", "bmp_pipe": "BMP",
}
# (hauteur maximale incluse, libellé) — classes ordonnées ; rang = position.
RESOLUTIONS = [(576, "SD (≤ 576 lignes)"), (720, "HD 720"), (1080, "Full HD 1080"), (1440, "QHD 1440"),
               (2160, "UHD 2160"), (None, "> UHD")]
DURATIONS = [(60, "< 1 min"), (300, "1 à 5 min"), (1800, "5 à 30 min"), (3600, "30 min à 1 h"),
             (7200, "1 à 2 h"), (None, "> 2 h")]

# Première piste principale de chaque média : audio pour un média audio, vidéo sinon.
PG_SQL = """
SELECT a.status::text AS status,
       a.media_metadata->>'detected_kind' AS kind,
       a.media_metadata->>'format_name' AS format_name,
       main->>'codec_name' AS codec,
       CASE WHEN main->>'height' ~ '^[0-9]+$' THEN (main->>'height')::int END AS height,
       a.duration_seconds, a.size_bytes, a.created_at
FROM assets a
LEFT JOIN LATERAL (
    SELECT s FROM json_array_elements(CASE WHEN json_typeof(a.media_metadata->'streams') = 'array'
                                           THEN a.media_metadata->'streams' ELSE '[]'::json END) s
    WHERE s->>'codec_type' = CASE WHEN a.media_metadata->>'detected_kind' = 'audio' THEN 'audio' ELSE 'video' END
    LIMIT 1) AS st(main) ON true
"""


def _rows(db):
    """(status, kind, format_name, codec, height, duration, size, created_at) pour chaque média."""
    from sqlalchemy import select, text

    from mam.models import Asset
    if db.bind.dialect.name == "postgresql":
        yield from db.execute(text(PG_SQL))
        return
    for status, meta, duration, size, created in db.execute(
            select(Asset.status, Asset.media_metadata, Asset.duration_seconds, Asset.size_bytes, Asset.created_at)):
        meta = meta or {}
        kind = meta.get("detected_kind")
        wanted = "audio" if kind == "audio" else "video"
        main = next((s for s in meta.get("streams") or [] if isinstance(s, dict) and s.get("codec_type") == wanted), {})
        height = main.get("height") if isinstance(main.get("height"), int) else None
        yield (status.value, kind, meta.get("format_name"), main.get("codec_name"), height, duration, size, created)


def format_label(name: str | None) -> str:
    if not name:
        return UNKNOWN
    return FORMATS.get(name, name[:40])


def resolution_class(height: int | None) -> tuple[str, int] | None:
    if height is None:
        return None
    for rank, (limit, label) in enumerate(RESOLUTIONS, 1):
        if limit is None or height <= limit:
            return label, rank
    return None


def duration_class(seconds: float | None) -> tuple[str, int] | None:
    if seconds is None or seconds < 0:
        return None
    for rank, (limit, label) in enumerate(DURATIONS, 1):
        if limit is None or seconds < limit:
            return label, rank
    return None


def _top(counter: Counter, n: int) -> Counter:
    """Les n valeurs les plus fréquentes ; le reste regroupé sous « autre »."""
    if len(counter) <= n:
        return counter
    kept = Counter(dict(counter.most_common(n)))
    kept[OTHER] += sum(counter.values()) - sum(kept.values())
    return kept


def collect(db, now: float) -> list:
    by_kind_status, sizes, durations = Counter(), defaultdict(float), defaultdict(float)
    codecs, formats, resolutions, ranges, daily = Counter(), Counter(), Counter(), Counter(), Counter()
    today = datetime.fromtimestamp(now, timezone.utc).date()
    first_day = today - timedelta(days=DAYS - 1)
    for status, kind, fmt, codec, height, duration, size, created in _rows(db):
        kind = kind or UNKNOWN
        by_kind_status[(kind, status)] += 1
        sizes[kind] += size or 0
        if duration and kind in ("video", "audio"):
            durations[kind] += duration
        formats[format_label(fmt)] += 1
        if kind in ("video", "audio", "image"):
            codecs[(kind, codec or UNKNOWN)] += 1
        if kind == "video":
            res = resolution_class(height)
            resolutions[res or ("inconnue", len(RESOLUTIONS) + 1)] += 1
        if kind in ("video", "audio"):
            rng = duration_class(duration)
            ranges[rng or ("inconnue", len(DURATIONS) + 1)] += 1
        if created is not None:
            day = (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()
            if first_day <= day <= today:
                daily[day] += 1

    m_assets = GaugeMetricFamily("mam_catalog_assets", "Médias par type détecté (video, audio, image, unknown, inconnu = "
                                 "pas encore indexé) et statut", labels=["kind", "status"])
    for (kind, status), n in sorted(by_kind_status.items()):
        m_assets.add_metric([kind, status], n)
    m_codec = GaugeMetricFamily("mam_catalog_assets_by_codec", "Médias par codec de la piste principale (vidéo, ou audio "
                                f"pour un média audio) ; {TOP_CODECS} premiers par type, le reste dans « autre »",
                                labels=["kind", "codec"])
    for kind in sorted({k for k, _ in codecs}):
        for codec, n in sorted(_top(Counter({c: n for (k, c), n in codecs.items() if k == kind}), TOP_CODECS).items()):
            m_codec.add_metric([kind, codec], n)
    m_format = GaugeMetricFamily("mam_catalog_assets_by_format", f"Médias par format de conteneur ({TOP_FORMATS} premiers)",
                                 labels=["format"])
    for fmt, n in sorted(_top(formats, TOP_FORMATS).items()):
        m_format.add_metric([fmt], n)
    m_res = GaugeMetricFamily("mam_catalog_assets_by_resolution", "Médias vidéo par classe de résolution (hauteur en lignes) ; "
                              "rank : ordre d'affichage", labels=["resolution", "rank"])
    for (label, rank), n in sorted(resolutions.items(), key=lambda x: x[0][1]):
        m_res.add_metric([label, str(rank)], n)
    m_dur = GaugeMetricFamily("mam_catalog_assets_by_duration", "Médias vidéo et audio par tranche de durée ; rank : ordre "
                              "d'affichage", labels=["range", "rank"])
    for (label, rank), n in sorted(ranges.items(), key=lambda x: x[0][1]):
        m_dur.add_metric([label, str(rank)], n)
    m_size = GaugeMetricFamily("mam_catalog_size_bytes", "Volume des originaux par type de média (octets)", labels=["kind"])
    for kind, total in sorted(sizes.items()):
        m_size.add_metric([kind], total)
    m_duration = GaugeMetricFamily("mam_catalog_duration_seconds", "Durée cumulée des médias vidéo et audio (secondes)",
                                   labels=["kind"])
    for kind in ("video", "audio"):
        m_duration.add_metric([kind], durations.get(kind, 0.0))
    m_daily = GaugeMetricFamily("mam_catalog_assets_created_daily", f"Médias présents créés chaque jour (UTC) sur les {DAYS} "
                                "derniers jours, d'après la base (médias supprimés depuis non comptés)", labels=["day"])
    for i in range(DAYS):
        day = first_day + timedelta(days=i)
        m_daily.add_metric([day.isoformat()], daily.get(day, 0))
    m_ts = GaugeMetricFamily("mam_catalog_computed_timestamp_seconds", "Date du dernier calcul des indicateurs de la médiathèque")
    m_ts.add_metric([], now)
    return [m_assets, m_codec, m_format, m_res, m_dur, m_size, m_duration, m_daily, m_ts]
