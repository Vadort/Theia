"""python /bench/rights_cost.py : coût des droits pour l'opérateur : calcul direct, lecture du cache dans Valkey, copie en mémoire (médianes, 50 appels)."""
import statistics, time
from sqlalchemy import select
from mam import rights_cache
from mam.auth import Principal
from mam.db import get_session
from mam.models import User
from mam.permissions import _compute_folder_rights_map, folder_rights_map
def med(f, prep=lambda: None):
    ts = []
    for _ in range(50):
        prep(); t = time.perf_counter(); r = f(); ts.append(time.perf_counter() - t)
    return statistics.median(ts) * 1000, r
with get_session() as db:
    op = Principal(db.scalar(select(User).where(User.email == "bench-operateur@example.invalid")))
    d, m = med(lambda: _compute_folder_rights_map(db, op))
    folder_rights_map(db, op)
    v, _ = med(lambda: folder_rights_map(db, op), prep=rights_cache._memo.clear)
    mem, m2 = med(lambda: folder_rights_map(db, op))
    assert m == m2
    print(f"droits ({len(m)} dossiers lisibles) : calcul direct {d:.2f} ms ; cache Valkey {v:.2f} ms ; copie en mémoire {mem:.2f} ms")
