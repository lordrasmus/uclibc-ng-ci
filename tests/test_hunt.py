import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hunt


class HuntTest(unittest.TestCase):
    """Commits sind Zahlen; u ist ab bad_u kaputt, t ab bad_t."""

    def solve(self, good, bad, judge, base=None):
        seen, asked = {}, 0
        def commits(repo, a, b):
            a2 = a if base is None else base
            return None if a is None else (a2, list(range(a2 + 1, b + 1)))
        while True:
            r = hunt.plan(good, bad, seen, commits)
            if r[0] == "done":
                return r[1], asked
            self.assertNotIn(r[1], seen)
            seen[r[1]] = judge(*r[1])
            asked += 1
            self.assertLess(asked, 40)

    def test_jeder_commit_wird_gefunden(self):
        for culprit in range(1, 31):
            r, n = self.solve((0, 5), (30, 5), lambda u, t, nr: "bad" if u >= culprit else "good")
            self.assertEqual((r["kind"], r["repo"], r["sha"], r["text"]), ("commit", "uclibc-ng", culprit, ""))
            self.assertLessEqual(n, 1 + 5 + 2)

    def test_beide_repos_geaendert(self):
        r, _ = self.solve((0, 0), (9, 9), lambda u, t, nr: "bad" if u >= 7 else "good")
        self.assertEqual((r["repo"], r["sha"]), ("uclibc-ng", 7))
        r, _ = self.solve((0, 0), (9, 9), lambda u, t, nr: "bad" if t >= 4 else "good")
        self.assertEqual((r["repo"], r["sha"]), ("uclibc-ng-test", 4))
        # Neuer Test (ab t=3) deckt einen Fehler auf, den es ab u=5 gibt
        r, _ = self.solve((0, 0), (9, 9), lambda u, t, nr: "bad" if t >= 3 and u >= 5 else "good")
        self.assertEqual((r["repo"], r["sha"]), ("uclibc-ng-test", 3))
        self.assertIn("nur zusammen", r["text"])

    def test_gemischter_stand_baut_nicht(self):
        # uClibc neu mit alter Testsuite geht nicht, andersherum schon
        j = lambda u, t, nr: "skip" if u >= 3 and t < 3 else "bad" if u >= 6 else "good"
        r, _ = self.solve((0, 0), (9, 9), j)
        self.assertEqual((r["repo"], r["sha"]), ("uclibc-ng", 6))

    def test_nicht_baubare_commits(self):
        j = lambda u, t, nr: "skip" if u in (4, 5) else "bad" if u >= 8 else "good"
        r, _ = self.solve((0, 0), (10, 0), j)
        self.assertEqual(r["sha"], 8)
        r, _ = self.solve((0, 0), (10, 0), lambda u, t, nr: "skip" if 3 < u < 9 else "bad" if u >= 5 else "good")
        self.assertEqual((r["kind"], r["suspects"]), ("unknown", [4, 5, 6, 7, 8, 9]))

    def test_umgebung_wackler_und_umgeschriebene_historie(self):
        self.assertEqual(self.solve((0, 0), (5, 0), lambda *a: "bad")[0]["kind"], "env")
        self.assertEqual(self.solve((3, 3), (3, 3), lambda *a: "good")[0]["kind"], "flaky")
        r, _ = self.solve((0, 0), (5, 0), lambda u, t, nr: "good" if nr else "bad" if u >= 3 else "good")
        self.assertEqual(r["kind"], "flaky")
        # Fehler lässt sich gar nicht nachstellen: keinen Commit beschuldigen
        self.assertEqual(self.solve((0, 0), (5, 0), lambda *a: "good")[0]["kind"], "flaky")
        r, _ = self.solve((50, 0), (9, 0), lambda u, t, nr: "good" if u == 50 or u < 4 else "bad", base=6)
        self.assertEqual(r["kind"], "unknown")
        r, _ = self.solve((50, 0), (9, 0), lambda u, t, nr: "good" if u == 50 or u < 8 else "bad", base=6)
        self.assertEqual(r["sha"], 8)


if __name__ == "__main__":
    unittest.main()
