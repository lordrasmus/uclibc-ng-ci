"""Stand der Runden als JSON: für die Webseite (web/index.html) und für Skripte.

status.json:
  updated   Zeitpunkt der letzten Meldung (Unix-Zeit)
  rounds    neueste zuerst: id, state (running|done|aborted), started, finished,
            uclibc/test je {sha, subject}, targets {name: Eintrag}
  Eintrag   status: queued|running|pass|tests|suite|build|rootfs|infra
            phase/since (nur running), counts [pass, fail, skip], fails, reason,
            seconds, at (fertig um), log (Dateiname neben status.json, wächst
            während des Laufs)
            in qemu dazu test (läuft gerade), done und fails (bisher)
            total: Zahl der Tests, die für das Target aktiv sind
            red_since: bei Rot, seit wann: Liste aus {names: Tests oder [status],
                 round, uclibc, test: erste rote Runde, good: {round, uclibc,
                 test} letzte grüne davor, oder null, wenn keine bekannt ist}
            new: bei Rot, was gegenüber dem letzten Ergebnis neu ist
                 (Testnamen, oder [status]); [] = genauso rot wie vorher,
                 fehlt = kein Vergleich möglich
            fixed: true, wenn das letzte Ergebnis rot war und dieses grün ist
  older     ids der Runden, die nicht mehr in rounds stehen, neueste zuerst;
            jede liegt als round-<id>.json daneben
  load      Last des Rechners
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from logpump import LogPump, http_post

RED = ("tests", "suite", "build", "rootfs")
KEEP = 12         # Runden in status.json
LOG_SLOTS = 50    # Runden, deren Logs auf dem Server bleiben (web/index.html: LOGS)
RUNNER_LIST = "rootfs/usr/lib/uclibc-ng-test/test/uclibcng-testrunner.in"
INTERVAL = 10     # s zwischen zwei Meldungen an den Server


def write_json(path, data):
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
    part.rename(path)


def tail(path, size):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def active_tests(src):
    """Zahl der Tests im Rootfs: eine Zeile je Test, abgeschaltete fehlen."""
    try:
        return len((src / RUNNER_LIST).read_bytes().splitlines())
    except OSError:
        return None


def progress(log):
    """Aktueller Test, Zahl der fertigen und Namen der roten Tests bis hierher."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", log)
    done = re.findall(r"^(PASS|FAIL|SKIP) +(\S+)", text, re.M)
    run = re.findall(r"^RUN +(\S+)", text, re.M)
    return {"test": run[-1] if run else "", "done": len(done),
            "fails": [n for s, n in done if s == "FAIL"]}


def is_red(e):
    return e["status"] in RED


def compare(entry, here, old, target):
    """Trägt new, since und fixed ein. here beschreibt diese Runde, old sind
    die früheren Runden, neueste zuerst."""
    before = [(r, r["targets"][target]) for r in old if target in r["targets"]
              and (r["targets"][target]["status"] == "pass" or is_red(r["targets"][target]))]
    if not is_red(entry):
        if entry["status"] == "pass" and before and is_red(before[0][1]):
            entry["fixed"] = True
        return
    if entry["status"] == "tests":
        # Nur gegen vollständige Testläufe vergleichen: war dazwischen der Bau
        # kaputt, sind die alten Testfehler danach nicht neu.
        before = [b for b in before if b[1]["status"] in ("pass", "tests")]
        names = entry["fails"]
    else:
        names = [entry["status"]]
    if before:
        r, last = before[0]
        good = {"round": r["id"], "uclibc": r["uclibc"]["sha"], "test": r["test"]["sha"]}
        was = [] if last["status"] == "pass" else \
            last["fails"] if last["status"] == "tests" else [last["status"]]
        known = {n: s for s in last.get("red_since", []) for n in s["names"]}
        entry["new"] = [n for n in names if n not in was]
    else:
        good, was, known = None, [], {}
    groups = {}
    for n in names:
        if n in known:
            origin = {k: known[n][k] for k in ("round", "uclibc", "test", "good")}
        elif n in was:          # Runde von vor der Einführung von red_since
            origin = dict(good, good=None)
        else:
            origin = dict(here, good=good)
        groups.setdefault(origin["round"], dict(origin, names=[]))["names"].append(n)
    entry["red_since"] = sorted(groups.values(), key=lambda g: g["round"], reverse=True)


class State:
    def __init__(self, root, uclibc, test, targets, upload):
        self.root, self.upload, self.uploads = root, upload, []
        self.rounds = root / "rounds"
        self.rounds.mkdir(parents=True, exist_ok=True)
        # Ältere Runden dieses Repos; eine, die noch "running" sagt, ist tot,
        # denn der eine Runner führt immer nur eine aus.
        self.old = []
        for f in sorted(self.rounds.glob("*.json"), reverse=True):
            r = json.loads(f.read_text())
            if r["state"] == "running":
                self.close(r, "aborted")
                write_json(f, r)
            self.old.append(r)
        now = int(time.time())
        self.round = {"id": time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
                      "state": "running", "started": now, "uclibc": uclibc, "test": test,
                      # Logs heißen nach diesem Platz, so überschreiben sie auf dem
                      # Server die der Runde, die gerade aus der Liste fällt.
                      "slot": (self.old[0].get("slot", 0) + 1) % LOG_SLOTS if self.old else 0,
                      "targets": {t: {"status": "queued"} for t in targets}}
        self.last_publish = 0
        self.uploading = None
        self.outs = {}
        self.pump = None
        if upload:
            self.pump = LogPump(http_post(os.environ["UPLOAD_KEY"]))
            self.pump.thread.start()
        # Was ab jetzt nicht mehr in status.json steht, einzeln ablegen; die
        # letzten paar nochmal, falls ein Upload verloren ging.
        for r in self.old[KEEP - 1:KEEP + 2]:
            self.send(self.rounds / f"{r['id']}.json", f"round-{r['id']}.json")
        self.publish(True)

    @staticmethod
    def close(r, state):
        r["state"], r["finished"] = state, int(time.time())
        for t, e in list(r["targets"].items()):
            if e["status"] in ("queued", "running"):
                del r["targets"][t]

    def running(self, target, phase, out):
        self.outs[target] = out
        e = self.round["targets"][target]
        if e.get("phase") != phase:
            e = {"status": "running", "phase": phase, "since": e.get("since", int(time.time()))}
            self.round["targets"][target] = e
            # Erst ab dem ersten Schritt, vorher liegen dort noch alte Logs
            if self.pump and phase != "vorbereiten":
                e["log"] = self.log_name(target)
                self.pump.add(e["log"], out)

    def log_name(self, target):
        return f"{self.round['slot']:02d}-{target}.log"

    def observe(self):
        """Fortschritt der laufenden Targets."""
        for target, out in self.outs.items():
            e = self.round["targets"][target]
            if e["phase"] == "qemu":
                e.update(progress(tail(out / "src" / "log.txt", 1 << 20)))
                if "total" not in e:
                    total = active_tests(out / "src")
                    if total:
                        e["total"] = total

    def finished(self, result, out):
        self.outs.pop(result["target"], None)
        e = {"status": result["status"], "seconds": result["total_seconds"],
             "at": int(time.time())}
        if result["reason"]:
            e["reason"] = result["reason"]
        if result.get("active"):
            e["total"] = result["active"]
        if "counts" in result:
            e["counts"] = [result["counts"][k] for k in ("PASS", "FAIL", "SKIP")]
            e["fails"] = [n for n, t in result["tests"].items() if t[0] == "FAIL"]
        r = self.round
        compare(e, {"round": r["id"], "uclibc": r["uclibc"]["sha"], "test": r["test"]["sha"]},
                self.old, result["target"])
        if self.pump and (out / "infos.log").exists():
            e["log"] = self.log_name(result["target"])
            self.pump.add(e["log"], out)
            self.pump.done(e["log"])
        self.round["targets"][result["target"]] = e
        self.publish()

    def finish(self, state):
        self.outs.clear()       # bei Abbruch sind noch welche darin
        self.close(self.round, state)
        self.publish(True)
        if self.pump:
            self.pump.finish()
        for p in self.uploads:
            try:
                p.wait(120)
            except subprocess.TimeoutExpired:
                p.kill()

    def publish(self, now=False):
        """Schreibt den Stand; auf den Server höchstens alle INTERVAL s."""
        if not now and time.monotonic() - self.last_publish < INTERVAL:
            return
        self.last_publish = time.monotonic()
        self.observe()
        write_json(self.rounds / f"{self.round['id']}.json", self.round)
        status = self.root / "status.json"
        write_json(status, {"updated": int(time.time()), "load": round(os.getloadavg()[0]),
                            "rounds": [self.round] + self.old[:KEEP - 1],
                            "older": [r["id"] for r in self.old[KEEP - 1:]]})
        # Nie zwei zugleich: ein verspäteter Versuch würde den neueren Stand
        # auf dem Server überschreiben.
        if self.uploading and self.uploading.poll() is None:
            if not now:
                return
            self.uploading.wait()
        self.uploading = self.send(status, "status.json")

    def send(self, path, name):
        if not self.upload:
            return None
        self.uploads = [p for p in self.uploads if p.poll() is None]
        with open(self.root / "upload.log", "ab") as log:
            self.uploads.append(subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py"),
                 str(path), "ci", name], stdout=log, stderr=log, stdin=subprocess.DEVNULL))
        return self.uploads[-1]
