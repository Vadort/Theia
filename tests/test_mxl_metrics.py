"""Indicateurs MXL exposés à Prometheus (mam.mxl_metrics) : flux par état, séries par flux avec écrivain seulement,
débit, cadence, latence, âge de la dernière écriture, mesures du service d'ingest et lectures en direct."""
import fcntl
import json
import os
from datetime import datetime, timedelta, timezone

import fakeredis
import pytest
from prometheus_client import CollectorRegistry, generate_latest

from mam import mxl_metrics
from mam.ingest import mxl
from tests.test_mxl_domains import make_flow


def samples(fams) -> dict:
    return {(f.name, tuple(sorted(s.labels.items()))): s.value for f in fams for s in f.samples}


def writer(domain, label, kind="video"):
    fid = make_flow(str(domain), label, kind=kind)
    f = open(os.path.join(domain, f"{fid}.mxl-flow", "data"), "rb")
    fcntl.flock(f, fcntl.LOCK_SH)                      # écrivain présent (comme le SDK)
    return fid, f


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "mxl"
    (r / "regie").mkdir(parents=True)
    monkeypatch.setenv("MXL_DOMAINS", str(r))
    return r


def test_not_configured_exposes_empty_families(monkeypatch):
    monkeypatch.delenv("MXL_DOMAINS", raising=False)
    fams = mxl_metrics.collect(fakeredis.FakeRedis(decode_responses=True), 0)
    assert samples(fams) == {("mam_mxl_configured", ()): 0}
    assert {f.name for f in fams} >= {"mam_mxl_flows", "mam_mxl_flow_bytes_per_second", "mam_mxl_live_previews"}


def test_flows_measures_and_previews(root):
    r = fakeredis.FakeRedis(decode_responses=True)
    dom = root / "regie"
    cam, k1 = writer(dom, "Cam 1")
    son, k2 = writer(dom, "Son", kind="audio")
    stuck, k3 = writer(dom, "Cam 2")
    make_flow(str(dom), "Réserve")                     # sans écrivain : compté, aucune série par flux
    at = datetime(2026, 12, 3, 10, 0, 5, tzinfo=timezone.utc)
    r.set(mxl.FLOWINFO_KEY, json.dumps({"at": at.isoformat(), "domains": {str(dom): {"at": at.isoformat(), "flows": {
        cam: {"Latency (grains, ms)": "2, [55.53 .. 95.53]", "measured": {"grain_rate": 25.0, "bytes_per_second": 1000,
              "last_write": (at - timedelta(milliseconds=40)).isoformat(), "stale": False}},
        son: {"measured": {"grain_rate": 48000.0, "bytes_per_second": 384000, "last_write": None, "stale": False}},
        stuck: {"measured": {"grain_rate": 0.0, "bytes_per_second": 0, "last_write": (at - timedelta(seconds=40)).isoformat(), "stale": True}},
    }}}}))
    r.set(mxl.LIVE_WANT + cam, json.dumps({"session": "x"}))
    try:
        s = samples(mxl_metrics.collect(r, at.timestamp() + 2))
    finally:
        for k in (k1, k2, k3):
            k.close()
    lab = lambda fid, name, kind="video": (("domain", "regie"), ("flow", fid), ("kind", kind), ("name", name))
    assert s[("mam_mxl_configured", ())] == 1 and s[("mam_mxl_live_previews", ())] == 1
    assert s[("mam_mxl_measurements_age_seconds", ())] == 2
    assert s[("mam_mxl_flows", (("domain", "regie"), ("kind", "video"), ("state", "active")))] == 1
    assert s[("mam_mxl_flows", (("domain", "regie"), ("kind", "video"), ("state", "interrupted")))] == 1
    assert s[("mam_mxl_flows", (("domain", "regie"), ("kind", "video"), ("state", "stopped")))] == 1
    assert s[("mam_mxl_flow_bytes_per_second", lab(cam, "Cam 1"))] == 1000
    assert s[("mam_mxl_flow_nominal_rate", lab(cam, "Cam 1"))] == 25 and s[("mam_mxl_flow_grain_rate", lab(cam, "Cam 1"))] == 25
    assert s[("mam_mxl_flow_latency_milliseconds", lab(cam, "Cam 1"))] == 95.53
    assert abs(s[("mam_mxl_flow_write_age_seconds", lab(cam, "Cam 1"))] - 0.04) < 1e-6      # au relevé, pas à la collecte
    assert s[("mam_mxl_flow_interrupted", lab(stuck, "Cam 2"))] == 1 and s[("mam_mxl_flow_interrupted", lab(cam, "Cam 1"))] == 0
    assert s[("mam_mxl_flow_nominal_rate", lab(son, "Son", "audio"))] == 48000
    assert ("mam_mxl_flow_write_age_seconds", lab(son, "Son", "audio")) not in s          # non fournie pour l'audio
    assert not [k for k in s if ("name", "Réserve") in k[1]]                               # flux arrêté : compté seulement


def test_cardinality_bounded_and_no_measures(root, monkeypatch):
    monkeypatch.setattr(mxl_metrics, "MAX_FLOWS", 2)
    keep = [writer(root / "regie", f"Cam {i}") for i in range(4)]
    try:
        s = samples(mxl_metrics.collect(fakeredis.FakeRedis(decode_responses=True), 0))
    finally:
        for _, k in keep:
            k.close()
    assert len([k for k in s if k[0] == "mam_mxl_flow_interrupted"]) == 2
    assert s[("mam_mxl_flows", (("domain", "regie"), ("kind", "video"), ("state", "active")))] == 4      # tous comptés
    assert ("mam_mxl_measurements_age_seconds", ()) not in s                                         # rien de publié


def test_served_by_state_collector_and_failure_isolated(root, monkeypatch):
    """Exposé par le collecteur d'état de l'API ; une erreur MXL n'empêche pas les autres mesures."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from mam import metrics
    from mam.db import Base
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    reg = CollectorRegistry()
    reg.register(metrics.StateCollector(sessionmaker(bind=engine), fakeredis.FakeRedis(decode_responses=True), ttl=0))
    assert b"mam_mxl_configured 1.0" in generate_latest(reg)
    monkeypatch.setattr(mxl_metrics, "collect", lambda *a: 1 / 0)
    text = generate_latest(reg)
    assert b"mam_mxl_configured" not in text and b'mam_state_source_up{source="redis"} 1.0' in text
