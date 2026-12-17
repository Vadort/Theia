"""Limite d'espace des médias dans le stockage objet (MINIO_MAX_SIZE, mam.object_quota)."""
import io
import uuid

import pytest

from mam import object_quota
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus


@pytest.fixture(autouse=True)
def _fresh_cache(ctx, auth_headers):
    object_quota.reset()
    ctx[0].headers.update(auth_headers)
    yield
    object_quota.reset()


def upload(client, data):
    return client.post("/assets", data={"title": "clip"}, files={"file": ("clip.mp4", io.BytesIO(data), "video/mp4")})


@pytest.mark.parametrize("value,expect", [("0", 0), ("", 0), (None, 0), ("500g", 500 * 1024 ** 3),
                                          ("2T", 2 * 1024 ** 4), ("1k", 1024), ("10GB", 10 * 1024 ** 3)])
def test_parse_size(value, expect):
    assert object_quota.parse_size(value) == expect


@pytest.mark.parametrize("value", ["500x", "-1g", "1.5g", "beaucoup"])
def test_parse_size_rejects_unreadable_values(value):
    with pytest.raises(ValueError, match="MINIO_MAX_SIZE"):
        object_quota.parse_size(value)


def test_no_limit_by_default_never_refuses(ctx):
    client, storage, _, _ = ctx
    assert upload(client, b"x" * 2000).status_code == 201


def test_upload_refused_with_clear_message_once_full(ctx, monkeypatch):
    client, storage, Session, _ = ctx
    monkeypatch.setenv("MINIO_MAX_SIZE", "1k")
    assert upload(client, b"a" * 600).status_code == 201
    r = upload(client, b"b" * 600)                       # 600 + 600 > 1024 : refusé, rien n'est écrit
    assert r.status_code == 507
    assert "espace des médias plein" in r.json()["detail"] and "MINIO_MAX_SIZE" in r.json()["detail"]
    assert len(storage.objects) == 1
    with Session() as s:
        assert s.query(Asset).count() == 1


def test_used_bytes_counts_originals_and_derivatives(ctx):
    client, _, Session, _ = ctx
    aid = upload(client, b"a" * 100).json()["id"]
    with Session() as s:
        s.add(Derivative(asset_id=uuid.UUID(aid), kind=DerivativeKind.PROXY, status=DerivativeStatus.READY,
                         format="mp4", storage_key=f"derivatives/{uuid.uuid4()}/proxy.mp4", size_bytes=50))
        s.add(Derivative(asset_id=uuid.UUID(aid), kind=DerivativeKind.PIVOT, status=DerivativeStatus.READY,
                         format="mxf", storage_key=f"derivatives/{uuid.uuid4()}/pivot.mxf", size_bytes=999,
                         uses_original=True))                                   # l'original sert de pivot : rien de plus
        s.commit()
        assert object_quota.used_bytes(s) == 150


def test_recorder_does_not_start_a_recording_when_full(ctx, monkeypatch):
    from mam.config import Settings
    from mam.ingest.recorder import Recorder
    client, _, Session, _ = ctx
    upload(client, b"a" * 600)
    monkeypatch.setenv("MINIO_MAX_SIZE", "0")
    assert Recorder(Session, None, None, settings=Settings()).objects_full() is None
    object_quota.reset()
    monkeypatch.setenv("MINIO_MAX_SIZE", "1k")
    assert Recorder(Session, None, None, settings=Settings()).objects_full() is None      # 600 < 1024
    object_quota.reset()
    monkeypatch.setenv("MINIO_MAX_SIZE", "500")
    assert "espace des médias plein" in Recorder(Session, None, None, settings=Settings()).objects_full()
