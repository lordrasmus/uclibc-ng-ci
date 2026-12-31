"""Stand der Runden als JSON: für die Webseite (web/index.html) und für Skripte.

status.json:
  updated   Zeitpunkt der letzten Meldung (Unix-Zeit)
  rounds    neueste zuerst: id, state (running|done|aborted), started, finished,
            uclibc/test je {sha, subject}, targets {name: Eintrag}
  Eintrag   status: queued|running|pass|tests|suite|build|rootfs|infra
            phase/since (nur running), counts [pass, fail, skip], fails, reason,
            seconds, log (Dateiname neben status.json, nur bei Rot)
            new: bei Rot, was gegenüber dem letzten Ergebnis neu ist
                 (Testnamen, oder [status]); [] = genauso rot wie vorher,
                 fehlt = kein Vergleich möglich
            fixed: true, wenn das letzte Ergebnis rot war und dieses grün ist
"""
import json
import subprocess
import sys
import time
from pathlib import Path

RED = ("tests", "suite", "build", "rootfs")
KEEP = 12


def write_json(path, data):
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
    part.rename(path)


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
                      "targets": {t: {"status": "queued"} for t in targets}}
        self.last_publish = 0
        self.status_upload = None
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

    def running(self, target, phase):
        e = self.round["targets"][target]
        if e.get("phase") != phase:
            self.round["targets"][target] = {"status": "running", "phase": phase,
                                             "since": e.get("since", int(time.time()))}

    def finished(self, result, out):
        e = {"status": result["status"], "seconds": result["total_seconds"]}
        if result["reason"]:
            e["reason"] = result["reason"]
        if "counts" in result:
            e["counts"] = [result["counts"][k] for k in ("PASS", "FAIL", "SKIP")]
            e["fails"] = [n for n, t in result["tests"].items() if t[0] == "FAIL"]
        compare(e, self.before(result["target"]))
        if e["status"] in RED:
            log = out / {"build": "build.log", "rootfs": "rootfs.log"}.get(e["status"], "guest.log")
            if log.exists():
                e["log"] = f"{result['target']}--{out.name}--{log.name}"
                self.send(log, e["log"])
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
        """Schreibt den Stand; auf den Server höchstens alle 20 s."""
        write_json(self.rounds / f"{self.round['id']}.json", self.round)
        status = self.root / "status.json"
        write_json(status, {"updated": int(time.time()), "rounds": [self.round] + self.old})
        if now or time.monotonic() - self.last_publish >= 20:
            self.last_publish = time.monotonic()
            # Nie zwei zugleich: ein verspäteter Versuch würde den neueren
            # Stand auf dem Server überschreiben.
            if self.status_upload and self.status_upload.poll() is None:
                if not now:
                    return
                self.status_upload.wait()
            self.status_upload = self.send(status, "status.json")

    def send(self, path, name):
        if not self.upload:
            return None
        self.uploads = [p for p in self.uploads if p.poll() is None]
        with open(self.root / "upload.log", "ab") as log:
            self.uploads.append(subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py"),
                 str(path), "ci", name], stdout=log, stderr=log, stdin=subprocess.DEVNULL))
        return self.uploads[-1]
