import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from mam.db import Base
from mam.models import Asset, AssetStatus


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    # SQLite n'applique les clés étrangères (ON DELETE CASCADE) que si on l'active.
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def make_asset(**kw):
    data = dict(title="Clip", filename="clip.mp4", mime_type="video/mp4", size_bytes=1024, storage_key="k/clip.mp4")
    data.update(kw)
    return Asset(**data)


def test_asset_defaults(session):
    asset = make_asset()
    session.add(asset)
    session.commit()
    session.refresh(asset)
    assert asset.id is not None
    assert asset.status is AssetStatus.PENDING
    assert asset.duration_seconds is None
    assert asset.created_at is not None


def test_status_values():
    assert [s.value for s in AssetStatus] == ["pending", "processing", "indexed", "failed"]


def test_status_and_metadata_roundtrip(session):
    asset = make_asset(status=AssetStatus.INDEXED, duration_seconds=12.5, media_metadata={"codec": "h264"})
    session.add(asset)
    session.commit()
    session.expire_all()
    loaded = session.get(Asset, asset.id)
    assert loaded.status is AssetStatus.INDEXED
    assert loaded.media_metadata == {"codec": "h264"}


from sqlalchemy.exc import IntegrityError  # noqa: E402

from mam.models import Derivative, DerivativeKind, DerivativeStatus  # noqa: E402


def make_derivative(asset, kind=DerivativeKind.THUMBNAIL, **kw):
    data = dict(asset=asset, kind=kind, format="jpeg", storage_key=f"derivatives/{asset.id}/{kind.value}.jpg")
    data.update(kw)
    return Derivative(**data)


def test_derivative_defaults(session):
    asset = make_asset()
    deriv = make_derivative(asset)
    session.add_all([asset, deriv])
    session.commit()
    session.refresh(deriv)
    assert deriv.status is DerivativeStatus.PENDING
    assert deriv.attempts == 0
    assert deriv.width is None and deriv.size_bytes is None
    assert asset.derivatives == [deriv]


def test_one_derivative_per_asset_and_kind(session):
    asset = make_asset()
    session.add_all([asset, make_derivative(asset)])
    session.commit()
    session.add(make_derivative(asset, storage_key="autre"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    session.add(make_derivative(asset, kind=DerivativeKind.PROXY, format="mp4",
                                storage_key=f"derivatives/{asset.id}/proxy.mp4"))
    session.commit()
    assert {d.kind for d in asset.derivatives} == {DerivativeKind.THUMBNAIL, DerivativeKind.PROXY}


def test_deleting_asset_deletes_derivatives(session):
    asset = make_asset()
    session.add_all([asset, make_derivative(asset)])
    session.commit()
    session.delete(asset)
    session.commit()
    assert session.query(Derivative).count() == 0


def test_derivative_status_values():
    assert [s.value for s in DerivativeStatus] == ["pending", "processing", "ready", "failed"]
