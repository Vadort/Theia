"""Indicateurs de la médiathèque (mam_catalog_*) : regroupements, cardinalité bornée, cache, et même résultat par la
requête SQL PostgreSQL (conteneur postgres réel, si Docker et l'image sont disponibles)."""
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from mam import catalog_metrics as cm
from mam.models import Asset, AssetStatus

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def meta(kind, fmt, codec, height=None, audio_codec="aac"):
    streams = []
    if kind in ("video", "image"):
        streams.append({"codec_type": "video", "codec_name": codec, "width": 1920, "height": height})
    if kind in ("video", "audio"):
        streams.append({"codec_type": "audio", "codec_name": codec if kind == "audio" else audio_codec})
    return {"detected_kind": kind, "format_name": fmt, "streams": streams}


SAMPLES = [  # (statut, métadonnées, durée, taille, jours avant NOW)
    (AssetStatus.INDEXED, meta("video", "mov,mp4,m4a,3gp,3g2,mj2", "h264", 1080), 45.0, 1000, 0),
    (AssetStatus.INDEXED, meta("video", "mxf", "mpeg2video", 1080), 3600.5, 5000, 1),
    (AssetStatus.INDEXED, meta("video", "mpegts", "h264", 556), 600.0, 300, 1),
    (AssetStatus.INDEXED, meta("video", "mov,mp4,m4a,3gp,3g2,mj2", "prores", 2160), 7300.0, 9000, 40),   # hors 30 j
    (AssetStatus.INDEXED, meta("audio", "wav", "pcm_s24le"), 120.0, 200, 2),
    (AssetStatus.INDEXED, meta("image", "png_pipe", "png", 1080), None, 50, 2),
    (AssetStatus.FAILED, {"detected_kind": "unknown", "format_name": "", "streams": []}, None, 10, 3),
    (AssetStatus.PENDING, None, None, 70, 0),
]


def fill(Session):
    with Session() as s:
        for i, (status, md, dur, size, days) in enumerate(SAMPLES):
            s.add(Asset(title=f"a{i}", filename=f"a{i}.bin", mime_type="video/mp4", size_bytes=size,
                        storage_key=f"k/{uuid.uuid4()}", status=status, media_metadata=md, duration_seconds=dur,
                        created_at=NOW - timedelta(days=days)))
        s.commit()


def as_dict(families):
    out = {}
    for fam in families:
        for sample in fam.samples:
            out[(fam.name, tuple(sorted(sample.labels.items())))] = sample.value
    return out


def value(d, name, **labels):
    return d.get((name, tuple(sorted(labels.items()))))


def check(d):
    assert value(d, "mam_catalog_assets", kind="video", status="indexed") == 4
    assert value(d, "mam_catalog_assets", kind="inconnu", status="pending") == 1           # pas encore indexé
    assert value(d, "mam_catalog_assets", kind="unknown", status="failed") == 1
    assert value(d, "mam_catalog_assets_by_codec", kind="video", codec="h264") == 2
    assert value(d, "mam_catalog_assets_by_codec", kind="video", codec="mpeg2video") == 1
    assert value(d, "mam_catalog_assets_by_codec", kind="audio", codec="pcm_s24le") == 1   # piste audio d'un média audio
    assert value(d, "mam_catalog_assets_by_codec", kind="image", codec="png") == 1
    assert value(d, "mam_catalog_assets_by_format", format="MP4 / MOV") == 2
    assert value(d, "mam_catalog_assets_by_format", format="MXF") == 1
    assert value(d, "mam_catalog_assets_by_format", format="inconnu") == 2                 # vide et non indexé
    assert value(d, "mam_catalog_assets_by_resolution", resolution="Full HD 1080", rank="3") == 2
    assert value(d, "mam_catalog_assets_by_resolution", resolution="SD (≤ 576 lignes)", rank="1") == 1
    assert value(d, "mam_catalog_assets_by_resolution", resolution="UHD 2160", rank="5") == 1
    assert value(d, "mam_catalog_assets_by_duration", range="< 1 min", rank="1") == 1
    assert value(d, "mam_catalog_assets_by_duration", range="5 à 30 min", rank="3") == 1
    assert value(d, "mam_catalog_assets_by_duration", range="1 à 2 h", rank="5") == 1     # 3600,5 s
    assert value(d, "mam_catalog_assets_by_duration", range="> 2 h", rank="6") == 1
    assert value(d, "mam_catalog_assets_by_duration", range="1 à 5 min", rank="2") == 1   # audio 120 s
    assert value(d, "mam_catalog_size_bytes", kind="video") == 15300
    assert value(d, "mam_catalog_duration_seconds", kind="video") == pytest.approx(11545.5)
    days = {k[1][0][1]: v for k, v in d.items() if k[0] == "mam_catalog_assets_created_daily"}
    assert len(days) == cm.DAYS and days["2026-11-30"] == 2 and days["2026-11-29"] == 2 and sum(days.values()) == 7


def test_catalog_aggregation(ctx):
    _, _, Session, _ = ctx
    fill(Session)
    with Session() as db:
        check(as_dict(cm.collect(db, NOW.timestamp())))


def test_cardinality_bounded():
    from collections import Counter
    top = cm._top(Counter({f"c{i}": i + 1 for i in range(40)}), cm.TOP_CODECS)
    assert len(top) == cm.TOP_CODECS + 1 and top[cm.OTHER] == sum(range(1, 26))
    assert cm.format_label("x" * 100) == "x" * 40 and cm.format_label(None) == cm.UNKNOWN
    assert cm.resolution_class(None) is None and cm.resolution_class(4320) == ("> UHD", 6)
    assert cm.duration_class(None) is None and cm.duration_class(59.9) == ("< 1 min", 1)


def test_collector_caches_catalog_and_survives_failure(ctx, monkeypatch):
    from mam.metrics import StateCollector
    _, _, Session, _ = ctx
    fill(Session)
    calls = []
    real = cm.collect
    monkeypatch.setattr(cm, "collect", lambda db, now: calls.append(now) or real(db, now))
    clock = [NOW.timestamp()]
    col = StateCollector(Session, redis_client=None, ttl=0, clock=lambda: clock[0])
    col.catalog_ttl = 300
    names = lambda: {f.name for f in col.collect()}                       # noqa: E731
    assert "mam_catalog_assets_by_codec" in names()
    clock[0] += 60
    names()
    assert len(calls) == 1                                                # en cache (5 min)
    monkeypatch.setattr(cm, "collect", lambda db, now: (_ for _ in ()).throw(RuntimeError("base lente")))
    clock[0] += 400
    assert "mam_catalog_assets_by_codec" in names()                       # échec : dernières valeurs conservées


def _pg_image():
    if not shutil.which("docker"):
        return None
    image = "postgres:16-alpine"
    return image if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0 else None


@pytest.mark.skipif(_pg_image() is None, reason="Docker ou image postgres:16-alpine absents (pas de téléchargement en test)")
def test_postgres_sql_path_gives_same_result():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from mam.db import Base
    name = f"mam-catalog-pg-{uuid.uuid4().hex[:6]}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=test", "-p", "127.0.0.1::5432",
                    _pg_image()], check=True, capture_output=True)
    try:
        port = subprocess.run(["docker", "port", name, "5432"], check=True, capture_output=True, text=True).stdout.split(":")[-1].strip()
        engine = create_engine(f"postgresql+psycopg://postgres:test@127.0.0.1:{port}/postgres")
        for _ in range(60):
            try:
                with engine.connect():
                    break
            except Exception:
                time.sleep(0.5)
        Base.metadata.create_all(engine)
        Session = sessionmaker(engine, expire_on_commit=False)
        fill(Session)
        with Session() as db:
            assert db.bind.dialect.name == "postgresql"
            check(as_dict(cm.collect(db, NOW.timestamp())))
        engine.dispose()
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
