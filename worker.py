"""Ein Rechner, der für die CI baut und testet.

Alle paar Sekunden meldet er dem Scheduler, was bei ihm läuft und ob noch etwas
Platz hat; in der Antwort steht, was er starten und abbrechen soll. Beide Seiten
schicken immer den ganzen Stand, eine verlorene Meldung gleicht die nächste aus.

Jeder Lauf hat work/<key>/, darin job.json (der Auftrag) und alles von run_target.
Die Läufe sind eigene Prozesse und überleben einen Neustart des Workers.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from ci_state import observe
from logpump import LogPump
from versions import Versions

ROOT = Path(__file__).resolve().parent
REPOS = {"uclibc": "uclibc-ng", "test": "uclibc-ng-test"}
LIMITS = "jobs", "max_running", "max_building", "max_cpus", "max_load"    # aus workers.json änderbar
GITHUB = "https://github.com/lordrasmus/"


class Config:
    base = Path("/home/runner/uclibc-ci")
    jobs = 8                    # make -j je Target
    max_running = 200           # Targets zugleich, auch in qemu
    max_building = 40           # davon so viele, die gerade bauen; eins nutzt im
                                # Schnitt nur etwa 3 Kerne, darüber bremst max_load
    max_cpus = 80               # Summe der -smp aller laufenden Targets
    max_load = 90
    min_free = 20 << 30         # darunter startet nichts Neues
    interval = 5                # s zwischen zwei Meldungen, wie viele je Meldung starten: "starts" in api.py
    start_grace = 60            # so lange darf run_target bis zu seiner Sperre brauchen
    rest = 60                   # s Pause, wenn etwas an der Umgebung scheiterte
    kill_after = 300            # so lange darf es zum Aufräumen brauchen
    keep_work = 14 * 86400
    keep_cache = 30 * 86400     # so lange bleibt eine unbenutzte Fassung im Cache
    run_target = None           # sonst das aus der CI-Fassung der Runde

    def __init__(self, **kw):
        for k, v in kw.items():
            getattr(self, k)
            setattr(self, k, v)


def descendants(pid):
    kids = {}
    for line in subprocess.run(["ps", "-eo", "pid=,ppid="], stdout=subprocess.PIPE,
                               text=True).stdout.splitlines():
        p, pp = map(int, line.split())
        kids.setdefault(pp, []).append(p)
    out = [pid]
    for p in out:
        out += kids.get(p, [])
    return out[1:]


def cpu_times():
    """(beschäftigt, gesamt) seit dem Start, im LXC nur die eigenen."""
    with open("/proc/stat") as f:
        t = list(map(int, f.readline().split()[1:9]))
    return sum(t) - t[3] - t[4], sum(t)


def memory():
    """[belegt, gesamt] in GB, ohne das, was der Kernel nur als Cache hält."""
    with open("/proc/meminfo") as f:
        m = {k: int(v.split()[0]) for k, v in (line.split(":") for line in f)}
    return [round((m["MemTotal"] - m["MemAvailable"]) / 2**20), round(m["MemTotal"] / 2**20)]


def cpu_model():
    """Prozessor in kurz, z. B. Intel Core i7-13700"""
    with open("/proc/cpuinfo") as f:
        name = next((line.split(":", 1)[1] for line in f if line.startswith("model name")), "")
    name = re.sub(r"\((R|TM)\)|\bCPU\b|@.*|\d+(st|nd|rd|th) Gen|\S+-Cores?\b|\bProcessor\b|with Radeon.*", " ", name)
    return " ".join(name.split()) or None


def holder(out):
    """PID des run_target, das in out arbeitet, sonst None; 0, wenn es sie noch
    nicht eingetragen hat. Es hält dort bis zu seinem Ende eine Sperre, die der
    Kernel freigibt, egal wie es stirbt."""
    try:
        with open(Path(out) / ".lock") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                return int(f.read() or 0)
    except (OSError, ValueError):
        return None


class Job:
    """state: running, sent (Ergebnis ist beim Scheduler, uploads stehen aus), done"""

    def __init__(self, out, spec, state="running", started=None, uploads=()):
        self.out, self.spec, self.state = out, spec, state
        self.started, self.uploads = started or time.time(), list(uploads)
        self.proc = self.killed = self.result = None
        self.retry, self.judged = 0, False

    def save(self):
        part = self.out / "job.json.part"
        part.write_text(json.dumps({"spec": self.spec, "state": self.state,
                                    "started": self.started, "uploads": self.uploads}))
        part.rename(self.out / "job.json")

    @property
    def phase(self):
        try:
            return (self.out / "phase").read_text() or "vorbereiten"
        except OSError:
            return "vorbereiten"

    def alive(self, grace):
        if self.proc:
            return self.proc.poll() is None
        return holder(self.out) is not None or (
            time.time() - self.started < grace and not (self.out / "result.json").exists())

    def kill(self, sig=signal.SIGTERM):
        pid = self.proc.pid if self.proc else holder(self.out)
        # Bei SIGTERM räumt run_target seinen Prozessbaum selbst ab
        for pid in ([pid] + (descendants(pid) if sig == signal.SIGKILL else []) if pid else []):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)


class Worker:
    def __init__(self, cfg, api):
        """api: siehe api.Client"""
        self.cfg, self.api = cfg, api
        self.own = {k: getattr(cfg, k) for k in LIMITS}
        self.versions = Versions(cfg.base)
        self.work = cfg.base / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        for f in self.work.glob("*/job.json"):
            d = json.loads(f.read_text())
            if d["state"] != "done":
                self.jobs[f.parent.name] = Job(f.parent, **d)
        self.pump = LogPump(api.log)
        self.lock = threading.Lock()        # um uploads, siehe upload
        self.last_clean = 0
        self.failing = False
        self.cpu, self.model = cpu_times(), cpu_model()
        self.broken = None                  # (bis wann, Fehler): hier startet gerade nichts

    # ------------------------------------------------------------ Meldung

    def running(self):
        return {k: j for k, j in self.jobs.items() if j.state == "running"}

    def room(self):
        """(so viele könnten noch bauen, Fehler für die Webseite)"""
        if self.broken and time.monotonic() < self.broken[0]:
            return 0, self.broken[1]
        free = shutil.disk_usage(self.cfg.base).free
        if free < self.cfg.min_free:
            return 0, f"nur noch {free >> 30} GB frei, es startet nichts Neues"
        run = [j for j in self.running().values() if not j.result]
        if os.getloadavg()[0] > self.cfg.max_load:
            return 0, None
        return max(0, min(self.cfg.max_running - len(run),
                          self.cfg.max_building - sum(j.phase != "qemu" for j in run),
                          self.cfg.max_cpus - sum(j.spec.get("cpus", 1) for j in run))), None

    def report(self):
        jobs = {}
        for key, j in self.running().items():
            if not j.result and not j.alive(self.cfg.start_grace):
                self.ended(j)
            if j.result:
                jobs[key] = {"result": j.result}
                if j.result["status"] == "infra" and j.killed is None and not j.judged:
                    # Sonst verbrauchte er der Reihe nach alle Aufträge
                    j.judged = True
                    self.broken = time.monotonic() + self.cfg.rest, f"{j.spec['target']}: {j.result['reason']}"
                continue
            self.watch(j)
            phase = j.phase
            if j.spec.get("log") and phase != "vorbereiten":
                self.pump.add(j.spec["log"], j.out)
            jobs[key] = {"phase": phase, **observe(phase, j.out)}
        room, error = self.room()
        old, self.cpu = self.cpu, cpu_times()
        busy, total = self.cpu[0] - old[0], self.cpu[1] - old[1]
        return {"ci": ROOT.name, "cpu": round(100 * busy / total) if total > 0 else None, "ram": memory(), "model": self.model, "load": round(os.getloadavg()[0]), "cores": os.cpu_count(),
                "room": room, "error": error, "jobs": jobs}

    def watch(self, j):
        """Bricht ab, was zu lange läuft."""
        if j.killed is None and time.time() - j.started > j.spec.get("max_runtime", 1e9):
            j.killed = time.time()
            j.kill()
        elif j.killed is not None and time.time() - j.killed > self.cfg.kill_after:
            j.kill(signal.SIGKILL)

    def ended(self, j):
        why = "hing und wurde abgebrochen" if j.killed is not None else \
            "run_target endete ohne Ergebnis, siehe run_target.log"
        try:
            j.result = json.loads((j.out / "result.json").read_text())
        except (OSError, ValueError):
            j.result = {"target": j.spec["target"], "status": "infra", "reason": why,
                        "total_seconds": round(time.time() - j.started)}
        shutil.rmtree(j.out / "src", ignore_errors=True)
        if j.spec.get("log") and (j.out / "infos.log").exists():
            self.pump.add(j.spec["log"], j.out)
            self.pump.done(j.spec["log"])

    def sync(self):
        """Eine Meldung. Liefert die CI-Fassung, die der Scheduler hat."""
        answer = self.api.sync(self.report())
        for key, uploads in answer["done"].items():
            j = self.jobs.get(key)
            if j and j.state == "running":
                j.uploads, j.state = uploads, "sent"
                j.save()
        for key in answer["stop"]:
            self.stop(key)
        given = answer.get("limits", {})
        for k, v in self.own.items():
            setattr(self.cfg, k, given[k] if type(given.get(k)) in (int, float) else v)
        for spec in answer["start"]:
            if spec["key"] not in self.jobs:
                self.start(spec)
        return answer["ci"]

    # ------------------------------------------------------------ Läufe

    def start(self, spec):
        if not re.fullmatch(r"[0-9]+-[0-9]+", spec["key"]):
            raise ValueError(f"key {spec['key']!r}")
        out = self.work / spec["key"]
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir()
        j = self.jobs[spec["key"]] = Job(out, spec)
        # Erst eintragen, dann starten: stirbt der Worker danach, findet sich der
        # Prozess über seine Sperre in out wieder.
        j.save()
        try:
            cmd = self.command(spec, out)
            with open(out / "run_target.log", "ab") as log:
                j.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          start_new_session=True)
        except (OSError, subprocess.SubprocessError) as e:
            j.result = {"target": spec["target"], "status": "infra", "total_seconds": 0,
                        "reason": f"Start auf dem Worker: {e}"[:300]}

    def command(self, spec, out):
        base = self.cfg.base
        for key, repo in REPOS.items():
            self.fetch(repo, spec[key])
        trees = base / "trees" / Path(spec["trees"]).name
        if not trees.exists():
            trees.parent.mkdir(exist_ok=True)
            part = trees.with_suffix(".part")
            part.write_bytes(self.api.trees(trees.name))
            part.rename(trees)
        tool = self.cfg.run_target or [sys.executable, str(self.versions.get(spec["ci"]) / "run_target")]
        cmd = [*tool, spec["target"], "--uclibc", spec["uclibc"], "--test", spec["test"],
               "--uclibc-repo", str(base / REPOS["uclibc"]), "--test-repo", str(base / REPOS["test"]),
               "--cache", str(base / "cache"), "--trees", str(trees),
               "--out", str(out), "--jobs", str(self.cfg.jobs)]
        if spec.get("only"):
            cmd += ["--only", ",".join(spec["only"])]
        if spec.get("until"):
            cmd += ["--until", spec["until"]]
        if spec.get("packs"):
            cmd += ["--devel-packs", str(out / "packs")]
        return cmd

    def fetch(self, repo, sha):
        d = self.cfg.base / repo

        def git(*args, **kw):
            return subprocess.run(["git", "-C", str(d), *args], timeout=100, stdin=subprocess.DEVNULL,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, **kw)
        if not d.exists():
            subprocess.run(["git", "clone", "-q", "--bare", GITHUB + repo + ".git", str(d)],
                           check=True, timeout=250)
        if git("cat-file", "-e", sha + "^{commit}", stderr=subprocess.DEVNULL).returncode:
            # Unter refs/ci/ festhalten: nach einem Force-Push hängt der Commit an
            # keinem Branch mehr
            git("fetch", "-q", "origin", f"{sha}:refs/ci/{sha}", check=True)

    def stop(self, key):
        """Der Scheduler will das Ergebnis nicht mehr."""
        j = self.jobs.get(key)
        if not j or j.state != "running":
            return
        if j.alive(self.cfg.start_grace) and not j.result:
            if j.killed is None:
                j.killed = time.time()
                j.kill()
            return                      # die nächste Antwort nennt ihn wieder
        self.forget(key, j)

    def forget(self, key, j):
        j.state = "done"
        j.save()
        shutil.rmtree(j.out / "src", ignore_errors=True)
        shutil.rmtree(j.out / "packs", ignore_errors=True)
        self.jobs.pop(key, None)

    # ------------------------------------------------------------ Uploads

    def upload(self):
        """Lädt eine Datei hoch, die der Scheduler haben will. True, wenn es noch
        mehr gibt."""
        for key, j in list(self.jobs.items()):
            if j.state != "sent":
                continue
            if not j.uploads:
                self.forget(key, j)
                continue
            if time.monotonic() < j.retry:
                continue
            name = j.uploads[0]
            f = j.out / "packs" / name
            try:
                if f.exists():
                    self.api.file(key, name, f)
            except OSError as e:
                print("Upload", name, e, flush=True)
                j.retry = time.monotonic() + 60
                continue
            j.uploads.pop(0)
            j.save()
            return True
        return False

    def upload_loop(self):
        while True:
            try:
                while self.upload():
                    pass
            except Exception as e:      # der Rest läuft weiter
                print("Uploads:", repr(e), flush=True)
            time.sleep(5)

    # ------------------------------------------------------------ Dienst

    def clean(self):
        """Einmal je Stunde: alte Läufe und Fassungen im Cache, die lange kein
        Target brauchte."""
        if time.time() - self.last_clean < 3600:
            return
        self.last_clean = now = time.time()
        for d in self.work.glob("*"):
            if d.is_dir() and d.name not in self.jobs and d.stat().st_mtime < now - self.cfg.keep_work:
                shutil.rmtree(d, ignore_errors=True)
        cache = self.cfg.base / "cache"
        for f in cache.glob("*/*/**/*"):
            if re.fullmatch("[0-9a-f]{12}", f.relative_to(cache).parts[1]) \
                    and f.is_file() and f.stat().st_mtime < now - self.cfg.keep_cache:
                f.unlink(missing_ok=True)

    def serve(self, stop):
        """Bis stop gefüllt ist oder eine neue Fassung bereitliegt."""
        self.pump.thread.start()
        threading.Thread(target=self.upload_loop, daemon=True).start()
        while not stop:
            begin = time.monotonic()
            try:
                want = self.sync()
                if self.failing:
                    print("Scheduler wieder erreichbar", flush=True)
                self.failing = False
                if self.versions.switch(want, [j.spec["ci"] for j in self.jobs.values()],
                                        ["worker", "--check"]):
                    break
            except (OSError, ValueError, KeyError) as e:
                # Netz oder Scheduler weg: was läuft, läuft weiter
                if not self.failing:
                    print("Scheduler:", repr(e), flush=True)
                self.failing = True
            self.clean()
            while not stop and time.monotonic() - begin < self.cfg.interval:
                time.sleep(0.2)
        self.pump.finish(20)
