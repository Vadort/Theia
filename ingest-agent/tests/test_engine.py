import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_theia import TOKEN, FakeTheia
from theia_ingest import copier
from theia_ingest.engine import Duplicate, Engine, Refused, slug
from theia_ingest.presence import Presence, offload
from theia_ingest.store import Store
from theia_ingest.theia import Theia


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.card = self.tmp / "carte"
        clips = self.card / "PRIVATE/M4ROOT/CLIP"
        clips.mkdir(parents=True)
        self.data = {f"C000{i}.MP4": os.urandom(3500) for i in (1, 2)}
        for name, data in self.data.items():
            (clips / name).write_bytes(data)
            (clips / name.replace(".MP4", "M01.XML")).write_text("<xml/>")
        self.dests = [self.tmp / "d1", self.tmp / "d2"]
        for d in self.dests:
            d.mkdir()
        self.fake = FakeTheia()
        self.addCleanup(self.fake.close)
        self.store = Store(self.tmp / "db" / "x.db")
        self.addCleanup(lambda: self.store.close())
        self.engine = self.make()

    def make(self, token=TOKEN):
        return Engine(self.store, self.dests, Theia(self.fake.url, token, timeout=5))

    def create(self, **kw):
        return self.engine.create(str(self.card), "Mairie", **{"clips": "all", **kw})

    def job(self, n):
        return self.store.job(n)

    def copied(self, **kw):
        n = self.create(**kw)
        self.assertTrue(self.engine.copy_next())
        self.assertEqual((self.job(n)["copy_state"], self.job(n)["error"]), ("done", None))
        return n

    def again(self, n):
        """Avance l'heure du prochain essai."""
        self.store.update("jobs", n, next_try=0)
        self.engine.upload_next()

    def test_whole_path(self):
        n = self.copied(theia_folder="b", metadata={"Journaliste": " Ana ", "Vide": " "})
        shutil.rmtree(self.card)               # la carte est retirée : l'envoi lit les copies
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "done")
        self.assertEqual(sorted(a["data"] for a in self.fake.assets.values()), sorted(self.data.values()))
        for a in self.fake.assets.values():
            self.assertEqual(a["metadata"], [{"key": "Journaliste", "value": "Ana"}])
            self.assertEqual(a["up"]["folder_id"], "b")
        self.assertIn("Mairie - C0001", [a["up"]["title"] for a in self.fake.assets.values()])
        folder = self.job(n)["folder"]
        for d in self.dests:
            self.assertEqual(len((d / f"{folder}.sha256").read_text().splitlines()), 4)

    def test_network_cut_resumes_at_missing_part(self):
        n = self.copied()
        self.fake.fail = lambda m, p: 503 if len(self.fake.parts_received) == 2 else None
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "waiting")
        self.assertGreater(self.job(n)["next_try"], time.time())
        self.assertFalse(self.engine.upload_next())      # pas avant l'heure
        self.fake.fail = lambda m, p: None
        self.again(n)
        self.assertEqual(self.job(n)["upload_state"], "done")
        self.assertEqual(len(self.fake.parts_received), len(set(self.fake.parts_received)))
        self.assertEqual(len(self.fake.assets), 2)

    def test_lost_answer_does_not_duplicate(self):
        n = self.copied()
        self.fake.fail = lambda m, p: "drop" if p.endswith("/complete") else None
        self.engine.upload_next()
        self.assertEqual(len(self.fake.assets), 1)       # créé, mais l'agent n'en sait rien
        self.fake.fail = lambda m, p: None
        self.again(n)
        self.assertEqual((self.job(n)["upload_state"], len(self.fake.assets)), ("done", 2))

    def test_expired_upload_restarts(self):
        n = self.copied()
        self.fake.fail = lambda m, p: 503 if len(self.fake.parts_received) == 2 else None
        self.engine.upload_next()
        self.fake.uploads.clear()
        self.fake.fail = lambda m, p: None
        self.again(n)
        self.assertEqual((self.job(n)["upload_state"], len(self.fake.assets)), ("done", 2))

    def test_refused_metadata_keeps_media_and_retries(self):
        n = self.copied(metadata={"A": "b"})
        self.fake.fail = lambda m, p: 403 if p.endswith("/metadata") else None
        self.engine.upload_next()
        self.assertEqual((self.job(n)["upload_state"], len(self.fake.assets)), ("failed", 2))
        self.assertIn("média envoyé, mais sa fiche", self.store.files(n)[0]["error"])
        self.fake.fail = lambda m, p: None
        self.engine.retry(n)
        self.engine.upload_next()
        self.assertEqual((self.job(n)["upload_state"], len(self.fake.assets)), ("done", 2))
        self.assertFalse([f for f in self.store.files(n) if f["error"]])

    def test_bad_token_stops_at_once(self):
        self.engine = self.make("mauvais")
        n = self.copied()
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "failed")
        self.assertEqual(len(self.fake.calls), 1)

    def test_card_pulled_out_then_back(self):
        real, seen = copier.copy_verified, []

        def pulled(source, *args):
            seen.append(source.name)
            if len(seen) == 3:
                raise OSError(5, "Input/output error")
            return real(source, *args)
        n = self.create()
        with mock.patch.object(copier, "copy_verified", pulled):
            self.engine.copy_next()
            self.assertEqual(self.job(n)["copy_state"], "failed")
            self.assertFalse(self.engine.upload_next())  # rien n'est envoyé avant une copie complète
            self.engine.retry(n)
            self.engine.copy_next()
        self.assertEqual(self.job(n)["copy_state"], "done")
        self.assertEqual(len(seen), 5)                   # les deux premiers fichiers ne sont pas relus

    def test_missing_card_has_a_clear_message(self):
        n = self.create()
        self.card.rename(self.tmp / "ailleurs")
        self.engine.copy_next()
        self.assertIn("remettez-la", self.job(n)["error"])
        (self.tmp / "ailleurs").rename(self.card)
        self.engine.retry(n)
        self.engine.copy_next()
        self.assertEqual((self.job(n)["copy_state"], self.job(n)["error"]), ("done", None))

    def test_restart_after_crash(self):
        n = self.create()
        self.store.update("jobs", n, copy_state="running")
        self.store.close()
        self.store = Store(self.tmp / "db" / "x.db")
        self.engine = self.make()
        self.engine.start()
        try:
            end = time.time() + 10
            while self.job(n)["upload_state"] != "done" and time.time() < end:
                time.sleep(0.02)
        finally:
            self.engine.stop()
        self.assertEqual(self.job(n)["upload_state"], "done")

    def test_cancel_and_resume(self):
        n = self.create()
        self.engine.cancel(n)
        self.assertFalse(self.engine.copy_next())
        self.assertEqual((self.job(n)["copy_state"], self.job(n)["upload_state"]), ("cancelled", "cancelled"))
        self.engine.retry(n)
        self.engine.copy_next()
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "done")

    def test_cancel_during_upload(self):
        n = self.copied()

        def fail(method, path):
            if len(self.fake.parts_received) == 1 and method == "PUT" and self.job(n)["upload_state"] == "running":
                self.engine.cancel(n)
        self.fake.fail = fail
        self.engine.upload_next()
        self.assertEqual((self.job(n)["upload_state"], self.fake.uploads, self.fake.assets), ("cancelled", {}, {}))

    def test_cancel_after_the_last_step_is_not_lost(self):
        n = self.copied()
        self.fake.fail = lambda m, p: 503
        self.engine.upload_next()
        self.engine.cancel(n)
        self.assertEqual(self.job(n)["upload_state"], "cancelled")
        self.fake.fail = lambda m, p: None
        self.assertFalse(self.engine.upload_next())

    def test_duplicate(self):
        self.copied()
        with self.assertRaises(Duplicate):
            self.engine.create(str(self.card), "Encore")
        n = self.create(force=True)
        self.assertTrue(self.job(n)["folder"].endswith("_2"))

    def test_missing_disk(self):
        self.dests[1].rmdir()
        n = self.create()
        self.engine.copy_next()
        self.assertIn("destination absente", self.job(n)["error"])
        self.assertFalse(self.dests[1].exists())

    def test_disk_full(self):
        n = self.create()
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=1000)):
            self.engine.copy_next()
        self.assertIn("place insuffisante", self.job(n)["error"])

    def test_refused(self):
        for source, name in ((str(self.tmp), "x"), (str(self.dests[0]), "x"), ("relatif", "x"), (str(self.card), " "), (str(self.tmp / "rien"), "x"), (None, "x")):
            with self.subTest(source=source, name=name), self.assertRaises(Refused):
                self.engine.create(source, name)
        for metadata in ([], {"a": 1}, {"a" * 65: "x"}):
            with self.assertRaises(Refused):
                self.engine.create(str(self.card), "x", metadata=metadata)

    def test_description_keeps_what_theia_wrote(self):
        self.fake.origin = [{"key": "Origine", "value": "Agent d'ingest"}, {"key": "journaliste", "value": "x"}]
        self.copied(metadata={"Journaliste": "Ana"})
        self.engine.upload_next()
        self.assertEqual(next(iter(self.fake.assets.values()))["metadata"], [{"key": "Journaliste", "value": "Ana"}, {"key": "Origine", "value": "Agent d'ingest"}])

    def presence(self):
        return Presence(self.engine, Theia(self.fake.url, TOKEN, timeout=5), self.tmp / "db")

    def test_presence(self):
        p = self.presence()
        p.step()
        p.step()                               # rien de neuf : pas de seconde annonce
        self.assertEqual([a["offloads"] for a in self.fake.agents[p.id]], [[]])
        n = self.copied(clips=["PRIVATE/M4ROOT/CLIP/C0001.MP4"])
        p.step()
        self.engine.upload_next()
        p.step()
        seen = [a["offloads"][0] for a in self.fake.agents[p.id][1:]]
        self.assertEqual([(o["id"], o["state"], o["clips"], o["clips_sent"], o["percent"]) for o in seen], [(n, "sending", 1, 0, 0), (n, "sent", 1, 1, 100)])
        self.assertEqual(next(iter(self.fake.assets.values()))["up"]["agent_id"], p.id)
        self.assertEqual(self.presence().id, p.id)                             # même poste après un redémarrage

    def test_presence_of_another_account_takes_a_new_id(self):
        p = self.presence()
        self.fake.owner = old = p.id
        p.step()
        self.assertNotEqual(p.id, old)
        self.assertEqual(list(self.fake.agents), [p.id])
        self.assertEqual(self.presence().id, p.id)

    def test_presence_failures(self):
        p = self.presence()
        for code, refused in ((401, True), (404, False), (503, False)):
            self.fake.fail = lambda m, path, code=code: code
            p._next = 0
            p.step()
            self.assertEqual((p.refused, self.engine.theia.agent_id), (refused, None))
            before = len(self.fake.calls)
            p.step()                           # en panne : pas d'essai à chaque seconde
            self.assertEqual(len(self.fake.calls), before)
        self.fake.fail = lambda m, path: None
        p._next = 0
        p.step()
        self.assertEqual((p.refused, self.engine.theia.agent_id), (False, p.id))

    def test_presence_progress_and_states(self):
        n = self.create()
        row = {**self.store.summary()[0], "size": 1000, "copied": 500}
        self.assertEqual(offload(row, {"bytes": 300, "total": 600, "size": 200})["percent"], 60)
        for copy, upload, state in (("queued", "pending", "copying"), ("done", "none", "copied"), ("done", "waiting", "sending"), ("done", "failed", "failed"),
                                    ("cancelled", "pending", "cancelled"), ("failed", "pending", "failed")):
            self.assertEqual(offload({**row, "copy_state": copy, "upload_state": upload}, None)["state"], state)
        self.assertTrue(n)

    def test_nothing_is_sent_unless_chosen(self):
        n = self.copied(clips=[])
        self.assertEqual(self.job(n)["upload_state"], "none")
        self.assertFalse(self.engine.upload_next())
        self.assertEqual(self.fake.calls, [])
        shutil.rmtree(self.card)
        self.engine.send(n, ["PRIVATE/M4ROOT/CLIP/C0002.MP4"])       # choisi après coup, sans la carte
        self.engine.upload_next()
        self.assertEqual([a["data"] for a in self.fake.assets.values()], [self.data["C0002.MP4"]])
        for bad in ([], ["../x.mp4"], ["PRIVATE/M4ROOT/CLIP/C0001M01.XML"], None, "tout"):
            with self.assertRaises(Refused):
                self.engine.send(n, bad)

    def test_clip_added_during_upload_is_sent_too(self):
        n = self.copied(clips=["PRIVATE/M4ROOT/CLIP/C0001.MP4"])

        def add(method, path):
            if path.endswith("/complete") and len(self.fake.assets) == 0:
                self.engine.send(n, ["PRIVATE/M4ROOT/CLIP/C0002.MP4"])
        self.fake.fail = add
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "pending")
        self.engine.upload_next()
        self.assertEqual((self.job(n)["upload_state"], len(self.fake.assets)), ("done", 2))

    def test_ingest_folder_is_asked_once(self):
        self.copied()
        self.engine.upload_next()
        self.assertEqual(self.fake.calls.count(("POST", "/folders/ingest")), 1)
        self.assertEqual({a["up"]["folder_id"] for a in self.fake.assets.values()}, {"ingest-1"})

    def test_deleted_ingest_folder_is_asked_again_only_once(self):
        n = self.copied()
        self.fake.fail = lambda m, p: 404 if (m, p) == ("POST", "/uploads") else None
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "failed")
        self.assertLessEqual(self.fake.calls.count(("POST", "/uploads")), 4)     # deux essais par fichier

    def test_older_theia_without_ingest_folder(self):
        n = self.copied()
        self.fake.fail = lambda m, p: 405 if p == "/folders/ingest" else None
        self.engine.upload_next()
        self.assertEqual(self.job(n)["upload_state"], "done")
        self.assertNotIn("folder_id", next(iter(self.fake.assets.values()))["up"])

    def test_slug(self):
        self.assertEqual([slug(s) for s in ("Été à Bayonne !", "../../etc", "日本")], ["Ete-a-Bayonne", "etc", "carte"])

    def test_summary_is_json(self):
        self.copied()
        json.dumps(self.store.summary())
