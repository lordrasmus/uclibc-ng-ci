"""Stand der Runden als JSON: für die Webseite (web/index.html) und für Skripte.

status.json:
  updated   Zeitpunkt der letzten Meldung (Unix-Zeit)
  workers   {Name: priority, cpu (%), ram ([belegt, gesamt] GB), model, load, cores, running, seen (letzte Meldung), error},
            max_length (so lange Targets bekommt er), nach Priorität
  lengths   {Target: 1 kurz, 2 mittel, 3 lang}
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
            worker (Rechner), seconds, at (fertig um), log (Dateiname neben status.json, wächst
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
import re
import time
from pathlib import Path

RED = ("tests", "suite", "build", "rootfs")
KEEP = 12         # Runden in status.json
LOG_SLOTS = 50    # Runden, deren Logs auf dem Server bleiben (web/index.html: LOGS)
RUNNER_LIST = "rootfs/usr/lib/uclibc-ng-test/test/uclibcng-testrunner.in"
INTERVAL = 5      # s zwischen zwei Fassungen von status.json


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


def observe(phase, out):
    """Fortschritt eines laufenden Targets für seinen Eintrag."""
    if phase != "qemu":
        return {}
    e, total = progress(tail(out / "src" / "log.txt", 1 << 20)), active_tests(out / "src")
    return {**e, "total": total} if total else e


class Web:
    """Schreibt status.json und die Runden, die nicht mehr darin stehen."""

    def __init__(self, root):
        self.root = root
        self.last = -INTERVAL
        self.changed, self.there = set(), set()

    def due(self):
        return time.monotonic() - self.last >= INTERVAL

    def publish(self, rounds, extra):
        """rounds: neueste zuerst."""
        self.last = time.monotonic()
        for r in rounds[KEEP - 1:]:
            f = self.root / f"round-{r['id']}.json"
            if r["id"] in self.changed or r["id"] not in self.there and not f.exists():
                write_json(f, r)
            self.there.add(r["id"])
            self.changed.discard(r["id"])
        write_json(self.root / "status.json",
                   {"updated": int(time.time()), **extra,
                    "rounds": rounds[:KEEP], "older": [r["id"] for r in rounds[KEEP:]]})
