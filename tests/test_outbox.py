import uuid

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from mam.db import Base
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, SearchOutbox


@pytest.fixture
def Session():
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def outbox(Session):
    with Session() as s:
        return [r.asset_id for r in s.query(SearchOutbox).order_by(SearchOutbox.id)]


def version(Session, asset_id):
    with Session() as s:
        return s.get(Asset, asset_id).version


def new_asset(Session):
    with Session() as s:
        asset = Asset(title="t", filename="f.mp4", mime_type="video/mp4", size_bytes=1, storage_key=str(uuid.uuid4()))
        s.add(asset)
        s.commit()
        return asset.id


def test_insert_writes_outbox_with_version_1(Session):
    asset_id = new_asset(Session)
    assert outbox(Session) == [asset_id]
    assert version(Session, asset_id) == 1


def test_update_bumps_version_and_writes_outbox(Session):
    asset_id = new_asset(Session)
    with Session() as s:
        asset = s.get(Asset, asset_id)
        asset.status = AssetStatus.INDEXED
        s.commit()
        assert asset.version == 2  # rechargé depuis la base après l'incrément SQL
    assert outbox(Session) == [asset_id, asset_id]


def test_derivative_change_bumps_parent(Session):
    asset_id = new_asset(Session)
    with Session() as s:
        d = Derivative(asset_id=asset_id, kind=DerivativeKind.THUMBNAIL, format="jpeg", attempts=0, storage_key="k")
        s.add(d)
        s.commit()
        assert version(Session, asset_id) == 2
        d.status = DerivativeStatus.READY
        s.commit()
    assert version(Session, asset_id) == 3
    assert outbox(Session) == [asset_id] * 3


def test_asset_and_derivative_in_same_flush(Session):
    with Session() as s:
        asset = Asset(title="t", filename="f", mime_type="video/mp4", size_bytes=1, storage_key="a")
        s.add_all([asset, Derivative(asset=asset, kind=DerivativeKind.PROXY, format="mp4", storage_key="p")])
        s.commit()
        assert asset.version == 1
    assert outbox(Session) == [asset.id]  # une seule ligne par asset et par flush


def test_delete_writes_outbox(Session):
    asset_id = new_asset(Session)
    with Session() as s:
        s.delete(s.get(Asset, asset_id))
        s.commit()
    assert outbox(Session) == [asset_id, asset_id]


def test_rollback_writes_nothing(Session):
    with Session() as s:
        s.add(Asset(title="t", filename="f", mime_type="video/mp4", size_bytes=1, storage_key="a"))
        s.flush()
        s.rollback()
    assert outbox(Session) == []


def test_no_change_no_outbox(Session):
    asset_id = new_asset(Session)
    with Session() as s:
        asset = s.get(Asset, asset_id)
        asset.title = asset.title  # aucune modification réelle
        s.commit()
    assert outbox(Session) == [asset_id]
    assert version(Session, asset_id) == 1
