"""Sous-titres de diffusion que FFmpeg ne sait pas écrire : EBU-STL (EBU Tech 3264, avec Teletext niveau 1) et SCC
(Scenarist, CEA-608). L'échange avec FFmpeg se fait en SRT : EBU-STL → SRT en lecture, SRT → EBU-STL ou SCC en écriture
(FFmpeg lit déjà le SCC). Aucune dépendance ; temps en secondes depuis le début du programme."""
from __future__ import annotations

import re
import textwrap
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Cue:
    start: float
    end: float
    lines: list[str] = field(default_factory=list)


# --- SRT (échange avec FFmpeg) ------------------------------------------------------------------------------------------

_TIME = r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})"
_ARROW = re.compile(rf"^\s*{_TIME}\s*-->\s*{_TIME}")
_TAGS = re.compile(r"<[^>]{1,80}>|\{\\[^}]*\}")


def parse_srt(text: str) -> list[Cue]:
    cues: list[Cue] = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")):
        lines = block.split("\n")
        at = next((i for i, ln in enumerate(lines) if _ARROW.match(ln)), None)
        if at is None:
            continue
        g = _ARROW.match(lines[at]).groups()
        t = [int(g[i]) * 3600 + int(g[i + 1]) * 60 + int(g[i + 2]) + int(g[i + 3].ljust(3, "0")) / 1000 for i in (0, 4)]
        kept = [_TAGS.sub("", ln).replace("\\h", " ").strip() for ln in lines[at + 1:]]
        kept = [ln for ln in kept if ln]
        if kept and t[1] > t[0]:
            cues.append(Cue(t[0], t[1], kept))
    return sorted(cues, key=lambda c: (c.start, c.end))


def write_srt(cues: list[Cue]) -> str:
    def clock(t: float) -> str:
        ms = max(0, round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "\n".join(f"{i}\n{clock(c.start)} --> {clock(c.end)}\n" + "\n".join(c.lines) + "\n" for i, c in enumerate(cues, 1))


# --- Timecode du début ----------------------------------------------------------------------------------------------------

def parse_start(text: str) -> tuple[int, int, int, int]:
    """Timecode de la première image : « 10:00:00:00 » ; vide : 00:00:00:00."""
    text = (text or "").strip() or "00:00:00:00"
    m = re.fullmatch(r"(\d\d):(\d\d):(\d\d)[:;](\d\d)", text)
    v = tuple(int(x) for x in m.groups()) if m else None
    if v is None or v[0] > 23 or v[1] > 59 or v[2] > 59 or v[3] > 29:
        raise ValueError("timecode attendu : HH:MM:SS:II (ex. 10:00:00:00)")
    return v


def _frames(tc: tuple[int, int, int, int], fps: int) -> int:
    return (tc[0] * 3600 + tc[1] * 60 + tc[2]) * fps + min(tc[3], fps - 1)


def _tc(frames: int, fps: int) -> tuple[int, int, int, int]:
    s, f = divmod(max(0, frames), fps)
    return s // 3600 % 24, s // 60 % 60, s % 60, f


# --- EBU-STL ----------------------------------------------------------------------------------------------------------------

# ISO 6937 (table latine de l'EBU Tech 3264) : lettres accentuées = octet de l'accent puis lettre de base.
_ACCENTS = {"\u0300": 0xC1, "\u0301": 0xC2, "\u0302": 0xC3, "\u0303": 0xC4, "\u0304": 0xC5, "\u0306": 0xC6, "\u0307": 0xC7,
            "\u0308": 0xC8, "\u030a": 0xCA, "\u0327": 0xCB, "\u030b": 0xCD, "\u0328": 0xCE, "\u030c": 0xCF}
_SINGLE = {"¡": 0xA1, "¢": 0xA2, "£": 0xA3, "$": 0xA4, "¥": 0xA5, "§": 0xA7, "‘": 0xA9, "“": 0xAA, "«": 0xAB, "←": 0xAC,
           "↑": 0xAD, "→": 0xAE, "↓": 0xAF, "°": 0xB0, "±": 0xB1, "²": 0xB2, "³": 0xB3, "×": 0xB4, "µ": 0xB5, "¶": 0xB6,
           "·": 0xB7, "÷": 0xB8, "’": 0xB9, "”": 0xBA, "»": 0xBB, "¼": 0xBC, "½": 0xBD, "¾": 0xBE, "¿": 0xBF, "―": 0xD0,
           "¹": 0xD1, "®": 0xD2, "©": 0xD3, "™": 0xD4, "♪": 0xD5, "Æ": 0xE1, "Đ": 0xE2, "ª": 0xE3, "Ł": 0xE8, "Ø": 0xE9,
           "Œ": 0xEA, "º": 0xEB, "Þ": 0xEC, "æ": 0xF1, "đ": 0xF2, "ð": 0xF3, "ı": 0xF5, "ł": 0xF8, "ø": 0xF9, "œ": 0xFA,
           "ß": 0xFB, "þ": 0xFC}
_REPLACED = {"…": "...", "–": "-", "—": "-", "\u00a0": " ", "\u202f": " ", "\u2009": " ", "€": "EUR", "‹": "«", "›": "»",
             "„": "“", "\u2019": "’", "\u2011": "-", "\u00ad": ""}
_BY_BYTE = {v: k for k, v in _SINGLE.items()}
_BY_ACCENT = {v: k for k, v in _ACCENTS.items()}
STL_LANGUAGES = {"fra": "0F", "eng": "09", "deu": "08", "spa": "0A", "ita": "15", "nld": "1D", "por": "21"}
STL_DISPLAY = {"teletext": "Teletext niveau 1 (diffusion)", "open": "Sous-titrage libre (sans codes Teletext)"}
STL_COLUMNS = 37                 # 40 colonnes Teletext, moins la double hauteur et le fond (codes de début de ligne)


def _latin(text: str) -> bytes:
    out = bytearray()
    for ch in unicodedata.normalize("NFC", "".join(_REPLACED.get(c, c) for c in text)):
        if " " <= ch <= "~" and ch != "$":
            out.append(ord(ch))
        elif ch in _SINGLE:
            out.append(_SINGLE[ch])
        else:
            base = unicodedata.normalize("NFD", ch)
            if len(base) == 2 and base[0].isascii() and base[1] in _ACCENTS:
                out += bytes((_ACCENTS[base[1]], ord(base[0])))
            else:
                out.append(ord("?"))
    return bytes(out)


def unsupported(cues: list[Cue]) -> str | None:
    """Alphabet que ni l'EBU-STL latin ni le CEA-608 ne savent écrire (arabe, chinois, cyrillique…)."""
    letters = [c for cue in cues for ln in cue.lines for c in ln if c.isalpha()]
    foreign = [c for c in letters if ord(c) > 0x24F]
    return foreign[0] if letters and len(foreign) > len(letters) / 20 else None


def _wrap(lines: list[str], width: int, most: int) -> list[str]:
    """Lignes d'au plus `width` caractères. Rien n'est coupé : au-delà de `most` lignes, le texte est réparti au plus juste."""
    out = [part for ln in lines for part in (textwrap.wrap(ln, width) or [""])]
    if len(out) > most:
        out = textwrap.wrap(" ".join(lines), width)
    return out


def _split(cues: list[Cue], width: int, most: int) -> list[Cue]:
    """Réplique trop longue pour l'écran : plusieurs à la suite, sur la même durée (aucun mot perdu)."""
    out: list[Cue] = []
    for c in cues:
        lines = _wrap(c.lines, width, most)
        pages = [lines[i:i + most] for i in range(0, len(lines), most)] or [[]]
        step = (c.end - c.start) / len(pages)
        out += [Cue(c.start + i * step, c.start + (i + 1) * step, page) for i, page in enumerate(pages)]
    return out


def write_stl(cues: list[Cue], *, fps: int = 25, start: str = "", display: str = "teletext", language: str = "fra",
              title: str = "", now: datetime | None = None) -> bytes:
    """Fichier EBU-STL (STL25.01 ou STL30.01) : bloc GSI de 1024 octets, puis un bloc TTI de 128 octets ou plus par réplique."""
    if fps not in (25, 30):
        raise ValueError("EBU-STL : 25 ou 30 images par seconde")
    base, teletext = _frames(parse_start(start), fps), display == "teletext"
    rate = 30000 / 1001 if fps == 30 else 25
    cues = _split(cues, STL_COLUMNS, 3)
    blocks: list[bytes] = []
    for n, c in enumerate(cues):
        first, last = base + round(c.start * rate), base + round(c.end * rate)
        rows = [_latin(ln) for ln in c.lines]
        if teletext:                       # double hauteur, deux débuts et deux fins de cadre ; une ligne sur deux
            text = b"\x8a\x8a".join(b"\x0d\x0b\x0b" + r + b"\x0a\x0a" for r in rows)
        else:
            text = b"\x8a".join(rows)
        parts = [text[i:i + 112] for i in range(0, len(text), 112)] or [b""]
        vertical = max(1, 24 - 2 * len(rows)) if teletext else max(1, 23 - len(rows))
        for i, part in enumerate(parts):
            ebn = 0xFF if i == len(parts) - 1 else i
            blocks.append(bytes((0, n % 65536 & 0xFF, n % 65536 >> 8, ebn, 0, *_tc(first, fps), *_tc(max(last, first + 1), fps),
                                 vertical, 2, 0)) + part.ljust(112, b"\x8f"))
    day = (now or datetime.now(timezone.utc)).strftime("%y%m%d")
    first_cue = "%02d%02d%02d%02d" % (_tc(base + round(cues[0].start * rate), fps) if cues else (0, 0, 0, 0))

    def text_field(value: str, size: int) -> bytes:
        plain = "".join(c for c in unicodedata.normalize("NFD", value) if c.isascii() and c.isprintable())
        return plain.encode("ascii")[:size].ljust(size)
    gsi = b"".join((b"850", f"STL{fps}.01".encode(), b"1" if teletext else b"0", b"00", STL_LANGUAGES.get(language, "00").encode(),
                    text_field(title, 32), b" " * 160, b" " * 16, day.encode(), day.encode(), b"00",
                    b"%05d" % min(len(blocks), 99999), b"%05d" % min(len(cues), 99999), b"001", b"40", b"23", b"1",
                    ("%02d%02d%02d%02d" % _tc(base, fps)).encode(), first_cue.encode(), b"1", b"1", b"FRA" if language == "fra" else b"   "))
    return gsi.ljust(1024) + b"".join(blocks)


def parse_stl(raw: bytes, start: str = "") -> list[Cue]:
    """Répliques d'un fichier EBU-STL latin. `start` : timecode de la première image ; vide : début de programme inscrit
    dans le fichier (TCP), s'il précède bien la première réplique."""
    if len(raw) < 1024 + 128 or raw[3:6] != b"STL":
        raise ValueError("fichier EBU-STL illisible (en-tête absent)")
    fps = 30 if raw[6:8] == b"30" else 25
    if raw[12:14] not in (b"00", b"  "):
        raise ValueError("EBU-STL : seul l'alphabet latin est pris en charge")
    rate = 30000 / 1001 if fps == 30 else 25
    found: list[tuple[int, int, bytes]] = []
    pending: dict[tuple[int, int], bytes] = {}
    for at in range(1024, len(raw) - 127, 128):
        b = raw[at:at + 128]
        key = (b[0], b[1] | b[2] << 8)
        if b[3] == 0xFE or b[15]:                 # données de l'utilisateur, commentaire
            continue
        text = pending.pop(key, b"") + b[16:].rstrip(b"\x8f")
        if b[3] != 0xFF:
            pending[key] = text
            continue
        found.append((_frames(tuple(b[5:9]), fps), _frames(tuple(b[9:13]), fps), text))
    if (start or "").strip():
        base = _frames(parse_start(start), fps)
    else:
        try:
            tcp = raw[256:264].decode("ascii")
            base = _frames(tuple(int(tcp[i:i + 2]) for i in (0, 2, 4, 6)), fps)
        except ValueError:
            base = 0
    if found and base > min(f[0] for f in found):
        base = 0
    cues = []
    for first, last, text in found:
        lines, cur, i = [], [], 0
        while i < len(text):
            c = text[i]
            if c == 0x8A:
                lines.append("".join(cur))
                cur = []
            elif c in _BY_ACCENT and i + 1 < len(text):
                cur.append(unicodedata.normalize("NFC", chr(text[i + 1]) + _BY_ACCENT[c]))
                i += 1
            elif c in _BY_BYTE:
                cur.append(_BY_BYTE[c])
            elif 0x20 <= c <= 0x7E:
                cur.append(chr(c))
            elif c < 0x20:                        # couleur, cadre, double hauteur : une espace à l'écran
                cur.append(" ")
            i += 1
        lines.append("".join(cur))
        kept = [" ".join(ln.split()) for ln in lines]
        kept = [ln for ln in kept if ln]
        if kept and last > first:
            cues.append(Cue((first - base) / rate, (last - base) / rate, kept))
    return sorted(cues, key=lambda c: (c.start, c.end))


# --- SCC (CEA-608, canal CC1, mode « pop-on ») -----------------------------------------------------------------------------

_608_BASIC = {"á": 0x2A, "é": 0x5C, "í": 0x5E, "ó": 0x5F, "ú": 0x60, "ç": 0x7B, "÷": 0x7C, "Ñ": 0x7D, "ñ": 0x7E}
_608_SPECIAL = dict(zip("®°½¿™¢£♪à", range(0x30, 0x39))) | dict(zip("èâêîôû", range(0x3A, 0x40)))
_608_EXT = {c: (0x12, 0x20 + i) for i, c in enumerate("ÁÉÓÚÜü‘¡*'—©℠•“”ÀÂÇÈÊËëÎÏïÔÙùÛ«»")}
_608_EXT |= {c: (0x13, 0x20 + i) for i, c in enumerate("ÃãÍÌìÒòÕõ{}\\^_|~ÄäÖöß¥¤│ÅåØø┌┐└┘")}
_608_TEXT = {"…": "...", "–": "-", "’": "'", "œ": "oe", "Œ": "OE", "æ": "ae", "Æ": "AE", "€": "EUR", "\u00a0": " ", "\u202f": " ",
             "\u2009": " ", "‹": "«", "›": "»", "„": "“", "\u2011": "-", "\u00ad": "", "`": "'", "ÿ": "y", "Ÿ": "Y"}
# Code de position (PAC) de chaque ligne de l'écran, canal 1.
_608_ROWS = {12: (0x13, 0x40), 13: (0x13, 0x60), 14: (0x14, 0x40), 15: (0x14, 0x60)}
RCL, EOC, EDM, ENM = (0x14, 0x20), (0x14, 0x2F), (0x14, 0x2C), (0x14, 0x2E)
SCC_COLUMNS = 32


def _parity(b: int) -> int:
    return b if bin(b).count("1") % 2 else b | 0x80


def _608_line(text: str) -> list[tuple[int, int]]:
    """Paires d'octets d'une ligne. Lettre du jeu étendu : lettre de base d'abord, que les décodeurs complets effacent."""
    out: list[tuple[int, int]] = []
    half: list[int] = []

    def char(v: int) -> None:
        half.append(v)
        if len(half) == 2:
            out.append((half[0], half[1]))
            half.clear()

    def code(pair: tuple[int, int]) -> None:
        if half:
            char(0)
        out.extend((pair, pair) if pair[1] < 0x20 else (pair,))
    for ch in text:
        if ch in _608_BASIC:
            char(_608_BASIC[ch])
        elif ch in _608_SPECIAL:
            code((0x11, _608_SPECIAL[ch]))
        elif ch in _608_EXT:
            base = unicodedata.normalize("NFD", ch)[0]
            char(ord(base) if base.isascii() and base.isalnum() else ord({"«": '"', "»": '"', "“": '"', "”": '"', "‘": "'", "—": "-"}.get(ch, " ")))
            code(_608_EXT[ch])
        elif " " <= ch <= "~":
            char(ord(ch))
        else:
            base = unicodedata.normalize("NFD", ch)[0]
            char(ord(base) if " " <= base <= "~" else ord("?"))
    if half:
        char(0)
    return out


def _608_load(lines: list[str]) -> list[list[tuple[int, int]]]:
    """Réplique écrite hors écran : éléments insécables (codes de commande doublés)."""
    items = [[RCL, RCL], [ENM, ENM]]
    for row, text in zip(range(16 - len(lines), 16), lines):
        column = (SCC_COLUMNS - len(text)) // 2
        hi, lo = _608_ROWS[row]
        pac = (hi, lo | 0x10 | (column // 4) << 1)
        items.append([pac, pac])
        if column % 4:
            tab = (0x17, 0x20 + column % 4)
            items.append([tab, tab])
        items += [[p] for p in _608_line(text)]
    return items


def _drop_frame(frame: int) -> str:
    d, m = divmod(frame, 17982)
    frame += 18 * d + (2 * ((m - 2) // 1798) if m >= 2 else 0)
    return f"{frame // 108000 % 24:02d}:{frame // 1800 % 60:02d}:{frame // 30 % 60:02d};{frame % 30:02d}"


def _start_frames(start: str) -> int:
    """Images depuis minuit d'un timecode drop frame."""
    h, m, s, f = parse_start(start)
    minutes = h * 60 + m
    return (minutes * 60 + s) * 30 + f - 2 * (minutes - minutes // 10)


def write_scc(cues: list[Cue], *, start: str = "") -> str:
    """Fichier SCC (29,97 i/s, timecode drop frame). Chaque réplique est chargée avant son heure, puis affichée d'un coup."""
    base, rate = _start_frames(start), 30000 / 1001
    text = [Cue(c.start, c.end, ["".join(_608_TEXT.get(ch, ch) for ch in unicodedata.normalize("NFC", ln)) for ln in c.lines]) for c in cues]
    out: list[str] = ["Scenarist_SCC V1.0", ""]
    free = 0                                       # première image libre du flux (une paire d'octets par image)
    erase: int | None = None                       # image où effacer la réplique affichée

    def emit(at: int, pairs: list[tuple[int, int]]) -> None:
        out.append(_drop_frame(base + at) + "\t" + " ".join(f"{_parity(a):02x}{_parity(b):02x}" for a, b in pairs))
        out.append("")
    for c in _split(text, SCC_COLUMNS, 4):
        show, items = round(c.start * rate), _608_load(c.lines)
        length = sum(len(i) for i in items)
        at = max(free, show - length)
        if erase is not None and erase + 2 <= at:              # effacée avant que la suivante ne commence à charger
            emit(max(erase, free), [EDM, EDM])
            free = max(erase, free) + 2
            at = max(free, show - length)
            erase = None
        elif erase is not None and erase < show - 2:           # effacée pendant le chargement
            at = max(free, show - length - 2)
        pairs: list[tuple[int, int]] = []
        for item in items:
            if erase is not None and erase < show - 2 and at + len(pairs) >= erase:
                pairs += [EDM, EDM]
                erase = None
            pairs += item
        if erase is not None and erase < show - 2:
            pairs += [EDM, EDM]
        pairs += [EOC, EOC]
        emit(at, pairs)
        free = at + len(pairs)
        erase = max(round(c.end * rate), free)
    if erase is not None:
        emit(erase, [EDM, EDM])
    return "\n".join(out)


_608_FROM = {v: k for k, v in _608_BASIC.items()}
_608_FROM_SPECIAL = {v: k for k, v in _608_SPECIAL.items()} | {0x39: " "}
_608_FROM_EXT = {v: k for k, v in _608_EXT.items()}
_608_PAC_ROWS = {(0x11, 0): 1, (0x11, 1): 2, (0x12, 0): 3, (0x12, 1): 4, (0x15, 0): 5, (0x15, 1): 6, (0x16, 0): 7, (0x16, 1): 8,
                 (0x17, 0): 9, (0x17, 1): 10, (0x10, 0): 11, (0x13, 0): 12, (0x13, 1): 13, (0x14, 0): 14, (0x14, 1): 15}


class _Screen:
    """Décodage du canal CC1 : pop-on (écrit hors écran puis affiché), roll-up et paint-on (écrits à l'écran)."""

    def __init__(self) -> None:
        self.cues: list[Cue] = []
        self.shown: dict[int, dict[int, str]] = {}            # ligne → colonne → caractère
        self.hidden: dict[int, dict[int, str]] = {}
        self.mode, self.row, self.column, self.depth = "pop", 15, 0, 2
        self.since: float | None = None

    @property
    def page(self) -> dict[int, dict[int, str]]:
        return self.hidden if self.mode == "pop" else self.shown

    def close(self, t: float) -> None:
        lines = [" ".join("".join(row.get(c, " ") for c in range(max(row, default=0) + 1)).split()) for _, row in sorted(self.shown.items())]
        lines = [ln for ln in lines if ln]
        if lines and self.since is not None and t > self.since:
            last = self.cues[-1] if self.cues else None
            if last and last.lines == lines and abs(last.end - self.since) < 0.05:
                last.end = t
            else:
                self.cues.append(Cue(self.since, t, lines))
        self.since = t

    def write(self, char: str) -> None:
        self.page.setdefault(self.row, {})[self.column] = char
        self.column += 1

    def back(self) -> None:
        self.column = max(0, self.column - 1)
        self.page.get(self.row, {}).pop(self.column, None)

    def control(self, hi: int, lo: int, t: float) -> None:
        if lo >= 0x40:                                        # position : ligne (et couleur, ignorée)
            row = _608_PAC_ROWS.get((hi, 1 if lo >= 0x60 else 0))
            if row and self.mode == "roll" and row != self.row:   # la fenêtre défilante se déplace avec son texte
                self.shown = {r + row - self.row: x for r, x in self.shown.items() if r + row - self.row > 0}
            self.row, self.column = row or self.row, (lo & 0x0E) * 2 if lo & 0x10 else 0
        elif hi == 0x11 and lo >= 0x30:
            self.write(_608_FROM_SPECIAL.get(lo, " "))
        elif hi == 0x11:                                      # couleur en cours de ligne : une espace
            self.write(" ")
        elif hi in (0x12, 0x13):
            self.back()
            self.write(_608_FROM_EXT.get((hi, lo), "?"))
        elif hi == 0x17 and 0x21 <= lo <= 0x23:
            self.column += lo - 0x20
        elif hi in (0x14, 0x15):
            if lo == 0x20:
                self.mode = "pop"
            elif lo == 0x21:
                self.back()
            elif 0x25 <= lo <= 0x27:
                if self.mode != "roll":
                    self.close(t)
                    self.shown, self.hidden, self.row, self.column = {}, {}, 15, 0
                self.mode, self.depth = "roll", lo - 0x23
            elif lo == 0x29:
                self.mode = "paint"
            elif lo == 0x2C:
                self.close(t)
                self.shown = {}
            elif lo == 0x2D and self.mode == "roll":
                self.close(t)
                self.shown = {r - 1: x for r, x in self.shown.items() if r - 1 > self.row - self.depth}
                self.column = 0
            elif lo == 0x2E:
                self.hidden = {}
            elif lo == 0x2F:
                self.close(t)
                self.shown, self.hidden, self.mode = self.hidden, {}, "pop"


def parse_scc(text: str, start: str = "") -> list[Cue]:
    """Répliques du canal CC1 d'un fichier SCC (timecode drop frame « ; » ou non). `start` : timecode de la première image."""
    if not text.lstrip("\ufeff \r\n").startswith("Scenarist_SCC"):
        raise ValueError("fichier SCC illisible (en-tête Scenarist_SCC absent)")
    rate, screen, last, now = 30000 / 1001, _Screen(), None, 0.0
    for line in text.splitlines():
        m = re.match(r"\s*(\d\d):(\d\d):(\d\d)([:;.])(\d\d)\s+(.*)", line)
        if not m:
            continue
        h, mn, s, sep, f, words = m.groups()
        if sep == ":":
            frame = _frames((int(h), int(mn), int(s), int(f)), 30) - _frames(parse_start(start), 30)
        else:
            frame = _start_frames(f"{h}:{mn}:{s}:{f}") - _start_frames(start)
        for i, word in enumerate(re.findall(r"\b[0-9a-fA-F]{4}\b", words)):
            hi, lo = int(word[:2], 16) & 0x7F, int(word[2:], 16) & 0x7F
            now = max(0.0, (frame + i) / rate)
            if 0x10 <= hi <= 0x1F:
                if (hi, lo) == last:                          # code de commande doublé : compté une fois
                    last = None
                    continue
                last = (hi, lo)
                if hi < 0x18:                                 # canal 1 ; le second (0x18 à 0x1F) est ignoré
                    screen.control(hi, lo, now)
                continue
            last = None
            for b in (hi, lo):
                if b >= 0x20:
                    screen.write(_608_FROM.get(b, chr(b)))
    screen.close(now if screen.since is None or now > screen.since else screen.since + 3)
    return screen.cues


def to_cues(raw: bytes, ext: str, start: str = "") -> list[Cue] | None:
    """Répliques d'un EBU-STL ou d'un SCC ; None : format que FFmpeg lit lui-même."""
    if ext == "stl":
        return parse_stl(raw, start)
    if ext == "scc":
        return parse_scc(raw.decode("latin-1"), start)
    return None


def from_srt(text: str, ext: str, *, start: str = "", fps: int = 25, display: str = "teletext", language: str = "fra",
             title: str = "") -> bytes:
    cues = parse_srt(text)
    if letter := unsupported(cues):
        raise ValueError(f"{'EBU-STL' if ext == 'stl' else 'SCC'} : alphabet latin seulement (lettre « {letter} »)")
    if ext == "stl":
        return write_stl(cues, fps=fps, start=start, display=display, language=language, title=title)
    return write_scc(cues, start=start).encode("ascii")
