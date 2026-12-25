#!/usr/bin/env python3
"""Playout simulé : « diffuse » les vidéos d'un dossier et écrit le journal d'antenne qu'un vrai playout écrirait.

    python3 scripts/simulators/playout.py --media /mnt/playout --log /mnt/playout/journaux

Chaque fichier vidéo du dossier est « joué » à son tour, en boucle, sans être lu ni modifié. À la fin de chaque passage, une ligne
s'ajoute à `asrun_AAAA-MM-JJ.csv`. Dans Theia : Paramètres → Échanges → Journal de diffusion, dossier « journaux ».
--day 2026-12-24 écrit d'un coup une journée entière ; --speed 60 joue une heure par minute ; --xml écrit du XML.
Python seul ; durées lues avec ffprobe s'il est installé, sinon 30 s."""
import argparse
import csv
import io
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import quoteattr

VIDEO = {".mxf", ".mov", ".mp4", ".ts", ".mkv", ".avi", ".mpg"}
HEADER = ["Date", "Start Time", "Duration", "House ID", "Title", "Channel", "Status"]


def duration(path: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return max(0.04, float(out.stdout.strip()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 30.0


def tc(seconds: float) -> str:
    frames = round(seconds * 25)
    s = frames // 25
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}:{frames % 25:02d}"


class Journal:
    def __init__(self, folder: Path, channel: str, xml: bool):
        self.folder, self.channel, self.xml, self.day, self.rows = folder, channel, xml, None, []
        folder.mkdir(parents=True, exist_ok=True)

    def add(self, start: datetime, seconds: float, media: Path, state: str) -> None:
        if self.day != start.date():
            self.day, self.rows = start.date(), []
        row = [f"{start:%Y-%m-%d}", f"{start:%H:%M:%S}:{start.microsecond // 40000:02d}", tc(seconds), media.name, media.stem, self.channel, state]
        self.rows.append(row)
        path = self.folder / f"asrun_{self.day}.{'xml' if self.xml else 'csv'}"
        if self.xml:
            keys = ["date", "startTime", "duration", "houseId", "title", "channel", "status"]
            events = "\n".join("  <event " + " ".join(f"{k}={quoteattr(v)}" for k, v in zip(keys, r)) + "/>" for r in self.rows)
            path.write_text(f'<?xml version="1.0" encoding="UTF-8"?>\n<asRun>\n{events}\n</asRun>\n', encoding="utf-8")
            return
        text = io.StringIO()
        w = csv.writer(text, delimiter=";")
        if not path.exists():
            w.writerow(HEADER)
        w.writerow(row)
        with path.open("a", encoding="utf-8", newline="") as f:
            f.write(text.getvalue())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--media", type=Path, required=True, help="dossier des vidéos envoyées par Theia")
    p.add_argument("--log", type=Path, required=True, help="dossier où écrire les journaux")
    p.add_argument("--channel", default="Theia 1")
    p.add_argument("--day", help="écrire d'un coup cette journée (AAAA-MM-JJ), puis s'arrêter")
    p.add_argument("--speed", type=float, default=1.0, help="accélération (60 : une heure par minute)")
    p.add_argument("--count", type=int, default=0, help="s'arrêter après ce nombre de passages (0 : sans fin)")
    p.add_argument("--faults", type=float, default=2.0, help="passages ratés ou coupés, en %%")
    p.add_argument("--xml", action="store_true")
    a = p.parse_args()
    if a.speed <= 0:
        p.error("--speed doit être positif")
    journal, known, played = Journal(a.log, a.channel, a.xml), {}, 0
    clock = datetime.strptime(a.day, "%Y-%m-%d") if a.day else datetime.now()
    end = clock + timedelta(days=1) if a.day else None
    while True:
        files = sorted(f for f in a.media.rglob("*") if f.suffix.lower() in VIDEO and f.is_file() and not f.name.startswith("."))
        if not files:
            print(f"aucune vidéo dans {a.media}" + ("" if a.day else " : nouvel essai dans 10 s"), file=sys.stderr)
            if a.day:
                return 1
            time.sleep(10)
            continue
        for media in files:
            seconds = known.setdefault(media, None) or duration(media)
            known[media] = seconds
            state = "Aired"
            if random.random() * 100 < a.faults:
                state, seconds = random.choice((("Aborted", seconds / 2), ("Failed", 0.0)))
            if not a.day:
                print(f"{clock:%H:%M:%S}  {media.name}  {tc(seconds)}  {state}", flush=True)
                time.sleep(seconds / a.speed)
            journal.add(clock, seconds, media, state)
            clock += timedelta(seconds=max(seconds, 0.04))
            played += 1
            if (end and clock >= end) or (a.count and played >= a.count):
                print(f"{played} passages écrits dans {a.log}")
                return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
