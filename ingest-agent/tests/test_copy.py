import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from theia_ingest import cards, copier, volumes


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src = self.tmp / "a.mp4"
        self.src.write_bytes(os.urandom(10_000_000))
        st = self.src.stat()
        self.stat = (st.st_size, st.st_mtime_ns)
        self.targets = [self.tmp / "d1" / "x" / "a.mp4", self.tmp / "d2" / "x" / "a.mp4"]

    def leftovers(self):
        return [p for p in self.tmp.rglob("*theia-ingest-part")]


class CopyTest(Base):
    def test_two_verified_copies(self):
        done = {"copy": 0, "verify": 0}

        def progress(phase, n):
            done[phase] += n
        sha = copier.copy_verified(self.src, self.targets, *self.stat, progress=progress)
        self.assertEqual(sha, hashlib.sha256(self.src.read_bytes()).hexdigest())
        for t in self.targets:
            self.assertEqual(t.read_bytes(), self.src.read_bytes())
            self.assertEqual(t.stat().st_mtime, self.src.stat().st_mtime)
        self.assertEqual(done, {"copy": self.stat[0], "verify": 2 * self.stat[0]})
        self.assertEqual(self.leftovers(), [])

    def test_corrupted_copy_is_never_accepted(self):
        real = copier.digest

        def corrupt(path, *args):
            if "d2" in path.parts:
                with open(path, "r+b") as f:
                    f.seek(5_000_000)
                    f.write(b"corrompu")
            return real(path, *args)
        with mock.patch.object(copier, "digest", corrupt), self.assertRaisesRegex(copier.CopyError, "différente de la source"):
            copier.copy_verified(self.src, self.targets, *self.stat)
        self.assertFalse(any(t.exists() for t in self.targets))
        self.assertEqual(self.leftovers(), [])

    def test_never_overwrites(self):
        self.targets[0].parent.mkdir(parents=True)
        self.targets[0].write_bytes(b"autre rush")
        with self.assertRaisesRegex(copier.CopyError, "existe déjà"):
            copier.copy_verified(self.src, self.targets, *self.stat)
        self.assertEqual(self.targets[0].read_bytes(), b"autre rush")

    def test_identical_copy_is_kept(self):
        copier.copy_verified(self.src, self.targets[:1], *self.stat)
        inode = self.targets[0].stat().st_ino
        copier.copy_verified(self.src, self.targets, *self.stat)
        self.assertEqual(self.targets[0].stat().st_ino, inode)
        self.assertTrue(self.targets[1].exists())

    def test_source_changed(self):
        with self.assertRaisesRegex(copier.CopyError, "a changé"):
            copier.copy_verified(self.src, self.targets, self.stat[0] - 1, self.stat[1])

    def test_stop_leaves_nothing(self):
        with self.assertRaises(copier.Stopped):
            copier.copy_verified(self.src, self.targets, *self.stat, stop=lambda: True)
        self.assertFalse(any(t.exists() for t in self.targets))
        self.assertEqual(self.leftovers(), [])

    @unittest.skipUnless(shutil.which("sha256sum") and os.name == "posix", "sha256sum absent")
    def test_manifest_with_real_sha256sum(self):
        entries = []
        for name in ("simple.mp4", "é à.mov", "anti\\slash.mxf", "saut\nligne.wav"):
            p = self.tmp / "job" / name
            p.parent.mkdir(exist_ok=True)
            p.write_text(name)
            entries.append((hashlib.sha256(name.encode()).hexdigest(), name))
        (self.tmp / "job.sha256").write_text(copier.manifest("job", entries))
        tool = ["shasum", "-a", "256"] if sys.platform == "darwin" else ["sha256sum"]     # celui de macOS a d'autres options
        self.assertEqual(subprocess.run([*tool, "-c", "--strict", "job.sha256"], cwd=self.tmp, capture_output=True).returncode, 0)


class CardTest(Base):
    def make(self, *names):
        root = self.tmp / "card"
        for n in names:
            p = root / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
        return root

    def test_kinds(self):
        for kind, name in {"Sony XDCAM EX": "BPAV/CLPR/1/1.MP4", "Sony XAVC S": "PRIVATE/M4ROOT/CLIP/C1.MP4", "Panasonic P2": "CONTENTS/VIDEO/1.MXF",
                           "Canon XF": "CONTENTS/CLIPS001/1.MXF", "AVCHD": "PRIVATE/AVCHD/BDMV/STREAM/0.MTS", "RED": "A001.RDM/A.RDC/a.R3D",
                           "DCIM": "DCIM/100/1.MP4", None: "vrac/1.mp4"}.items():
            with self.subTest(kind):
                root = self.make(name, *(["CONTENTS/CLIP/1.XML"] if kind == "Panasonic P2" else []))
                self.assertEqual(cards.detect(root), kind)
                shutil.rmtree(root)

    def test_scan(self):
        root = self.make("XDROOT/Clip/1.MXF", "XDROOT/Clip/1M01.XML", "XDROOT/Sub/1S.MXF", ".DS_Store", "._1.MXF", ".Trashes/x.mxf")
        (root / "vide.mp4").touch()
        card = cards.scan(root)
        self.assertEqual([(f.path, f.media) for f in card.files], [("XDROOT/Clip/1.MXF", True), ("XDROOT/Clip/1M01.XML", False),
                                                                   ("XDROOT/Sub/1S.MXF", False), ("vide.mp4", False)])

    @unittest.skipUnless(os.name == "posix", "liens symboliques")
    def test_links_are_not_followed_but_reported(self):
        root = self.make("1.mp4")
        (root / "secret.mp4").symlink_to(self.src)
        (root / "dir").symlink_to(self.tmp)
        card = cards.scan(root)
        self.assertEqual([f.path for f in card.files], ["1.mp4"])
        self.assertEqual(sorted(card.skipped), ["dir", "secret.mp4"])

    @unittest.skipUnless(os.name == "posix" and os.geteuid(), "droits POSIX")
    def test_unreadable_folder_is_an_error(self):
        root = self.make("1.mp4", "ferme/2.mp4")
        (root / "ferme").chmod(0)
        self.addCleanup((root / "ferme").chmod, 0o700)
        with self.assertRaises(cards.CardError):
            cards.scan(root)

    def test_plugged_volumes(self):
        for path, name in volumes.plugged():
            self.assertTrue(path.is_absolute() and name)

    def test_linux_mounts(self):
        table = "/dev/sda1 / ext4 rw 0 0\n/dev/sdb1 /run/media/moi/CARTE\\040A exfat rw 0 0\n/dev/sdc1 /media/B vfat rw 0 0\n"
        self.assertEqual([p.as_posix() for p in volumes._linux(table)], ["/run/media/moi/CARTE A", "/media/B"])
