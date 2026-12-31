"""Stand der Runden als JSON: für die Webseite (web/index.html) und für Skripte.

status.json:
  updated   Zeitpunkt der letzten Meldung (Unix-Zeit)
  load      Last des Rechners
  service   Zustand des Dienstes: ci (Commit), paused, error (z. B. GitHub nicht
            erreichbar), waiting (Aufträge in der Schlange)
  rounds    neueste zuerst: id (Startzeit in UTC), started, finished,
            uclibc/test je {sha, subject}, targets {name: Eintrag}, hunts,
            state: running    Stufe 1 oder 2 läuft
                   done       fertig
                   superseded von einer neueren Runde abgelöst
                   aborted    von Hand abgebrochen
            stage 1|2, stage1: die Targets der Stufe 1, manual: von Hand gestartet,
            partial: nur Targets, deren Config, Toolchain oder Kernel-Image neu ist, {Target: [was]}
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
            checking: true, solange das neue Rot wiederholt wird
            unchecked: true, wenn es nicht wiederholt wurde (Runde abgelöst oder
                 Infrastruktur); die nächste Runde vergleicht dann nicht damit
            flaky: Tests, die beim Wiederholen grün waren (zählen nicht als rot)
            full_only: Tests, die wiederholt nur im vollen Lauf rot sind, allein
                 aber grün; nach deren Commit wird nicht gesucht
            devel_pack: nur, wenn mit dem Devel-Package etwas nicht stimmt
  hunts     Suche nach dem Commit, der etwas rot gemacht hat:
            {names, targets, target (hier wird gesucht), state: waiting|running|
             done, steps, left (Commits, die noch in Frage kommen), results}
            results: je Ursache {names, kind: commit|env|flaky|unknown, repo, sha,
             subject, text, new_test: der Commit hat den Test erst eingeführt}
  older     ids der Runden, die nicht mehr in rounds stehen, neueste zuerst;
            jede liegt als round-<id>.json daneben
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
    """Trägt new, red_since und fixed ein. here beschreibt diese Runde, old sind
    die früheren Runden, neueste zuerst."""
    before = [(r, r["targets"][target]) for r in old if target in r["targets"]
              and (r["targets"][target]["status"] == "pass" or is_red(r["targets"][target]))
              # vorläufiges Rot kann noch ein Wackler sein
              and not r["targets"][target].get("checking") and not r["targets"][target].get("unchecked")]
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


def entry_of(result):
    """Eintrag für status.json aus einem result.json."""
    e = {"status": result["status"], "seconds": result["total_seconds"], "at": int(time.time())}
    if result.get("reason"):
        e["reason"] = result["reason"]
    if result.get("active"):
        e["total"] = result["active"]
    if result.get("devel_pack", "ok") != "ok":
        e["devel_pack"] = result["devel_pack"]
    if "counts" in result:
        e["counts"] = [result["counts"][k] for k in ("PASS", "FAIL", "SKIP")]
        e["fails"] = [n for n, t in result["tests"].items() if t[0] == "FAIL"]
    return e


def observe(entry, out):
    """Fortschritt eines laufenden Targets in seinen Eintrag schreiben."""
    if entry.get("phase") != "qemu":
        return
    entry.update(progress(tail(out / "src" / "log.txt", 1 << 20)))
    if "total" not in entry:
        total = active_tests(out / "src")
        if total:
            entry["total"] = total


class Web:
    """Schreibt status.json und bringt es samt Logs auf den Webserver."""

    def __init__(self, root, key=None):
        self.root, self.key = root, key
        self.last = -INTERVAL
        self.sent, self.uploads, self.changed = {}, {}, set()
        self.pump = LogPump(http_post(key)) if key else None
        if self.pump:
            self.pump.thread.start()

    def log(self, name, out):
        if self.pump:
            self.pump.add(name, out)

    def log_done(self, name):
        if self.pump:
            self.pump.done(name)

    def due(self):
        return time.monotonic() - self.last >= INTERVAL

    def publish(self, rounds, extra):
        """rounds: neueste zuerst."""
        self.last = time.monotonic()
        # Was aus status.json fällt, einzeln ablegen: nach einem Neustart die
        # letzten paar, sonst alles, was sich geändert hat.
        for i, r in enumerate(rounds[KEEP - 1:]):
            if i >= 4 and r["id"] not in self.changed:
                continue
            f = self.root / f"round-{r['id']}.json"
            text, p = hash(json.dumps(r)), self.uploads.get(f.name)
            if p and p.poll() == 0 or not self.key and f.name in self.sent:
                if self.sent[f.name] == text:       # angekommen
                    self.changed.discard(r["id"])
                    self.uploads.pop(f.name, None)
                    continue
            if self.send(f, r):
                self.sent[f.name] = text
        self.send(self.root / "status.json",
                  {"updated": int(time.time()), "load": round(os.getloadavg()[0]), **extra,
                   "rounds": rounds[:KEEP], "older": [r["id"] for r in rounds[KEEP:]]})

    def close(self):
        """Vor dem Ende noch die Reste der Logs übertragen."""
        if self.pump:
            self.pump.finish(20)

    def send(self, path, data):
        write_json(path, data)
        if not self.key:
            return True
        # Je Datei nie zwei zugleich: ein verspäteter Versuch würde den neueren
        # Stand auf dem Server überschreiben.
        p = self.uploads.get(path.name)
        if p and p.poll() is None:
            return False
        with open(self.root / "upload.log", "wb") as log:
            self.uploads[path.name] = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py"),
                 str(path), "ci", path.name], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                env={**os.environ, "UPLOAD_KEY": self.key})
        return True
