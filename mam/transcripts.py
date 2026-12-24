"""Transcription minutée d'un média : écrite par la brique « Transcription », lue sur sa fiche (clic : aller à la phrase) et
par la recherche. Un subclip sans transcription propre montre la partie correspondante de celle de son média d'origine."""
from __future__ import annotations

from sqlalchemy.orm import Session

from mam.models import Asset, AssetTranscript


def save(db: Session, asset: Asset, rows: list, language: str | None) -> None:
    """Remplace la transcription du média (transaction de l'appelant)."""
    segments = [[float(a), float(b), str(t)] for a, b, t in rows if str(t).strip()]
    values = {"language": (language or "")[:16] or None, "segments": segments, "text": " ".join(s[2] for s in segments),
              "file_version": asset.file_version or 1}
    row = db.get(AssetTranscript, asset.id)
    if row is None:
        db.add(AssetTranscript(asset_id=asset.id, **values))
    else:
        for k, v in values.items():
            setattr(row, k, v)
    db.flush()


def cut(segments: list, tc_in: float, tc_out: float) -> list:
    """Phrases qui touchent [tc_in, tc_out[, instants comptés depuis tc_in."""
    return [[round(max(0.0, a - tc_in), 2), round(min(b, tc_out) - tc_in, 2), t] for a, b, t in segments if b > tc_in and a < tc_out]


def read(db: Session, asset: Asset) -> dict | None:
    """{language, segments, outdated, from_parent, created_at}, ou None sans transcription."""
    row, source, segments = db.get(AssetTranscript, asset.id), asset, None
    if row is not None:
        segments = row.segments
    elif asset.subclip is not None:
        source = asset.subclip.parent
        row = db.get(AssetTranscript, source.id)
        segments = cut(row.segments, asset.subclip.tc_in, asset.subclip.tc_out) if row is not None else None
    if not segments:
        return None
    return {"language": row.language, "segments": segments, "outdated": row.file_version != (source.file_version or 1),
            "from_parent": source is not asset, "created_at": row.created_at}
