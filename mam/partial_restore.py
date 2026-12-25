"""Restauration partielle : ne lire dans une archive que les octets d'un extrait.

L'index du fichier (MOV/MP4 : atome « moov » ; MXF : tables d'index) donne la place exacte de chaque image et de chaque bloc de son.
Theia crée un fichier creux de la taille de l'original, y écrit l'index et les seuls octets utiles, puis FFmpeg en recopie l'extrait
sans réencodage. MPEG-TS / PS, sans index : morceau estimé d'après le débit, puis vérifié et corrigé d'après ses horodatages.
Autre format, index absent ou incompréhensible : `Whole` est levée, et le fichier entier est lu."""
from __future__ import annotations

import struct
from bisect import bisect_right
from collections.abc import Callable

HEAD = 256 * 1024
AROUND = 512 * 1024                # marge autour des octets utiles
START = 4 * 1024 * 1024          # début du son et de l'image, lu dans tous les cas
MERGE = 1024 * 1024                # deux morceaux plus proches que cela sont lus d'un seul tenant
MAX_INDEX = 512 * 1024 * 1024
WORTH = 0.8                        # au-delà de cette part du fichier, autant le lire en entier


class Whole(Exception):
    """Lecture partielle impossible (raison) : lire le fichier entier."""


class Sparse:
    """Fichier local creux, rempli à la demande : `fetch(début, longueur, fichier)` lit dans l'archive."""

    def __init__(self, path: str, size: int, fetch: Callable):
        self.size, self._fetch, self.done, self.read = size, fetch, [], 0
        self.file = open(path, "w+b")
        self.file.truncate(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()

    def need(self, spans: list[tuple[int, int]]) -> None:
        for a, b in missing(spans, self.done, self.size):
            self.file.seek(a)
            self._fetch(a, b - a, self.file)
            if self.file.tell() != b:
                raise ConnectionError("lecture de l'archive interrompue")
            self.read += b - a
            self.done = merge([*self.done, (a, b)], 0)
        self.file.flush()

    def bytes(self, start: int, length: int) -> bytes:
        length = min(length, self.size - start)
        if start < 0 or length <= 0:
            return b""
        self.need([(start, start + length)])
        self.file.seek(start)
        return self.file.read(length)


def merge(spans, gap: int = MERGE) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(s for s in spans if s[1] > s[0]):
        if out and a <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def missing(spans, done, size: int) -> list[tuple[int, int]]:
    """Morceaux de `spans` pas encore lus (`done` : trié, disjoint)."""
    out = []
    for a, b in merge([(max(0, a), min(size, b)) for a, b in spans]):
        for x, y in done:
            if y <= a or x >= b:
                continue
            if x > a:
                out.append((a, x))
            a = max(a, y)
        if a < b:
            out.append((a, b))
    return out


# --- MOV / MP4 ------------------------------------------------------------------------------------------------------

def _boxes(data: bytes, start: int = 0, end: int | None = None):
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        head = 8
        if size == 1:
            size, head = struct.unpack_from(">Q", data, start + 8)[0], 16
        elif size == 0:
            size = end - start
        if size < head or start + size > end:
            raise Whole("index MOV/MP4 abîmé")
        yield kind, start + head, start + size
        start += size


def _child(data: bytes, span: tuple[int, int], *path: bytes) -> tuple[int, int] | None:
    for name in path:
        span = next(((a, b) for k, a, b in _boxes(data, *span) if k == name), None)
        if span is None:
            return None
    return span


def _moov(src: Sparse) -> bytes:
    pos, found = 0, None
    for _ in range(10_000):
        if pos + 8 > src.size:
            break
        head = src.bytes(pos, 16)
        size, kind = struct.unpack_from(">I4s", head)
        if size == 1 and len(head) == 16:
            size = struct.unpack_from(">Q", head, 8)[0]
        elif size == 0:
            size = src.size - pos
        if size < 8:
            raise Whole("structure MOV/MP4 inconnue")
        if kind in (b"moof", b"mvex"):
            raise Whole("MP4 fragmenté")
        if kind == b"moov":
            if size > MAX_INDEX:
                raise Whole("index trop gros")
            found = src.bytes(pos, size)
        elif kind == b"ftyp":
            src.bytes(pos, size)
        pos += size
    if not found:
        raise Whole("pas d'index dans ce fichier")
    return found


def _table(data: bytes, span, fmt: str, count_at: int = 4) -> list[tuple]:
    n = struct.unpack_from(">I", data, span[0] + count_at)[0]
    size = struct.calcsize(fmt)
    start = span[0] + count_at + 4
    if start + n * size > span[1]:
        raise Whole("index MOV/MP4 abîmé")
    return list(struct.iter_unpack(fmt, data[start:start + n * size]))


def _track_span(data: bytes, trak, a: float, b: float) -> tuple[int, int, float] | None:
    """(premier octet, dernier octet, secondes de l'image clé de départ) d'une piste entre `a` et `b`."""
    mdhd = _child(data, trak, b"mdia", b"mdhd")
    stbl = _child(data, trak, b"mdia", b"minf", b"stbl")
    if mdhd is None or stbl is None:
        return None
    scale = struct.unpack_from(">I", data, mdhd[0] + (20 if data[mdhd[0]] == 1 else 12))[0] or 1
    box = {k: (x, y) for k, x, y in _boxes(data, *stbl)}
    if not {b"stts", b"stsc", b"stsz"} <= box.keys() or not {b"stco", b"co64"} & box.keys():
        raise Whole("index MOV/MP4 incomplet")
    fixed, total = struct.unpack_from(">II", data, box[b"stsz"][0] + 4)
    if not total:
        return None

    def sample_at(t: float) -> tuple[int, float]:
        clock, index = 0, 0
        for count, delta in stts:
            if delta and clock + count * delta > t * scale:
                k = max(0, int((t * scale - clock) // delta))
                return min(total - 1, index + k), (clock + k * delta) / scale
            clock, index = clock + count * delta, index + count
        return total - 1, clock / scale
    stts = _table(data, box[b"stts"], ">II")
    first, start = sample_at(max(0.0, a))
    last, _ = sample_at(max(0.0, b))
    if b"stss" in box:                                  # image clé précédente
        # « stps » : images clés de GOP ouverts (MPEG-2)
        keys = sorted({k for name in (b"stss", b"stps") if name in box for (k,) in _table(data, box[name], ">I")})
        i = bisect_right(keys, first + 1)
        first = (keys[i - 1] if i else 1) - 1
        clock = index = 0
        for count, delta in stts:
            if index + count > first:
                start = (clock + (first - index) * delta) / scale
                break
            clock, index = clock + count * delta, index + count
    chunks = [c for (c,) in (_table(data, box[b"co64"], ">Q") if b"co64" in box else _table(data, box[b"stco"], ">I"))]
    sizes_at = box[b"stsz"][0] + 12
    if not fixed and sizes_at + 4 * total > box[b"stsz"][1]:
        raise Whole("index MOV/MP4 abîmé")
    runs = _table(data, box[b"stsc"], ">III")
    lo, hi, sample = None, 0, 0
    for r, (chunk, per, _) in enumerate(runs):
        until = runs[r + 1][0] if r + 1 < len(runs) else len(chunks) + 1
        for c in range(chunk, until):
            if sample > last:
                break
            if sample + per > first and c <= len(chunks):
                end = min(sample + per, total)
                size = fixed * (end - sample) if fixed else sum(struct.unpack_from(f">{end - sample}I", data, sizes_at + 4 * sample))
                at = chunks[c - 1]
                lo, hi = at if lo is None else min(lo, at), max(hi, at + size)
            sample += per
    return None if lo is None else (lo, hi, start)


def _track_offset(data: bytes, trak, movie_scale: int) -> float:
    """Décalage d'une piste dans la liste de montage (elst) : secondes à ajouter au temps du fichier pour le temps de la piste."""
    elst, mdhd = _child(data, trak, b"edts", b"elst"), _child(data, trak, b"mdia", b"mdhd")
    if elst is None or mdhd is None:
        return 0.0
    v1 = data[elst[0]] == 1
    scale = struct.unpack_from(">I", data, mdhd[0] + (20 if data[mdhd[0]] == 1 else 12))[0] or 1
    shift = 0.0
    for duration, media, _ in _table(data, elst, ">QqI" if v1 else ">IiI"):
        if media >= 0:
            return shift + media / scale
        shift -= duration / movie_scale
    return shift


def mov_ranges(src: Sparse, a: float, b: float) -> float:
    """Lit l'index puis les octets de l'extrait ; renvoie l'instant de l'image clé de départ."""
    moov = _moov(src)
    root = _child(moov, (0, len(moov)), b"moov")
    if root is None or _child(moov, root, b"mvex"):
        raise Whole("MP4 fragmenté")
    mvhd = _child(moov, root, b"mvhd")
    scale = struct.unpack_from(">I", moov, mvhd[0] + (20 if moov[mvhd[0]] == 1 else 12))[0] or 1 if mvhd else 1
    spans, starts = [], []
    for kind, x, y in _boxes(moov, *root):
        if kind != b"trak":
            continue
        offset = _track_offset(moov, (x, y), scale)
        got = _track_span(moov, (x, y), a + offset - 1.0, b + offset + 1.0)
        exact = _track_span(moov, (x, y), a + offset, b + offset)
        if got:
            spans.append((got[0] - AROUND, got[1] + AROUND))
            begin = _track_span(moov, (x, y), 0.0, 0.2)
            spans.append((begin[0], min(begin[1], begin[0] + START)))      # premières images : FFmpeg y reconnaît les pistes
        hdlr = _child(moov, (x, y), b"mdia", b"hdlr")
        if exact and hdlr and moov[hdlr[0] + 8:hdlr[0] + 12] == b"vide":
            starts.append(exact[2] - offset)
    _get(src, spans)
    return max(0.0, min(starts)) if starts else a


def _get(src: Sparse, spans) -> None:
    if not spans:
        raise Whole("extrait introuvable dans l'index")
    if sum(y - x for x, y in missing(spans, src.done, src.size)) > WORTH * src.size:
        raise Whole("l'extrait occupe presque tout le fichier")
    src.need(spans)


# --- MXF --------------------------------------------------------------------------------------------------------------

KLV = b"\x06\x0e\x2b\x34"
PARTITION = b"\x06\x0e\x2b\x34\x02\x05\x01\x01\x0d\x01\x02\x01\x01"
RIP = PARTITION + b"\x11\x01\x00"
INDEX = b"\x06\x0e\x2b\x34\x02\x53\x01\x01\x0d\x01\x02\x01\x01\x10\x01\x00"


def _ber(data: bytes, at: int) -> tuple[int, int]:
    """(longueur, position de la valeur)."""
    n = data[at]
    if n < 0x80:
        return n, at + 1
    k = n & 0x7F
    return int.from_bytes(data[at + 1:at + 1 + k], "big"), at + 1 + k


def _partition(src: Sparse, at: int) -> dict:
    data = src.bytes(at, 64 * 1024)
    if data[:13] != PARTITION or data[13] not in (2, 3, 4):
        raise Whole("partition MXF illisible")
    _, v = _ber(data, 16)
    length = _ber(data, 16)[0]
    head, index = struct.unpack_from(">QQ", data, v + 32)
    index_sid, body_offset, body_sid = struct.unpack_from(">IQI", data, v + 48)
    after = at + v + length
    if data[v + length:v + length + 4] == KLV and data[v + length + 4] == 1 and data[v + length + 5] == 1 and data[v + length + 8] == 3:
        size, w = _ber(data, v + length + 16)            # remplissage (KLV « fill ») après l'en-tête de partition
        after = at + w + size
    if head > MAX_INDEX or index > MAX_INDEX:
        raise Whole("index trop gros")
    return {"at": at, "meta": (after, after + head), "index": (after + head, after + head + index), "essence": after + head + index,
            "body_offset": body_offset, "body_sid": body_sid, "index_sid": index_sid}


def _segments(data: bytes) -> list[dict]:
    out, at = [], 0
    while at + 17 < len(data) and data[at:at + 4] == KLV:
        size, v = _ber(data, at + 16)
        if data[at:at + 13] == INDEX[:13] and data[at + 13] == 0x10:
            seg, p, end = {"entries": []}, v, min(v + size, len(data))
            while p + 4 <= end:
                tag, n = struct.unpack_from(">HH", data, p)
                val = data[p + 4:p + 4 + n]
                if tag == 0x3F0B:
                    num, den = struct.unpack(">II", val)
                    seg["rate"] = num / (den or 1)
                elif tag == 0x3F0C:
                    seg["start"] = struct.unpack(">Q", val)[0]
                elif tag == 0x3F0D:
                    seg["duration"] = struct.unpack(">Q", val)[0]
                elif tag == 0x3F05:
                    seg["unit"] = struct.unpack(">I", val)[0]
                elif tag == 0x3F07:
                    seg["body_sid"] = struct.unpack(">I", val)[0]
                elif tag == 0x3F0A:
                    count, each = struct.unpack_from(">II", val)
                    # Longueur sur 2 octets : dépassée par une longue table, la valeur va alors jusqu'à la fin du segment.
                    room = min(count, (end - p - 12) // each) if each >= 11 else 0
                    seg["entries"] = [struct.unpack_from(">bbBQ", data, p + 12 + i * each) for i in range(room)]
                    if 8 + count * each > n:
                        p = end
                        continue
                p += 4 + n
            if seg.get("rate"):
                out.append(seg)
        at = v + size
    return out


def _key(table: list[tuple], at: int) -> int:
    """Image clé dont dépend l'image `at` (index MXF)."""
    at = max(0, at)
    if table[at][1] < 0:
        return max(0, at + table[at][1])
    if not table[at][2] & 0x33:                          # images toutes indépendantes
        return at
    for k in range(at, max(-1, at - 600), -1):
        if table[k][2] & 0x80:
            return k
    raise Whole("index MXF sans image clé")


def mxf_ranges(src: Sparse, a: float, b: float) -> float:
    head = src.bytes(0, HEAD)
    if head[:13] != PARTITION:
        raise Whole("en-tête MXF inconnu")
    tail = src.bytes(max(0, src.size - 4), 4)
    length = struct.unpack(">I", tail)[0]
    rip = src.bytes(src.size - length, length) if 20 < length < 16 * 1024 * 1024 else b""
    if rip[:16] != RIP:
        raise Whole("MXF sans table des partitions")
    _, v = _ber(rip, 16)
    spots = [struct.unpack_from(">IQ", rip, v + 12 * i) for i in range((len(rip) - 4 - v) // 12)]
    parts = [_partition(src, at) for _, at in spots]
    segments: dict[tuple, dict] = {}
    for p in parts:
        src.need([p["meta"], p["index"]])
        x, y = p["index"]
        if y > x:
            for seg in _segments(src.bytes(x, y - x)):
                segments[seg.get("body_sid", 0), seg.get("start", 0)] = seg
    bodies = sorted({p["body_sid"] for p in parts if p["body_sid"]})
    spans, begin = [], a
    for sid in bodies:
        own = sorted((s for (body, _), s in segments.items() if body in (sid, 0)), key=lambda s: s.get("start", 0))
        if not own:
            raise Whole("MXF sans index")
        rate, table = own[0]["rate"], []
        first, last = int(max(0.0, a) * rate + 1e-6), int(b * rate) + 2
        if own[0].get("unit"):                          # débit constant : une taille par unité
            unit = own[0]["unit"]
            if len({s.get("unit") for s in own}) > 1:
                raise Whole("index MXF en plusieurs parties")
            lo, hi = first * unit, (last + 1) * unit
            key = first
        else:
            for s in own:
                if s.get("start", 0) != len(table):
                    raise Whole("index MXF incomplet")
                table += s["entries"]
            if first >= len(table):
                raise Whole("extrait au-delà de l'index MXF")
            key = _key(table, first)
            lo = table[_key(table, key - 1) if key and any(e[2] & 0x33 for e in table[max(0, key - 60):key + 60]) else key][3]
            hi = table[last + 1][3] if last + 1 < len(table) else None
        begin = min(begin, key / rate)
        body = sorted((p for p in parts if p["body_sid"] == sid), key=lambda p: p["body_offset"])
        ends = {p["at"]: q for p, q in zip(sorted(parts, key=lambda p: p["at"]), [*sorted(x["at"] for x in parts)[1:], src.size])}
        for i, p in enumerate(body):
            size = ends[p["at"]] - p["essence"]
            x, y = p["body_offset"], p["body_offset"] + size
            if (hi is not None and x >= hi) or y <= lo:
                continue
            at = p["essence"] - p["body_offset"]
            spans.append((max(p["essence"], at + lo - AROUND), min(ends[p["at"]], (at + hi if hi is not None else y) + AROUND)))
    first = min((p["essence"] for p in parts if p["body_sid"]), default=0)
    spans.append((first, first + START))                 # premières images : FFmpeg y reconnaît les pistes
    _get(src, spans)
    return begin


# --- MPEG-TS / PS -----------------------------------------------------------------------------------------------------

def stream_piece(size: int, duration: float, a: float, b: float, probe: Callable, before: float = 6.0) -> tuple[int, int]:
    """Octets d'un flux sans index contenant [a - before, b + 1]. `probe(début, fin)` renvoie le premier et le dernier instant (secondes
    depuis le début du flux) d'un morceau, ou None s'il est illisible."""
    if duration <= 0:
        raise Whole("durée inconnue")
    lo, hi = max(0.0, a - before), min(duration, b + 1.0)
    rate = size / duration
    x, y = int(max(0.0, lo - 4) * rate), int((hi + 4) * rate)
    for _ in range(6):
        x, y = max(0, x), min(size, y)
        if y - x > WORTH * size:
            break
        got = probe(x, y)
        if got is None:
            raise Whole("morceau illisible")
        early, late = got[0] - lo, hi - got[1]
        if (early <= 0 or x == 0) and (late <= 0 or y == size):
            return x, y
        if early > 0:
            x -= int((early + 3) * rate * 1.3)
        if late > 0:
            y += int((late + 3) * rate * 1.3)
    raise Whole("débit trop variable")


def kind_of(head: bytes) -> str | None:
    if head[:13] == PARTITION:
        return "mxf"
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
        return "mov"
    if len(head) > 376 and head[0] == head[188] == head[376] == 0x47:
        return "ts"
    if head[:4] == b"\x00\x00\x01\xba":
        return "ps"
    return None
