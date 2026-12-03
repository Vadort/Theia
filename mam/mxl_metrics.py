"""Indicateurs MXL (tableau de bord Grafana « Theia — Ingest », section MXL ; alertes du groupe mam-mxl).

Calculés par l'API à la collecte (collecteur d'état, mam.metrics), sans mesure supplémentaire : définitions des flux
lues dans les domaines (comme la page MXL) et mesures que le service d'ingest publie déjà dans Redis toutes les 5 s
(mxl-info du SDK : débit, cadence, latence, dernière écriture), plus les lectures en direct demandées.

Familles toujours présentes (vides si MXL n'est pas activé) : `mam_mxl_configured` vaut 0 dans ce cas.
Cardinalité bornée : séries par flux seulement pour les flux qui ont un écrivain (actifs ou interrompus),
MAX_FLOWS au plus ; les flux arrêtés ne sont que comptés (mam_mxl_flows).
"""
import json
import re
from datetime import datetime

from prometheus_client.core import GaugeMetricFamily

MAX_FLOWS = 64
FLOW_LABELS = ["domain", "flow", "name", "kind"]


def _rate(text: str | None) -> float | None:
    """« 25 », « 30000/1001 », « 48000 Hz » → cadence nominale."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(?:/\s*(\d+))?", str(text or ""))
    if not m:
        return None
    den = float(m.group(2) or 1)
    return float(m.group(1)) / den if den else None


def _latency_ms(text: str | None) -> float | None:
    """Latence de mxl-info « 2, [55.53 .. 95.53] » → borne haute en ms (95.53) ; None si illisible."""
    m = re.match(r"\s*\d+\s*,\s*\[\s*([\d.]+)\s*\.\.\s*([\d.]+)\s*\]", str(text or ""))
    return float(m.group(2)) if m else None


def _ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def collect(redis_client, now: float) -> list:
    from mam.ingest import mxl

    configured = GaugeMetricFamily("mam_mxl_configured", "MXL activé sur ce serveur (racine des domaines configurée)")
    flows = GaugeMetricFamily("mam_mxl_flows", "Flux MXL par domaine, type et état (active, interrupted, stopped)",
                              labels=["domain", "kind", "state"])
    interrupted = GaugeMetricFamily("mam_mxl_flow_interrupted", "Flux avec écrivain mais sans écriture depuis 3 s (1), "
                                    "ou écrit normalement (0)", labels=FLOW_LABELS)
    bitrate = GaugeMetricFamily("mam_mxl_flow_bytes_per_second", "Débit mesuré d'un flux MXL non compressé (octets/s ; "
                                "absent si le format est inconnu)", labels=FLOW_LABELS)
    grain = GaugeMetricFamily("mam_mxl_flow_grain_rate", "Cadence mesurée (images ou échantillons par seconde)", labels=FLOW_LABELS)
    nominal = GaugeMetricFamily("mam_mxl_flow_nominal_rate", "Cadence nominale déclarée par le flux (flow_def.json)", labels=FLOW_LABELS)
    latency = GaugeMetricFamily("mam_mxl_flow_latency_milliseconds", "Latence écriture → lecture possible (borne haute, mxl-info)",
                                labels=FLOW_LABELS)
    write_age = GaugeMetricFamily("mam_mxl_flow_write_age_seconds", "Âge de la dernière écriture au moment du relevé "
                                  "(vidéo ; le SDK ne la fournit pas pour l'audio)", labels=FLOW_LABELS)
    measured_age = GaugeMetricFamily("mam_mxl_measurements_age_seconds", "Âge des dernières mesures publiées par le service "
                                     "d'ingest (absent : aucune mesure publiée)")
    previews = GaugeMetricFamily("mam_mxl_live_previews", "Lectures en direct MXL ouvertes (« Regarder en direct »)")
    out = [configured, flows, interrupted, bitrate, grain, nominal, latency, write_age, measured_age, previews]

    base = mxl.root()
    configured.add_metric([], 1 if base else 0)
    if not base:
        return out
    try:
        raw = redis_client.get(mxl.FLOWINFO_KEY)
        info = json.loads(raw) if raw else None
    except ValueError:
        info = None
    if info and _ts(info.get("at")) is not None:
        measured_age.add_metric([], max(0.0, now - _ts(info["at"])))
    previews.add_metric([], sum(1 for _ in redis_client.scan_iter(f"{mxl.LIVE_WANT}*", count=100)))
    published = (info or {}).get("domains") or {}
    series = 0
    for d in mxl.list_domains():
        rel, path = d["domain"] or "racine", d["path"]
        found = mxl.discover(path)
        dom = published.get(path) or {}
        live, at = dom.get("flows") or {}, _ts(dom.get("at"))
        counts: dict[tuple[str, str], int] = {}
        for f in found["flows"]:
            m = (live.get(f["id"]) or {}).get("measured") or {}
            state = "stopped" if not f["active"] else ("interrupted" if m.get("stale") else "active")
            counts[(f["kind"], state)] = counts.get((f["kind"], state), 0) + 1
            if state == "stopped" or series >= MAX_FLOWS:
                continue
            series += 1
            labels = [rel, f["id"], f["label"][:80], f["kind"]]
            interrupted.add_metric(labels, 1 if state == "interrupted" else 0)
            if m.get("bytes_per_second") is not None:
                bitrate.add_metric(labels, m["bytes_per_second"])
            if m.get("grain_rate") is not None:
                grain.add_metric(labels, m["grain_rate"])
            if _rate(f.get("rate")):
                nominal.add_metric(labels, _rate(f["rate"]))
            lat = _latency_ms((live.get(f["id"]) or {}).get("Latency (grains, ms)"))
            if lat is not None:
                latency.add_metric(labels, lat)
            written = _ts(m.get("last_write"))
            if written is not None and at is not None:
                write_age.add_metric(labels, max(0.0, at - written))
        for (kind, state), n in sorted(counts.items()):
            flows.add_metric([rel, kind, state], n)
    return out
