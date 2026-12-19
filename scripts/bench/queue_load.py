"""python /bench/queue_load.py SECONDES N : charge de la file de tâches : N producteurs + N consommateurs (enqueue / reserve / touch / ack) pendant D s."""
import os, statistics, sys, threading, time, uuid, redis
if os.environ.get("MAM_BENCH") != "1":
    sys.exit("refus : MAM_BENCH=1 requis (vide Valkey : pile de mesure jetable uniquement)")
from mam.queue import TaskQueue
D, N = float(sys.argv[1]), int(sys.argv[2])
def client(): return redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True, socket_timeout=30)
client().flushall()
stop = time.monotonic() + D
lat = {"enqueue": [], "reserve+ack": []}; done = [0]; lock = threading.Lock()
def producer():
    q = TaskQueue(client(), 3, 60, 3600); l = []
    while time.monotonic() < stop:
        t = time.perf_counter(); q.enqueue("bench", "proxy", str(uuid.uuid4())); l.append(time.perf_counter() - t)
    with lock: lat["enqueue"] += l
def consumer():
    q = TaskQueue(client(), 3, 60, 3600); l = []; n = 0
    while time.monotonic() < stop:
        t = time.perf_counter(); task = q.reserve("bench", timeout=1)
        if task: q.touch(task); q.ack(task); l.append(time.perf_counter() - t); n += 1
    with lock: lat["reserve+ack"] += l; done[0] += n
th = [threading.Thread(target=f) for f in [producer] * N + [consumer] * N]
[t.start() for t in th]; [t.join() for t in th]
srv = client().info("server"); print("serveur", srv.get("valkey_version") and "valkey " + srv["valkey_version"] or "redis " + srv["redis_version"])
for k, v in lat.items():
    v.sort(); p = lambda x: v[int(len(v) * x)] * 1000
    print(f"{k:12} {len(v) / D:8.0f} op/s  p50 {p(.5):6.2f} ms  p99 {p(.99):6.2f} ms")
print(f"tâches traitées de bout en bout : {done[0] / D:.0f}/s")
