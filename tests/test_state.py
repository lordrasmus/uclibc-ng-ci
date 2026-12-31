import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ci_state import State

U, T = {"sha": "a" * 40, "subject": "u"}, {"sha": "b" * 40, "subject": "t"}


def result(target, status, **tests):
    r = {"target": target, "status": status, "total_seconds": 5, "reason": None}
    if tests:
        r["tests"] = {k: [v, ""] for k, v in tests.items()}
        r["counts"] = {s: list(tests.values()).count(s) for s in ("PASS", "FAIL", "SKIP")}
    return r


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def round(self, rid, *results):
        s = State(self.root, U, T, [r["target"] for r in results], False)
        s.round["id"] = rid
        for r in results:
            s.finished(r, self.root)
        s.finish("done")
        for f in (self.root / "rounds").glob("2*.json"):   # der Start unter echter Uhrzeit
            f.unlink()
        return json.loads((self.root / "status.json").read_text())["rounds"][0]["targets"]

    def test_neu_rot_und_behoben(self):
        e = self.round("1a", result("x", "tests", a="FAIL", b="PASS"))["x"]
        self.assertNotIn("new", e)                          # kein Vergleich möglich
        e = self.round("1b", result("x", "tests", a="FAIL", b="FAIL"))["x"]
        self.assertEqual(e["new"], ["b"])
        e = self.round("1c", result("x", "tests", a="FAIL", b="FAIL"))["x"]
        self.assertEqual(e["new"], [])
        # Infrastruktur sagt nichts aus und darf den Vergleich nicht verschieben
        self.round("1d", result("x", "infra"))
        e = self.round("1e", result("x", "pass", a="PASS", b="PASS"))["x"]
        self.assertTrue(e["fixed"])
        e = self.round("1f", result("x", "build"))["x"]
        self.assertEqual(e["new"], ["build"])

    def test_rot_seit(self):
        self.round("1a", result("x", "pass", a="PASS", b="PASS"))
        self.round("1b", result("x", "tests", a="FAIL", b="PASS"))
        self.round("1c", result("x", "build"))
        e = self.round("1d", result("x", "tests", a="FAIL", b="FAIL"))["x"]
        # a ist seit 1b rot, der kaputte Bau dazwischen ändert daran nichts
        self.assertEqual(e["new"], ["b"])
        self.assertEqual([(g["round"], g["names"], g["good"]["round"]) for g in e["red_since"]],
                         [("1d", ["b"], "1b"), ("1b", ["a"], "1a")])
        e = self.round("1e", result("y", "tests", a="FAIL"))["y"]
        self.assertIsNone(e["red_since"][0]["good"])

    def test_viele_runden(self):
        self.round("1000", result("x", "tests", a="FAIL"))
        for i in range(1, 55):
            e = self.round(f"{1000 + i}", result("y", "pass", a="PASS"))
        e = self.round("1099", result("x", "tests", a="FAIL"))["x"]
        s = json.loads((self.root / "status.json").read_text())
        self.assertEqual((e["new"], e["red_since"][0]["round"]), ([], "1000"))
        self.assertEqual((len(s["rounds"]), len(s["older"]), s["older"][-1]), (12, 44, "1000"))
        self.assertEqual(s["rounds"][0]["slot"], 55 % 50)

    def test_tote_runde_wird_abgebrochen(self):
        s = State(self.root, U, T, ["x", "y"], False)
        s.finished(result("x", "pass", a="PASS"), self.root)
        s.round["id"] = "0"
        s.publish(True)
        for f in (self.root / "rounds").glob("2*.json"):
            f.unlink()
        old = State(self.root, U, T, ["x"], False).old[0]
        self.assertEqual((old["state"], list(old["targets"])), ("aborted", ["x"]))


    def test_abbruch_mit_laufendem_target(self):
        s = State(self.root, U, T, ["x", "y"], False)
        s.running("x", "build", self.root)
        s.finish("aborted")
        r = json.loads((self.root / "status.json").read_text())["rounds"][0]
        self.assertEqual((r["state"], r["targets"]), ("aborted", {}))

    def test_zahl_der_aktiven_tests(self):
        from ci_state import RUNNER_LIST
        f = self.root / "src" / RUNNER_LIST
        f.parent.mkdir(parents=True)
        f.write_text("0 a a x ./a\n0 b b x ./b\n")
        (self.root / "src/log.txt").write_text("RUN a\r\nPASS a\r\nRUN b\r\n")
        s = State(self.root, U, T, ["x"], False)
        s.running("x", "qemu", self.root)
        s.publish(True)
        e = s.round["targets"]["x"]
        self.assertEqual((e["done"], e["total"], e["test"]), (1, 2, "b"))

    def test_fortschritt(self):
        from ci_state import progress
        p = progress("PASS a\nFAIL b\nSKIP c\n\tSKIP innen: x\nRUN tst-d\n")
        self.assertEqual(p, {"test": "tst-d", "done": 3, "fails": ["b"]})


if __name__ == "__main__":
    unittest.main()
