import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ci_state import RUNNER_LIST, Web, compare, entry_of, observe, progress


def result(status, **tests):
    r = {"status": status, "total_seconds": 5, "reason": None}
    if tests:
        r["tests"] = {k: [v, ""] for k, v in tests.items()}
        r["counts"] = {s: list(tests.values()).count(s) for s in ("PASS", "FAIL", "SKIP")}
    return r


class StateTest(unittest.TestCase):
    def setUp(self):
        self.old = []           # neueste zuerst

    def round(self, rid, res, target="x"):
        e = entry_of(res)
        compare(e, {"round": rid, "uclibc": "u", "test": "t"}, self.old, target)
        self.old.insert(0, {"id": rid, "uclibc": {"sha": "u"}, "test": {"sha": "t"}, "targets": {target: e}})
        return e

    def test_neu_rot_und_behoben(self):
        e = self.round("1a", result("tests", a="FAIL", b="PASS"))
        self.assertNotIn("new", e)                          # kein Vergleich möglich
        e = self.round("1b", result("tests", a="FAIL", b="FAIL"))
        self.assertEqual(e["new"], ["b"])
        e = self.round("1c", result("tests", a="FAIL", b="FAIL"))
        self.assertEqual(e["new"], [])
        # Infrastruktur sagt nichts aus und darf den Vergleich nicht verschieben
        self.round("1d", result("infra"))
        e = self.round("1e", result("pass", a="PASS", b="PASS"))
        self.assertTrue(e["fixed"])
        e = self.round("1f", result("build"))
        self.assertEqual(e["new"], ["build"])

    def test_rot_seit(self):
        self.round("1a", result("pass", a="PASS", b="PASS"))
        self.round("1b", result("tests", a="FAIL", b="PASS"))
        self.round("1c", result("build"))
        e = self.round("1d", result("tests", a="FAIL", b="FAIL"))
        # a ist seit 1b rot, der kaputte Bau dazwischen ändert daran nichts
        self.assertEqual(e["new"], ["b"])
        self.assertEqual([(g["round"], g["names"], g["good"]["round"]) for g in e["red_since"]],
                         [("1d", ["b"], "1b"), ("1b", ["a"], "1a")])
        e = self.round("1e", result("tests", a="FAIL"), "y")
        self.assertIsNone(e["red_since"][0]["good"])

    def test_eintrag(self):
        e = entry_of(dict(result("tests", a="FAIL", b="PASS"), active=3, devel_pack="kaputt"))
        self.assertEqual((e["counts"], e["fails"], e["total"], e["devel_pack"]), ([1, 1, 0], ["a"], 3, "kaputt"))
        self.assertNotIn("devel_pack", entry_of(dict(result("pass"), devel_pack="ok")))

    def test_viele_runden(self):
        with tempfile.TemporaryDirectory() as d:
            Web(Path(d)).publish([{"id": str(i)} for i in range(60, 0, -1)], {}, True)
            s = json.loads((Path(d) / "status.json").read_text())
            self.assertEqual((len(s["rounds"]), len(s["older"]), s["older"][-1]), (12, 48, "1"))
            # die zuletzt herausgefallenen liegen einzeln daneben
            self.assertTrue((Path(d) / f"round-{s['older'][0]}.json").exists())

    def test_zahl_der_aktiven_tests(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "src" / RUNNER_LIST
            f.parent.mkdir(parents=True)
            f.write_text("0 a a x ./a\n0 b b x ./b\n")
            (Path(d) / "src/log.txt").write_text("RUN a\r\nPASS a\r\nRUN b\r\n")
            e = {"phase": "qemu"}
            observe(e, Path(d))
            self.assertEqual((e["done"], e["total"], e["test"]), (1, 2, "b"))

    def test_fortschritt(self):
        p = progress("PASS a\nFAIL b\nSKIP c\n\tSKIP innen: x\nRUN tst-d\n")
        self.assertEqual(p, {"test": "tst-d", "done": 3, "fails": ["b"]})


if __name__ == "__main__":
    unittest.main()
