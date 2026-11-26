"""Mesure de l'indexation d'un gros fichier (base jetable) : python /bench/index_bench.py [taille_Mo] [répétitions]

Produit une vidéo réelle de 10 s (FFmpeg) complétée jusqu'à la taille voulue, la dépose dans le stockage
objet, puis chronomètre Indexer.index() (lecture du fichier + ffprobe + enregistrement). Supprime l'objet
et les assets créés à la fin."""
import os
import subprocess
import sys
import tempfile
import time
import uuid

if os.environ.get("MAM_BENCH") != "1":
    sys.exit("refus : MAM_BENCH=1 requis")

from mam.db import get_session
from mam.indexer.worker import Indexer
from mam.models import Asset
from mam.queue import get_queue
from mam.storage import get_storage

size_mb = int(sys.argv[1]) if len(sys.argv) > 1 else 1024
reps = int(sys.argv[2]) if len(sys.argv) > 2 else 3
storage = get_storage()
storage.ensure_bucket()
with tempfile.TemporaryDirectory() as tmp:
    src = os.path.join(tmp, "src.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=10:size=1280x720:rate=25", "-c:v", "libx264",
                    "-preset", "ultrafast", "-movflags", "+faststart", src], check=True)
    with open(src, "ab") as f:                       # remplissage (données ignorées par ffprobe après l'index MP4)
        f.truncate(size_mb * 1024 * 1024)
    key = f"originals/bench-{uuid.uuid4()}"
    with open(src, "rb") as f:
        storage.put(key, f, "video/mp4")
durations = []
for _ in range(reps):
    aid = uuid.uuid4()
    with get_session() as db:
        db.add(Asset(id=aid, title="bench index", filename="bench.mp4", mime_type="video/mp4", size_bytes=size_mb * 1024 * 1024, storage_key=key))
        db.commit()
    t = time.perf_counter()
    kind = Indexer(get_session, storage, get_queue()).index(str(aid))
    durations.append(time.perf_counter() - t)
    with get_session() as db:
        a = db.get(Asset, aid)
        assert kind == "video" and a.duration_seconds and abs(a.duration_seconds - 10) < 0.5, (kind, a.status, a.error)
        db.delete(a)
        db.commit()
storage.delete(key)
print(f"indexation d'un fichier de {size_mb} Mo : " + ", ".join(f"{d:.2f} s" for d in durations)
      + f" (médiane {sorted(durations)[len(durations) // 2]:.2f} s)")
