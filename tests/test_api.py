import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from api import Client, Server


class ApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.want = {("1-0", "devel_pack_x.tar")}
        known = {"w": {"key": hashlib.sha256(b"geheim").hexdigest()}}
        self.s = Server(0, lambda: known, self.d, self.d, lambda w, k, n: self.d / n if (k, n) in self.want else None)
        self.s.thread.start()
        self.addCleanup(self.s.http.server_close)
        self.addCleanup(self.s.http.shutdown)
        self.url = f"http://127.0.0.1:{self.s.port}/"
        self.c = Client("w", "geheim", self.url)

    def test_sync(self):
        def scheduler():
            name, report, reply = self.s.requests.get(timeout=10)
            reply.put({"hallo": name, **report})
        t = threading.Thread(target=scheduler)
        t.start()
        self.assertEqual(self.c.sync({"a": 1}), {"hallo": "w", "a": 1})
        t.join()

    def test_nur_mit_schluessel(self):
        for name, key in (("w", "falsch"), ("w", ""), ("x", "geheim"), ("", "")):
            self.assertEqual(Client(name, key, self.url).call("POST", "log", b"x", name="00-a.log", offset=0)[0], 403)

    def test_log(self):
        self.assertEqual(self.c.log("00-a.log", 0, b"hallo"), 200)
        self.assertEqual(self.c.log("00-a.log", 5, b" welt"), 200)
        self.assertEqual(self.c.log("00-a.log", 5, b" du"), 200)
        self.assertEqual((self.d / "00-a.log").read_bytes(), b"hallo du")
        self.assertEqual(self.c.log("00-a.log", 99, b"x"), 409)
        for bad in ("../00-a.log", "status.json", "00-a.log/x"):
            self.assertEqual(self.c.log(bad, 0, b"x"), 400)

    def test_datei(self):
        f = self.d / "quelle"
        f.write_bytes(bytes(range(256)) * 20000)
        self.c.file("1-0", "devel_pack_x.tar", f)
        self.assertEqual((self.d / "devel_pack_x.tar").read_bytes(), f.read_bytes())
        self.assertEqual(self.s.uploaded.get(timeout=5), ("1-0", "devel_pack_x.tar"))
        self.c.file("1-0", "../boese", f)       # will niemand: verworfen, kein Fehler
        self.assertEqual({p.name for p in self.d.iterdir()}, {"quelle", "devel_pack_x.tar"})

    def test_trees(self):
        (self.d / "a.json").write_text(json.dumps({"x": 1}))
        self.assertEqual(json.loads(self.c.trees("a.json")), {"x": 1})
        for bad in ("../a.json", "b.json", "quelle"):
            with self.assertRaises(OSError):
                self.c.trees(bad)


if __name__ == "__main__":
    unittest.main()
