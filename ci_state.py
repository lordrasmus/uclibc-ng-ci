"""Stand der Runden als JSON: für die Webseite (web/index.html) und für Skripte.

status.json:
  updated   Zeitpunkt der letzten Meldung (Unix-Zeit)
  rounds    neueste zuerst: id, state (running|done|aborted), started, finished,
            uclibc/test je {sha, subject}, targets {name: Eintrag}
  Eintrag   status: queued|running|pass|tests|suite|build|rootfs|infra
            phase/since (nur running), counts [pass, fail, skip], fails, reason,
            seconds, at (fertig um), log (Dateiname neben status.json)
            in qemu dazu test (läuft gerade), done, total (aus der letzten
            Runde) und fails (bisher)
  load      Last des Rechners
live.json: {Target: die letzten Zeilen des laufenden Schritts}
            new: bei Rot, was gegenüber dem letzten Ergebnis neu ist
                 (Testnamen, oder [status]); [] = genauso rot wie vorher,
                 fehlt = kein Vergleich möglich
            fixed: true, wenn das letzte Ergebnis rot war und dieses grün ist
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

RED = ("tests", "suite", "build", "rootfs")
KEEP = 12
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


def progress(log):
    """Aktueller Test, Zahl der fertigen und Namen der roten Tests bis hierher."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", log)
    done = re.findall(r"^[ .]*(PASS|FAIL|SKIP) +(\S+)", text, re.M)
    run = re.findall(r"^[ .]*RUN +(\S+)", text, re.M)
    return {"test": run[-1] if run else "", "done": len(done),
            "fails": [n for s, n in done if s == "FAIL"]}


def compare(entry, before):
    """Trägt new/fixed ein; before ist das letzte echte Ergebnis oder None."""
    if before is None:
        return
    if entry["status"] == "pass":
        if before["status"] in RED:
            entry["fixed"] = True
    elif entry["status"] == "tests":
        entry["new"] = [t for t in entry["fails"] if t not in before.get("fails", [])]
    elif entry["status"] in RED:
        entry["new"] = [] if before["status"] == entry["status"] else [entry["status"]]


class State:
    def __init__(self, root, uclibc, test, targets, upload):
        self.root, self.upload, self.uploads = root, upload, []
        self.rounds = root / "rounds"
        self.rounds.mkdir(parents=True, exist_ok=True)
        # Ältere Runden dieses Repos; eine, die noch "running" sagt, ist tot,
        # denn der eine Runner führt immer nur eine aus.
        self.old = []
        for f in sorted(self.rounds.glob("*.json"), reverse=True)[:KEEP - 1]:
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
                      "slot": (self.old[0].get("slot", 0) + 1) % KEEP if self.old else 0,
                      "targets": {t: {"status": "queued"} for t in targets}}
        self.last_publish = 0
        self.uploading = {}
        self.outs = {}
        self.publish(True)

    @staticmethod
    def close(r, state):
        r["state"], r["finished"] = state, int(time.time())
        for t, e in list(r["targets"].items()):
            if e["status"] in ("queued", "running"):
                del r["targets"][t]

    def before(self, target):
        for r in self.old:
            e = r["targets"].get(target)
            if e and (e["status"] == "pass" or e["status"] in RED):
                return e
        return None

    def running(self, target, phase, out):
        self.outs[target] = out
        e = self.round["targets"][target]
        if e.get("phase") != phase:
            self.round["targets"][target] = {"status": "running", "phase": phase,
                                             "since": e.get("since", int(time.time()))}

    def observe(self):
        """Fortschritt und letzte Zeilen der laufenden Targets."""
        live = {}
        for target, out in self.outs.items():
            e = self.round["targets"][target]
            if e["phase"] == "qemu":
                log = tail(out / "src" / "log.txt", 1 << 20)
                e.update(progress(log))
                before = self.before(target)
                if before and "counts" in before:
                    e["total"] = sum(before["counts"])
            else:
                log = tail(out / f"{e['phase']}.log", 8192)
            live[target] = [x[:300] for x in log[-8192:].splitlines()[-30:]]
        return live

    def finished(self, result, out):
        self.outs.pop(result["target"], None)
        e = {"status": result["status"], "seconds": result["total_seconds"],
             "at": int(time.time())}
        if result["reason"]:
            e["reason"] = result["reason"]
        if "counts" in result:
            e["counts"] = [result["counts"][k] for k in ("PASS", "FAIL", "SKIP")]
            e["fails"] = [n for n, t in result["tests"].items() if t[0] == "FAIL"]
        compare(e, self.before(result["target"]))
        first = {"build": "build.log", "rootfs": "rootfs.log"}.get(e["status"], "guest.log")
        for log in (out / first, out / "qemu.log", out / "rootfs.log", out / "build.log"):
            if log.exists() and log.stat().st_size:
                e["log"] = f"{self.round['slot']:02d}-{result['target']}.log"
                self.send(log, e["log"])
                break
        self.round["targets"][result["target"]] = e
        self.publish()

    def finish(self, state):
        self.close(self.round, state)
        self.publish(True)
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
        live = self.observe()
        write_json(self.rounds / f"{self.round['id']}.json", self.round)
        status = self.root / "status.json"
        write_json(status, {"updated": int(time.time()), "load": round(os.getloadavg()[0]),
                            "rounds": [self.round] + self.old})
        write_json(self.root / "live.json", live)
        for name in ("status.json", "live.json"):
            # Nie zwei zugleich: ein verspäteter Versuch würde den neueren
            # Stand auf dem Server überschreiben.
            p = self.uploading.get(name)
            if p and p.poll() is None:
                if not now:
                    continue
                p.wait()
            self.uploading[name] = self.send(self.root / name, name)

    def send(self, path, name):
        if not self.upload:
            return None
        self.uploads = [p for p in self.uploads if p.poll() is None]
        with open(self.root / "upload.log", "ab") as log:
            self.uploads.append(subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py"),
                 str(path), "ci", name], stdout=log, stderr=log, stdin=subprocess.DEVNULL))
        return self.uploads[-1]
