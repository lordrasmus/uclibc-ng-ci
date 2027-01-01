import contextlib
import fcntl
import signal
import io
import json
import os
import subprocess
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from ci_state import Web
from scheduler import Config, Scheduler
import worker as worker_mod
from worker import Worker, holder

TARGETS = {t: {"arch": t.split("-")[0], "qemu_cmd": "qemu -smp 2"} for t in
           ("arm-1", "arm-2", "mips-1", "mips-2", "sh-1", "xtensa-1", "riscv32-1")}


def git(d, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x", "GIT_COMMITTER_NAME": "x",
           "GIT_COMMITTER_EMAIL": "x@x", "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(["git", "-C", str(d), *args], check=True, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.strip()


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.rules = {}
        self.files = [{}, {}]
        for repo in ("uclibc-ng", "uclibc-ng-test"):
            src = self.base / "src" / repo
            src.mkdir(parents=True)
            git(src, "init", "-q", "-b", "master")
            self.push(repo, "Anfang", {})
            git(self.base, "clone", "-q", str(src), str(self.base / repo))
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.s = self.service()
        self.known, self.ws = {"w": {"reference": True}}, []
        self.w = self.worker("w")
        self.addCleanup(lambda: [j.proc.kill() or j.proc.wait() for w in self.ws
                                 for j in w.jobs.values() if j.proc])

    def service(self, **kw):
        cfg = Config(**{"base": self.base, "poll": 0, "attempt_delay": 0, "elsewhere": 0, **kw})
        s = Scheduler(cfg, Web(self.base / "state"), TARGETS, ["arm-1", "mips-1"], workers=lambda: self.known)
        self.addCleanup(s.db.close)
        s.fetch_trees = self.trees
        return s

    def worker(self, name, **kw):
        test = self

        class Api:
            """Ohne Netz: fragt den Scheduler direkt."""
            down = False

            def sync(self, report):
                if self.down:
                    raise OSError("weg")
                return json.loads(json.dumps(test.s.sync(name, json.loads(json.dumps(report)))))

            def trees(self, n):
                return test.s.tree_file(n).read_bytes()

            def log(self, *args):
                return 200

            def file(self, key, n, path):
                d = test.s.wanted.get((key, n))
                if d and d["worker"] == name:
                    test.files_seen.append((name, n, path.read_text()))
                    test.s.file_arrived(key, n)
        self.files_seen = getattr(self, "files_seen", [])
        base = self.base / name
        base.mkdir(exist_ok=True)
        for repo in ("uclibc-ng", "uclibc-ng-test"):
            if not (base / repo).exists():
                git(self.base, "clone", "-q", str(self.base / "src" / repo), str(base / repo))
        w = Worker(worker_mod.Config(**{"base": base, "start_grace": 1, "rest": 0, "min_free": 0, "max_load": 1e9,
                   "run_target": [sys.executable, str(HERE / "fake_run_target")], **kw}), Api())
        self.ws.append(w)
        return w

    def tick(self):
        self.s.tick()
        for w in self.ws:
            with contextlib.suppress(OSError):
                w.sync()
            while w.upload():
                pass

    def trees(self):
        f = self.base / "state/trees" / f"t{abs(hash(json.dumps(self.files)))}.json"
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps({"toolchains": ["h", self.files[0]],
                                 "uclibc-ng-qemu-imgs": ["h", self.files[1]]}))
        return f.name

    def push(self, repo, subject, rules, path="datei"):
        d = self.base / "src" / repo
        (d / "rules.json").write_text(json.dumps(rules))
        f = d / path
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a") as o:
            o.write(subject + "\n")
        git(d, "add", "-A")
        git(d, "commit", "-q", "-m", subject)
        return git(d, "rev-parse", "HEAD")

    def order(self, **cmd):
        with self.s.db:
            self.s.db.execute("INSERT INTO commands (cmd) VALUES (?)", (json.dumps(cmd),))

    def until(self, cond, limit=40):
        end = time.time() + limit
        while not cond():
            self.tick()
            time.sleep(0.03)
            if time.time() > end:
                self.fail("dauert zu lange: " + json.dumps(list(self.s.rounds.values())[-1], indent=1))

    def settle(self, n):
        """Bis Runde n fertig ist und keine Suche mehr läuft."""
        def done():
            rs = list(self.s.rounds.values())
            return len(rs) >= n and rs[n - 1]["state"] not in ("running",) and \
                all(h["state"] == "done" for r in rs for h in r["hunts"])
        self.until(done)
        return list(self.s.rounds.values())[n - 1]

    def test_zwei_stufen_und_kein_lauf_ohne_grund(self):
        r = self.settle(1)
        self.assertEqual((r["state"], r["stage"], r["stage1"]), ("done", 2, ["arm-1", "mips-1"]))
        self.assertEqual({t: e["status"] for t, e in r["targets"].items()}, dict.fromkeys(TARGETS, "pass"))
        ids = [j["target"] for j in self.s.jobs("done")]
        self.assertEqual((sorted(ids[:2]), len(ids)), (["arm-1", "mips-1"], len(TARGETS)))
        self.push("uclibc-ng", "nur CI", {}, ".github/workflows/x.yml")
        for _ in range(5):
            self.tick()
        self.assertEqual(len(self.s.rounds), 1)
        r = self.push("uclibc-ng", "sh", {}, "ldso/ldso/sh/x.c") and self.settle(2)
        self.assertEqual(r["stage1"], ["arm-1", "mips-1", "sh-1"])

    def test_neues_rot_findet_den_commit(self):
        self.settle(1)
        self.push("uclibc-ng", "harmlos", {})
        self.push("uclibc-ng-test", "auch harmlos", {})
        bad = self.push("uclibc-ng", "kaputt", {"*": {"fails": ["b"]}})
        self.push("uclibc-ng", "danach", {"*": {"fails": ["b"]}})
        r = self.settle(2)
        self.assertEqual((r["state"], r["stage"], len(r["hunts"])), ("done", 2, 1))
        h = r["hunts"][0]
        self.assertEqual(([(x["sha"], x["subject"], x["names"]) for x in h["results"]], sorted(h["targets"])),
                         ([(bad, "kaputt", ["b"])], sorted(TARGETS)))
        # Nächster Push, genauso rot: nicht mehr neu, keine neue Suche
        self.push("uclibc-ng", "weiter", {"*": {"fails": ["b"]}})
        r = self.settle(3)
        self.assertEqual((r["state"], r["stage"]), ("done", 2))
        self.assertEqual(r["targets"]["arm-1"]["new"], [])
        self.assertEqual(r["hunts"], [])

    def test_rotes_kommt_mit_in_stufe_1(self):
        self.settle(1)
        self.push("uclibc-ng", "kaputt", {"xtensa-1": {"fails": ["b"]}})
        r = self.settle(2)
        self.assertEqual((r["state"], r["stage"], r["stage1"]), ("done", 2, ["arm-1", "mips-1"]))
        # noch nicht behoben: in Stufe 1 dabei
        self.push("uclibc-ng", "Versuch", {"xtensa-1": {"fails": ["b"]}})
        r = self.settle(3)
        self.assertEqual((r["state"], r["stage1"]), ("done", ["arm-1", "mips-1", "xtensa-1"]))
        self.push("uclibc-ng", "Fix", {})
        r = self.settle(4)
        self.assertIn("xtensa-1", r["stage1"])
        self.assertTrue(r["targets"]["xtensa-1"]["fixed"])
        self.push("uclibc-ng", "weiter", {})
        self.assertNotIn("xtensa-1", self.settle(5)["stage1"])

    def test_wackler_zaehlt_nicht_als_rot(self):
        self.settle(1)
        self.push("uclibc-ng", "wackelt", {"arm-1": {"fails": ["b"], "once": True}})
        r = self.settle(2)
        self.assertEqual((r["state"], r["stage"], r["hunts"]), ("done", 2, []))
        e = r["targets"]["arm-1"]
        self.assertEqual((e["status"], e["flaky"], e["fails"]), ("pass", ["b"], []))
        # Beim nächsten Mal wieder: dann ist es kein Zufall mehr
        self.push("uclibc-ng", "weiter", {"arm-1": {"fails": ["b"], "once": True}})
        r = self.settle(3)
        e = r["targets"]["arm-1"]
        self.assertEqual((e["status"], e["full_only"], r["hunts"]), ("tests", ["b"], []))

    def test_bau_kaputt_und_repariert(self):
        self.settle(1)
        bad = self.push("uclibc-ng", "baut nicht", {"mips-1": {"status": "build"}})
        r = self.settle(2)
        self.assertEqual(r["hunts"][0]["results"][0]["sha"], bad)
        self.push("uclibc-ng", "baut wieder", {})
        self.assertTrue(self.settle(3)["targets"]["mips-1"]["fixed"])

    def test_neuer_push_loest_ab(self):
        self.settle(1)
        self.push("uclibc-ng", "langsam", {"*": {"sleep": 0.3}})
        self.until(lambda: list(self.s.rounds.values())[-1]["stage"] == 2 and len(self.s.rounds) == 2)
        self.known["w"]["limits"] = {"max_cpus": 2}                 # ab jetzt immer nur eines
        self.push("uclibc-ng", "schnell", {})
        r = self.settle(3)
        old = list(self.s.rounds.values())[1]
        self.assertEqual((old["state"], r["state"]), ("superseded", "done"))
        self.assertLess(len(old["targets"]), len(TARGETS))
        # Ist lange keine volle Runde fertig geworden, läuft die alte zu Ende
        self.push("uclibc-ng", "langsam2", {"*": {"sleep": 0.1}})
        self.until(lambda: len(self.s.rounds) == 4 and list(self.s.rounds.values())[3]["stage"] == 2)
        self.s.set_meta("last_full", 0)
        self.push("uclibc-ng", "dazwischen", {})
        self.settle(5)
        self.assertEqual(self.settle(4)["state"], "done")

    def test_neustart_und_infrastruktur(self):
        self.push("uclibc-ng", "langsam", {"arm-1": {"sleep": 1}, "mips-1": {"die": True}})
        self.until(lambda: any(j.spec["target"] == "arm-1" and holder(j.out) for j in self.w.jobs.values()))
        # Beide Seiten zugleich neu, der Lauf geht weiter
        first, self.s, self.ws[:] = self.w, self.service(), []
        self.w = self.worker("w")
        self.assertIn("arm-1", [j.spec["target"] for j in self.w.jobs.values()])
        r = self.settle(1)
        [j.proc.wait() for j in first.jobs.values() if j.proc]
        arm = [j for j in self.s.jobs("done") if j["target"] == "arm-1"]
        self.assertEqual([j["attempt"] for j in arm], [0])
        self.assertEqual((r["targets"]["arm-1"]["status"], r["targets"]["mips-1"]["status"]), ("pass", "infra"))
        self.assertEqual([j["attempt"] for j in self.s.jobs("done") if j["target"] == "mips-1"], [2])
        self.assertEqual(r["state"], "done")

    def test_worker_faellt_aus(self):
        self.settle(1)          # erst danach sind die Targets gemessen und dürfen zu x
        self.known["x"] = {}
        x = self.worker("x")
        self.push("uclibc-ng", "langsam", {"*": {"sleep": 0.5}})
        self.until(lambda: self.s.jobs("running", worker="x") and self.s.jobs("running", worker="w"))
        x.api.down, self.s.cfg.lost_after = True, 1
        r = self.settle(2)
        self.assertEqual({e["status"] for e in r["targets"].values()}, {"pass"})
        self.assertTrue(any(j["attempt"] for j in self.s.jobs("done")))
        # Er kommt wieder und erfährt, dass seine alten Läufe niemand mehr will
        x.api.down, self.s.cfg.lost_after = False, 300
        self.until(lambda: not x.jobs)

    def test_antwort_geht_verloren(self):
        real, n = self.w.api.sync, []

        def flaky(report):
            answer = real(report)
            n.append(1)
            if len(n) % 2:
                raise OSError("Antwort weg")
            return answer
        self.w.api.sync = flaky
        r = self.settle(1)
        self.assertEqual({e["status"] for e in r["targets"].values()}, {"pass"})
        self.assertEqual([j["attempt"] for j in self.s.jobs("done")], [0] * len(TARGETS))

    def test_neues_rot_nur_auf_dem_referenzrechner(self):
        self.settle(1)
        self.known["x"] = {}
        self.worker("x")
        self.push("uclibc-ng", "kaputt", {"*": {"fails": ["b"]}})
        self.settle(2)
        self.assertEqual({j["worker"] for j in self.s.jobs("done") if j["kind"] != "round"}, {"w"})
        self.assertEqual({j["worker"] for j in self.s.jobs("done")}, {"w", "x"})

    def test_taegliche_sicherung(self):
        d = self.base / "state/backup"
        d.mkdir(parents=True)
        for i in range(8):
            (d / f"ci-2020010{i}.db").touch()
        self.settle(1)
        have = sorted(p.name for p in d.iterdir())
        self.assertEqual((len(have), have[0]), (7, "ci-20200102.db"))
        db = sqlite3.connect(d / have[-1])
        self.addCleanup(db.close)
        db.execute("SELECT COUNT(*) FROM jobs").fetchone()

    def test_prioritaet(self):
        self.known["w"]["priority"] = 10
        self.known["x"] = {}
        x = self.worker("x")
        # Alles passt auf den schnellen: der andere bekommt nichts
        self.settle(1)
        self.assertEqual({j["worker"] for j in self.s.jobs("done")}, {"w"})
        # Er ist voll: der andere hilft
        self.known["w"]["limits"] = {"max_building": 1, "max_running": 1}
        self.push("uclibc-ng", "langsam", {"*": {"sleep": 0.3}})
        self.settle(2)
        self.assertEqual({j["worker"] for j in self.s.jobs("done")}, {"w", "x"})
        # Er ist weg: der andere macht alles
        self.w.api.down, self.s.cfg.lost_after = True, 0.5
        self.push("uclibc-ng", "allein", {})
        r = self.settle(3)
        self.assertEqual({e["worker"] for e in r["targets"].values()}, {"x"})

    def test_dateien(self):
        self.push("uclibc-ng", "x", {"*": {"packs": True}})
        self.settle(1)
        self.until(lambda: not self.w.jobs)
        names = [n for _, n, _ in self.files_seen]
        self.assertEqual((len(names), names.count("devel_pack_arm-1.tar"), names.count("kernel-arm-1.img.xz")),
                         (2 * len(TARGETS), 1, 1))
        self.assertEqual(self.s.wanted, {})
        # Nur das Test-Repo neu: das große Paket bleibt, das Rootfs kommt neu
        self.push("uclibc-ng-test", "y", {})
        self.settle(2)
        self.until(lambda: not self.w.jobs)
        new = [n for _, n, _ in self.files_seen][len(names):]
        self.assertEqual({n.split("-")[0] for n in new}, {"kernel"})
        self.assertFalse(list((self.base / "w/work").glob("*/packs")))

    def test_von_hand_und_abbruch(self):
        self.settle(1)
        self.order(what="run", uclibc="vertippt", test="master", targets=["sh-1"])
        self.order(what="run", uclibc="master", test="master", targets=["sh-1"])
        r = self.settle(2)
        self.assertEqual((list(r["targets"]), r["manual"], r["state"]), (["sh-1"], True, "done"))
        self.push("uclibc-ng", "langsam", {"*": {"sleep": 30}})
        self.until(lambda: len(self.s.jobs("running")) == 2 and len(self.s.rounds) == 3)
        self.order(what="abort", round=list(self.s.rounds)[-1])
        self.until(lambda: not self.s.jobs("running") and not self.w.jobs)
        self.assertEqual(self.settle(3)["state"], "aborted")
        for _ in range(5):
            self.tick()
        self.assertEqual(len(self.s.rounds), 3)

    def test_umgeschriebene_historie(self):
        self.push("uclibc-ng", "eins", {})
        self.settle(1)
        d = self.base / "src/uclibc-ng"
        git(d, "commit", "-q", "--amend", "-m", "eins, neu formuliert")
        bad = self.push("uclibc-ng", "kaputt", {"arm-1": {"fails": ["b"]}})
        self.push("uclibc-ng", "danach", {"arm-1": {"fails": ["b"]}})
        self.assertEqual(self.settle(2)["hunts"][0]["results"][0]["sha"], bad)


    def test_zwei_fehler_zwei_commits(self):
        self.settle(1)
        x = self.push("uclibc-ng", "macht a kaputt", {"*": {"fails": ["a"]}})
        self.push("uclibc-ng", "harmlos", {"*": {"fails": ["a"]}})
        y = self.push("uclibc-ng", "macht b kaputt", {"*": {"fails": ["a", "b"]}})
        r = self.settle(2)
        self.assertEqual(len(r["hunts"]), 1)
        self.assertEqual({(z["sha"], *z["names"]) for z in r["hunts"][0]["results"]}, {(x, "a"), (y, "b")})

    def test_neuer_test(self):
        self.push("uclibc-ng", "Fehler, den noch kein Test sieht", {"*": {"tests": ["a"], "fails": ["b"]}})
        self.settle(1)
        self.push("uclibc-ng-test", "harmlos", {})
        t = self.push("uclibc-ng-test", "neuer Test b", {"*": {"tests": ["a", "b"]}})
        res = self.settle(2)["hunts"][0]["results"][0]
        self.assertEqual((res["repo"], res["sha"], res.get("new_test")), ("uclibc-ng-test", t, True))

    def test_merge(self):
        self.settle(1)
        d = self.base / "src/uclibc-ng"
        git(d, "checkout", "-q", "-b", "upstream")
        self.push("uclibc-ng", "upstream gut", {}, "u")
        bad = self.push("uclibc-ng", "upstream kaputt", {"arm-1": {"fails": ["b"]}}, "u")
        self.push("uclibc-ng", "upstream danach", {"arm-1": {"fails": ["b"]}}, "u")
        git(d, "checkout", "-q", "master")
        git(d, "merge", "-q", "--no-ff", "-m", "Merge upstream", "upstream")
        self.assertEqual(self.settle(2)["hunts"][0]["results"][0]["sha"], bad)

    def test_suite_bricht_ab_und_zeigt_dann_echte_fehler(self):
        self.settle(1)
        self.push("uclibc-ng", "beides", {"arm-1": {"suite_once": True, "fails": ["b"]}})
        r = self.settle(2)
        e = r["targets"]["arm-1"]
        self.assertEqual((e["status"], e["fails"], e["flaky"]), ("tests", ["b"], ["suite"]))
        self.assertEqual(r["hunts"][0]["names"], ["b"])
        self.push("uclibc-ng", "nur Abbruch", {"arm-1": {"suite_once": True}})
        e = self.settle(3)["targets"]["arm-1"]
        self.assertEqual((e["status"], e["flaky"]), ("pass", ["suite"]))

    def test_viele_pushes_lassen_eine_volle_runde_durch(self):
        self.s.set_meta("last_full", 0)
        self.known["w"]["limits"] = {"max_cpus": 4}
        n = 0
        while not any(r["state"] == "done" for r in self.s.rounds.values()):
            n += 1
            self.assertLess(n, 40)
            self.push("uclibc-ng", f"Push {n}", {"*": {"sleep": 0.02}})
            self.until(lambda: len(self.s.rounds) == n)
        self.assertEqual(list(self.s.rounds.values())[0]["state"], "done")

    def test_abgeloeste_runde_wiederholt_nicht_und_verfaelscht_nichts(self):
        self.settle(1)
        self.push("uclibc-ng", "kaputt und langsam", {"*": {"sleep": 0.5, "fails": ["b"]}})
        self.until(lambda: len(self.s.rounds) == 2 and len(self.s.jobs("running")) == 2)
        bad = git(self.base / "src/uclibc-ng", "rev-parse", "HEAD")
        self.push("uclibc-ng", "danach", {"*": {"fails": ["b"]}})
        r = self.settle(3)
        old = list(self.s.rounds.values())[1]
        self.until(lambda: old["state"] != "running")
        self.assertEqual((old["state"], old["hunts"]), ("superseded", []))
        self.assertTrue(all(e["unchecked"] for e in old["targets"].values()))
        self.assertEqual(r["targets"]["arm-1"]["new"], ["b"])
        self.assertEqual(r["hunts"][0]["results"][0]["sha"], bad)

    def test_haenger(self):
        self.s.cfg.max_runtime, self.s.cfg.attempts = 0.5, 1
        self.push("uclibc-ng", "hängt", {"arm-1": {"sleep": 60}})
        e = self.settle(1)["targets"]["arm-1"]
        self.assertEqual((e["status"], e["reason"]), ("infra", "hing und wurde abgebrochen"))

    def test_sperre_ohne_pid(self):
        self.assertIsNone(holder(self.base))
        with open(self.base / ".lock", "w") as f:
            self.assertIsNone(holder(self.base))
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(holder(self.base), 0)      # lebt, auch ohne PID
            f.write("12")
            f.flush()
            self.assertEqual(holder(self.base), 12)

    def test_langsamer_bekommt_nur_kurze(self):
        self.settle(1)
        arm, mips = "arm-1", "mips-1"
        for r in self.s.rounds.values():
            r["targets"][arm]["seconds"], r["targets"][mips]["seconds"] = 100, 900
        self.s.meta("paused") or self.s.set_meta("paused", True)
        self.push("uclibc-ng", "noch einer", {})
        self.known["w"]["priority"], self.known["x"] = 10, {"max_length": 1}
        self.until(lambda: len(self.s.jobs("queued")) >= 2)
        now = time.time()
        self.s.workers = {"w": {"seen": now, "room": 0}, "x": {"seen": now, "room": 5}}
        got = {j["target"] for j in self.s.free("x")}
        self.assertIn(arm, got)
        self.assertNotIn(mips, got)
        # Maßstab ist w, andere zählen nur ohne einen Lauf von dort
        r["targets"][mips].update(worker="x", seconds=100)
        self.assertEqual(self.s.length(mips), 3)        # von w gibt es keine Zeit
        self.known["x"] = {}
        self.assertEqual({j["target"] for j in self.s.free("x")} & {arm, mips}, {arm})
        self.known["x"] = {"max_length": 1}
        r["targets"][mips].update(worker="w", seconds=900)
        self.assertEqual(self.s.length(mips), 2)
        self.s.workers["w"]["seen"] = 0         # nur noch der langsame da: er macht alles
        self.assertIn(mips, {j["target"] for j in self.s.free("x")})

    def test_nach_dem_start_erst_alle_abwarten(self):
        self.known["weg"] = {"priority": 99}
        self.s.cfg.warmup, self.s.begin = 60, time.time()
        for _ in range(3):
            self.tick()
        self.assertEqual(self.s.jobs("running"), [])
        self.assertTrue(self.s.jobs("queued"))
        self.s.begin -= 60
        self.settle(1)

    def test_mehrere_starts_je_meldung(self):
        self.until(lambda: self.s.jobs("queued"))
        for n in 1, 3:
            self.known["w"]["starts"] = n
            self.s.tick()
            had = len(self.s.jobs("running"))
            left = len(self.s.jobs("queued"))
            self.w.sync()
            self.assertEqual(len(self.s.jobs("running", worker="w")) - had, min(n, left))

    def test_grenzen_vom_scheduler(self):
        w = self.worker("neu", max_running=3)
        for given, want in (({"max_running": 7, "base": 1, "max_load": "x"}, 7), ({}, 3)):
            self.known["neu"] = {"limits": given}
            w.sync()
            self.assertEqual(w.cfg.max_running, want)
            self.assertEqual((w.cfg.base, w.cfg.max_load), (self.base / "neu", 1e9))

    def test_sigkill_nimmt_die_kinder_mit(self):
        p = subprocess.Popen(["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True)
        kid = int(p.stdout.readline())
        j = worker_mod.Job(self.base, {})
        j.proc = p
        j.kill(signal.SIGKILL)
        p.wait()
        p.stdout.close()
        def gone():
            try:
                return ") Z " in Path(f"/proc/{kid}/stat").read_text()
            except (FileNotFoundError, ProcessLookupError):     # weg, auch mitten im Lesen
                return True
        self.until(gone)

    def test_force_push_laesst_letzten_stand_verschwinden(self):
        self.settle(1)
        r = list(self.s.rounds.values())[0]
        r["uclibc"]["sha"] = "0" * 40
        self.push("uclibc-ng", "neu", {})
        self.assertEqual(self.settle(2)["state"], "done")

    def test_cache_aufraeumen(self):
        c = self.base / "w/cache"
        files = [c / "toolchains/0123456789ab/a.tar", c / "imgs/0123456789ab/qemu-bin/q.xz",
                 c / "kernel/linux-1.tar.xz", c / "toolchains/ba9876543210/neu.tar"]
        for f in files:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
            if f != files[3]:
                os.utime(f, (1, 1))
        self.w.clean()
        self.assertEqual([f.exists() for f in files], [False, False, True, True])

    def test_platte_voll(self):
        self.w.cfg.min_free = 1 << 60
        self.push("uclibc-ng", "x", {})
        self.until(lambda: "GB frei" in (self.s.worker_error(1) or ""))
        self.assertEqual(self.s.jobs("running"), [])
        self.w.cfg.min_free = 0
        self.settle(1)

    def test_aufraeumen_work_und_speicher(self):
        for n in range(1, 4):
            self.push("uclibc-ng", f"P{n}", {})
            self.settle(n)
        old, new = self.base / "w/work/alt", self.base / "w/work/neu"
        for d in (old, new):
            d.mkdir()
        os.utime(old, (1, 1))
        self.s.web.changed.clear()
        self.s.last_clean = 0
        self.w.clean()
        with mock.patch("scheduler.MAX_ROUNDS", 2):
            self.s.clean()
        self.assertEqual((old.exists(), new.exists(), len(self.s.rounds)), (False, True, 2))

    def test_teilrunde(self):
        targets = {t: dict(c, toolchain="tc-" + c["arch"], qemu_kernel=c["arch"] + ".img")
                   for t, c in TARGETS.items()}
        archs = {c["arch"] for c in targets.values()}
        self.files = [{f"tc-{a}.tar.xz": "1" for a in archs}, {f"{a}.img": "1" for a in archs}]
        self.s.targets = targets
        self.s.cfg.poll_inputs = 0
        self.settle(1)
        full = self.s.meta("last_full")
        tick = lambda n=8: [self.tick() for _ in range(n)]
        tick()
        self.assertEqual(len(self.s.rounds), 1)         # nichts geändert
        self.files[0]["tc-arm.tar.xz"] = "2"
        self.files[1]["sh.img"] = "2"
        self.settle(2)
        r = list(self.s.rounds.values())[1]
        self.assertEqual(r["partial"], {"arm-1": ["toolchain"], "arm-2": ["toolchain"], "sh-1": ["kernel"]})
        self.assertEqual((set(r["targets"]), r["state"], r["stage"]), (set(r["partial"]), "done", 1))
        self.assertEqual(self.s.meta("last_full"), full)
        # Config schon da, Toolchain noch nicht: warten
        self.s.targets["mips-1"] = dict(targets["mips-1"], toolchain="neu")
        tick()
        self.assertEqual(len(self.s.rounds), 2)
        self.files[0]["neu.tar.xz"] = "9"
        self.settle(3)
        self.assertEqual(list(self.s.rounds.values())[2]["partial"], {"mips-1": ["config", "toolchain"]})
        tick()
        self.assertEqual(len(self.s.rounds), 3)
        keys = [self.s.meta("inputs:" + i) for i in self.s.rounds]
        self.assertNotEqual(keys[0]["arm-1"], keys[1]["arm-1"])
        self.assertEqual(keys[0]["xtensa-1"], keys[1]["xtensa-1"])

    def test_push_loest_teilrunde_ab(self):
        self.push("uclibc-ng", "langsam", {"arm-1": {"sleep": 0.5}})
        self.settle(1)
        with self.s.db:
            r = self.s.new_round(*self.s.meta("seen"), trees=self.trees(), why={"arm-1": ["config"]})
            self.s.set_meta("last_full", 0)         # überfällig, schützt aber keine Teilrunde
        self.until(lambda: self.s.jobs("running"))
        self.push("uclibc-ng", "neu", {})
        self.settle(3)
        rs = list(self.s.rounds.values())
        self.assertTrue(r["superseded"])
        self.assertEqual((rs[2]["state"], set(rs[2]["targets"])), ("done", set(TARGETS)))

    def test_stufe_2_wartet_nicht_auf_lange_laeufe(self):
        self.push("uclibc-ng", "x", {"arm-1": {"sleep": 2}})
        self.until(lambda: self.s.rounds and list(self.s.rounds.values())[0]["stage"] == 2)
        r = list(self.s.rounds.values())[0]
        self.assertEqual(r["targets"]["arm-1"]["status"], "running")
        self.settle(1)
        self.assertEqual((r["state"], set(r["targets"])), ("done", set(TARGETS)))

    def test_webhook(self):
        class Fake:
            repos = set()

            def take(self):
                r, self.repos = self.repos, set()
                return r
        self.settle(1)
        self.s.pushes = p = Fake()
        self.s.cfg.poll, self.s.cfg.poll_pushed = 200, 0
        self.push("uclibc-ng", "x", {})
        [self.tick() for _ in range(5)]
        self.assertEqual(len(self.s.rounds), 1)     # noch nicht gemeldet
        self.assertEqual(self.s.poll_gap(), 300)
        p.repos = {"uclibc-ng"}
        self.settle(2)
        self.s.hot.clear()
        self.assertEqual(self.s.poll_gap(), 300)

    def test_uhr_springt_zurueck(self):
        self.settle(1)
        with mock.patch("scheduler.time.gmtime", lambda t: time.localtime(t - 86400 * 3)):
            self.s.new_round(*self.s.meta("seen"), trees=self.s.fetch_trees())
        ids = list(self.s.rounds)
        self.assertEqual(ids, sorted(ids))

if __name__ == "__main__":
    unittest.main()
