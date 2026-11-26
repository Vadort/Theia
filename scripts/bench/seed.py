"""Données de mesure (FICTIVES, base jetable uniquement) : python /bench/seed.py [nb_médias]

Crée 2 comptes (admin, opérateur avec droits sur une partie des dossiers), 6 racines × 6 sous-dossiers,
N médias (défaut 10 000) répartis dans les dossiers avec statuts, dérivés (vignette, proxy, quelques
échecs), métadonnées personnalisées et enregistrements d'ingest, puis reconstruit l'index Elasticsearch.
Refuse de tourner si MAM_BENCH n'est pas défini (garde-fou contre une base réelle)."""
import os
import random
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

if os.environ.get("MAM_BENCH") != "1":
    sys.exit("refus : MAM_BENCH=1 requis (base jetable de mesure uniquement)")

from mam.auth import hash_password
from mam.db import get_session
from mam.models import (Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole,
                        IngestRecording, User)
from mam.permissions import create_folder

N = int(sys.argv[1]) if len(sys.argv) > 1 else 10_000
PASSWORD = os.environ["BENCH_PASSWORD"]
rng = random.Random(42)
WORDS = ("journal", "reportage", "interview", "plateau", "météo", "sport", "débat", "magazine", "documentaire", "flash",
         "réunion", "équipe", "élections", "concert", "festival", "rushes", "montage", "archives", "conférence", "direct")
started = time.monotonic()
now = datetime.now(timezone.utc)
with get_session() as db:
    admin = User(email="bench-admin@example.invalid", password_hash=hash_password(PASSWORD), is_admin=True)
    op = User(email="bench-operateur@example.invalid", password_hash=hash_password(PASSWORD))
    db.add_all([admin, op])
    db.flush()
    folders = []
    for r in range(6):
        root = create_folder(db, f"Racine {r}", None)
        db.flush()
        folders.append(root)
        for c in range(6):
            folders.append(create_folder(db, f"Sous-dossier {r}.{c}", root))
        if r < 4:                                 # opérateur : 4 racines sur 6 (héritage), une exception
            db.add(FolderGrant(folder_id=root.id, user_id=op.id, role=FolderRole.EDITOR if r % 2 else FolderRole.READER))
    db.flush()
    db.add(FolderGrant(folder_id=folders[1].id, user_id=op.id, role=FolderRole.NONE))
    statuses = [AssetStatus.INDEXED] * 17 + [AssetStatus.FAILED, AssetStatus.PENDING, AssetStatus.PROCESSING]
    for i in range(N):
        aid = uuid.uuid4()
        title = " ".join(rng.sample(WORDS, 3)).capitalize() + f" {i}"
        st = rng.choice(statuses)
        db.add(Asset(id=aid, title=title, filename=title.lower().replace(" ", "_") + ".mp4", mime_type="video/mp4",
                     size_bytes=rng.randint(10**6, 4 * 10**9), storage_key=f"originals/{aid}", folder_id=rng.choice(folders).id,
                     status=st, duration_seconds=rng.uniform(5, 3600) if st is AssetStatus.INDEXED else None,
                     media_metadata={"detected_kind": "video", "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920,
                                                                            "height": 1080, "r_frame_rate": "25/1"}]},
                     custom_metadata=[{"key": "Émission", "value": rng.choice(WORDS)}] if i % 3 == 0 else None,
                     created_at=now - timedelta(minutes=i)))
        if st is AssetStatus.INDEXED:
            for kind in (DerivativeKind.THUMBNAIL, DerivativeKind.PROXY):
                ok = rng.random() > 0.03
                db.add(Derivative(asset_id=aid, kind=kind, format="jpeg" if kind is DerivativeKind.THUMBNAIL else "mp4",
                                  status=DerivativeStatus.READY if ok else DerivativeStatus.FAILED, attempts=1 if ok else 3,
                                  storage_key=f"derivatives/{aid}/{kind.value}", error=None if ok else "échec simulé (mesure)",
                                  width=1280, height=720, size_bytes=rng.randint(10**4, 10**8)))
        if i % 1000 == 999:
            db.flush()
    for i in range(200):
        db.add(IngestRecording(source_name=f"Source {i % 4}", protocol="srt", status="completed", folder_id=rng.choice(folders).id,
                               bytes_received=rng.randint(10**6, 10**9), duration_seconds=rng.uniform(10, 600)))
    db.commit()
print(f"données créées : {N} médias, {len(folders)} dossiers en {time.monotonic() - started:.1f} s")
