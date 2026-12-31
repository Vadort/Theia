import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_theia import TOKEN, FakeTheia
from theia_ingest import cli, config
from theia_ingest.agent import Agent
from theia_ingest.web import Server

JSON = {"Content-Type": "application/json", "X-Theia-Ingest": "1"}


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "rushes").mkdir()
        (self.tmp / "carte" / "DCIM").mkdir(parents=True)
        (self.tmp / "carte" / "DCIM" / "1.mp4").write_bytes(b"video")
        self.fake = FakeTheia()
        self.addCleanup(self.fake.close)
        with mock.patch.object(config, "data_dir", lambda: self.tmp / "data"):
            self.agent = Agent(self.tmp / "conf" / "config.toml", None)
        self.server = Server(0, self.agent)
        self.agent.start()
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.agent.stop)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        conn.request(method, path, None if body is None else json.dumps(body), headers if headers is not None else JSON)
        answer = conn.getresponse()
        raw = answer.read()
        conn.close()
        return answer.status, json.loads(raw) if "json" in answer.getheader("Content-Type") else raw.decode()

    def setup_agent(self, **changes):
        return self.ask("POST", "/api/settings", {"destinations": [str(self.tmp / "rushes")], "theia_url": self.fake.url, "theia_token": TOKEN, **changes})

    def test_first_setup_then_reload(self):
        self.assertTrue(self.ask("GET", "/api/state")[1]["setup"])
        self.assertEqual(self.ask("POST", "/api/jobs", {})[0], 422)
        self.assertEqual(self.setup_agent(), (200, {}))
        state = self.ask("GET", "/api/state")[1]
        self.assertTrue(state["theia"])
        self.assertNotIn(TOKEN, json.dumps([state, self.ask("GET", "/api/settings")[1]]))
        with mock.patch.dict(os.environ):
            os.environ.pop("THEIA_TOKEN", None)
            cfg = config.load(self.agent.path)
        self.assertEqual((cfg.destinations, cfg.theia_url, cfg.theia_token), ([self.tmp / "rushes"], self.fake.url, TOKEN))
        self.assertNotIn(TOKEN, repr(cfg))
        if os.name == "posix":
            self.assertEqual((self.agent.path.parent / "token").stat().st_mode & 0o777, 0o600)

    def test_bad_settings_are_not_saved(self):
        for changes in ({"theia_token": "mauvais"}, {"theia_token": ""}, {"theia_url": "ftp://x"}, {"theia_url": "http://[x"}, {"destinations": []},
                        {"destinations": ["/n/existe/pas"]}, {"destinations": "x"}):
            with self.subTest(changes):
                self.assertEqual(self.setup_agent(**changes)[0], 422)
        self.assertFalse(self.agent.path.exists())

    def test_known_token_never_goes_to_a_new_address(self):
        self.setup_agent()
        other = FakeTheia()
        self.addCleanup(other.close)
        self.assertEqual(self.setup_agent(theia_url=other.url, theia_token="")[0], 422)
        self.assertEqual(other.calls, [])
        self.assertEqual(self.setup_agent(theia_token="")[0], 200)

    def test_sign_in_with_an_account(self):
        account = {"theia_token": "", "username": "ana", "password": "secret"}
        status, answer = self.setup_agent(**{**account, "password": "faux"})
        self.assertEqual((status, "identifiants invalides" in answer["error"]), (422, True))
        self.fake.code = "123456"
        self.assertTrue(self.setup_agent(**account)[1]["code_needed"])
        self.assertEqual(self.setup_agent(**account, code="000000")[0], 422)
        self.assertEqual(self.setup_agent(**account, code="123456"), (200, {}))
        self.assertEqual((self.fake.tokens[-1]["scopes"], self.fake.tokens[-1]["expires_in_days"]), (["read", "upload", "edit"], 90))
        self.assertFalse(self.fake.session)              # session refermée
        self.assertEqual(self.ask("GET", "/api/settings")[1]["account"], "test")
        written = "".join(p.read_text(errors="replace") for p in self.tmp.rglob("*") if p.is_file())
        self.assertNotIn("secret", written)
        self.assertEqual([t["id"] for t in self.fake.tokens], ["vieux", "neuf"])     # les autres tokens du compte ne sont pas touchés
        self.agent.cfg.theia_token = "mam_pat_vieux_suite"
        self.setup_agent(**account, code="123456")
        self.assertNotIn("vieux", [t["id"] for t in self.fake.tokens])               # l'ancien accès de cet agent est révoqué

    def test_password_is_not_sent_to_a_bad_address(self):
        self.assertEqual(self.setup_agent(theia_url="ftp://x", username="ana", password="secret")[0], 422)
        self.assertEqual(self.fake.calls, [])

    def test_job(self):
        self.setup_agent()
        self.assertEqual(self.ask("GET", "/api/folders")[1], [{"id": "b", "path": "Médias / Rushes", "describe": False}])
        status, card = self.ask("GET", f"/api/scan?path={self.tmp / 'carte'}")
        self.assertEqual((status, card["kind"], len(card["clips"])), (200, "DCIM", 1))
        body = {"source": str(self.tmp / "carte"), "name": "Test"}
        self.assertEqual(self.ask("POST", "/api/jobs", body), (201, {"id": 1}))
        status, answer = self.ask("POST", "/api/jobs", body)
        self.assertEqual((status, answer["duplicate"]), (409, True))
        self.assertEqual(self.ask("GET", "/api/jobs/1")[1]["name"], "Test")
        self.assertEqual(self.ask("GET", "/api/jobs/99")[0], 404)

    def media(self, url, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        conn.request("GET", url, headers=headers)
        answer = conn.getresponse()
        body = answer.read()
        conn.close()
        return answer.status, answer.getheader("Content-Range"), body

    def test_preview(self):
        self.setup_agent()
        root = self.tmp / "sony"
        for name, data in {"XDROOT/Clip/C0001.MXF": b"mxf", "XDROOT/Clip/C0010.MXF": b"mxf10", "XDROOT/Sub/C0001S01.MP4": b"0123456789", "note.txt": b"secret"}.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
        card = self.ask("GET", f"/api/scan?path={root}")[1]
        self.assertEqual([(c["path"][-9:], c["proxy"], c["direct"]) for c in card["clips"]], [("C0001.MXF", True, True), ("C0010.MXF", False, False)])
        url = f"/media/{card['id']}/0/direct"
        self.assertEqual(self.media(url), (200, None, b"0123456789"))
        self.assertEqual(self.media(url, Range="bytes=2-4"), (206, "bytes 2-4/10", b"234"))
        self.assertEqual(self.media(url, Range="bytes=-3"), (206, "bytes 7-9/10", b"789"))
        self.assertEqual(self.media(url, Range="bytes=8-"), (206, "bytes 8-9/10", b"89"))
        self.assertEqual(self.media(url, Range="bytes=x-")[0], 200)
        self.assertEqual(self.media(f"/media/{card['id']}/0/original")[2], b"mxf")
        for bad in (f"/media/{card['id']}/2/direct", f"/media/{'x' * 32}/0/direct", f"/media/{card['id']}/../note.txt"):
            self.assertEqual(self.media(bad)[0], 404)

    def test_other_sites_are_refused(self):
        body = {"destinations": [str(self.tmp / "rushes")]}
        self.assertEqual(self.ask("GET", "/api/state", headers={"Host": "pirate.exemple"})[0], 403)
        self.assertEqual(self.ask("POST", "/api/settings", body, {"Content-Type": "application/json"})[0], 403)
        self.assertEqual(self.ask("POST", "/api/settings", body, {"Content-Type": "text/plain", "X-Theia-Ingest": "1"})[0], 403)
        self.assertIsNone(self.agent.cfg)

    def test_pages(self):
        for path, word in (("/", "Theia Ingest"), ("/app.js", "use strict"), ("/style.css", ":root")):
            status, text = self.ask("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(word, text)
        self.assertEqual(self.ask("GET", "/../config.py")[0], 422)     # pas encore réglé
        self.setup_agent()
        self.assertEqual(self.ask("GET", "/../config.py")[0], 404)

    def test_running_agent_is_recognised(self):
        self.assertTrue(cli._running(self.server.server_port))
        self.assertFalse(cli._running(int(self.fake.url.rsplit(":", 1)[1])))


class ConfigTest(unittest.TestCase):
    def test_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            with self.assertRaises(config.Missing):
                config.load(path)
            for text in ("x =", "destinations = []", "destinations = ['relatif']", "destinations = ['/a', '/a']", "destinations = ['/a']\nport = true",
                         "destinations = ['/a']\n[theia]\nurl = 5\n", "destinations = ['/a']\n[theia]\nurl = 'http://x'\ntoken_file = '/n/existe/pas'"):
                path.write_text(text)
                with self.subTest(text), mock.patch.dict(os.environ, {"THEIA_TOKEN": "x"} if "= 5" in text else {}), self.assertRaises(config.ConfigError):
                    config.load(path)
