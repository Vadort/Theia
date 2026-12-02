"""Convertit la sortie de `docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.NetIO}},{{.BlockIO}}'`
en lignes CSV numériques (octets) : t,name,cpu_pct,mem_bytes,mem_limit,net_rx,net_tx,blk_read,blk_write."""
import re
import sys

UNITS = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}


def size(text: str) -> int:
    m = re.match(r"\s*([\d.]+)\s*([a-zA-Z]*)", text)
    if not m:
        return 0
    return int(float(m.group(1)) * UNITS.get(m.group(2).lower() or "b", 1))


t = sys.argv[1]
for line in sys.stdin:
    try:
        name, cpu, mem, net, blk = line.strip().split(",")
        used, limit = mem.split("/")
        rx, tx = net.split("/")
        rd, wr = blk.split("/")
        print(f"{t},{name},{float(cpu.rstrip('%') or 0):.2f},{size(used)},{size(limit)},{size(rx)},{size(tx)},{size(rd)},{size(wr)}")
    except ValueError:
        continue
