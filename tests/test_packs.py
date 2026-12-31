import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import packs


class PacksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "devel_packs").mkdir()
        (self.base / "state").mkdir()
        x, y = {"t1": {"toolchain": "x"}}, {"t1": {"toolchain": "y"}}
        self.rounds = {"1": ("a", {}), "2": ("a", {}), "3": ("b", x), "5": ("b", y), "6": ("b", y)}

    def pack(self, target, seq):
        f = self.base / "devel_packs" / f"devel_pack_{target}.tar"
        f.write_text("x")
        f.with_name(f.name + ".seq").write_text(str(seq))

    def run_all(self, code="", want=("t1", "t2")):
        """Namen, die hochgeladen wurden."""
        seen = self.base / "seen"
        seen.write_text("")
        p = packs.Packs(self.base, "k", [sys.executable, "-c", "import sys,os;"
                        f"open({str(seen)!r},'a').write(sys.argv[1][-6:-4]+os.environ['UPLOAD_KEY']+' ');" + code])
        end = time.time() + 20
        while time.time() < end:
            p.last = -100
            p.tick(lambda: self.rounds, want)
            if not p.proc:
                break
            time.sleep(0.01)
        return seen.read_text().split(), p

    def test_nur_neuer_uclibc_stand(self):
        self.pack("t1", 1)
        self.pack("t2", 1)
        self.pack("alt", 1)         # gibt es nicht mehr
        self.assertEqual(self.run_all()[0], ["t1k", "t2k"])
        self.assertEqual(self.run_all()[0], [])
        self.pack("t1", 2)          # nur das Test-Repo war neu
        self.assertEqual(self.run_all()[0], [])
        self.pack("t1", 3)
        self.pack("t2", 4)          # von Hand gestartet
        self.assertEqual(self.run_all()[0], ["t1k"])
        self.pack("t1", 5)          # neue Toolchain
        self.assertEqual(self.run_all()[0], ["t1k"])
        self.pack("t1", 6)
        self.assertEqual(self.run_all()[0], [])

    def test_fehler_wird_nachgeholt(self):
        self.pack("t1", 1)
        seen, p = self.run_all("sys.exit(1)")
        self.assertEqual(seen, ["t1k"])
        self.assertIn("t1", p.error)
        self.assertEqual(self.run_all()[0], ["t1k"])

    def test_fehler_haelt_die_anderen_nicht_auf(self):
        self.pack("t1", 1)
        self.pack("t2", 1)
        seen, p = self.run_all("sys.exit('t1' in sys.argv[1])")
        self.assertEqual(seen, ["t1k", "t2k"])
        self.assertEqual(list(p.failed), ["devel_pack_t1.tar"])

    def test_ohne_schluessel(self):
        self.pack("t1", 1)
        p = packs.Packs(self.base)
        p.tick(lambda: self.rounds, ["t1"])
        self.assertIsNone(p.proc)


if __name__ == "__main__":
    unittest.main()
