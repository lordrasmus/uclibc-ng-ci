"""Der Ablauf der CI: Pushes erkennen, Runden in zwei Stufen fahren, neues Rot
wiederholen und den Commit dazu suchen.

Alles, was über einen Neustart hinweg gelten muss, steht in state/ci.db. Jeder
Schritt von tick() ist eine Transaktion; geht dabei etwas schief, beendet sich
der Dienst, und systemd startet ihn mit dem letzten gültigen Stand neu. Die
laufenden Targets sind eigene Prozesse und überleben das.
"""
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml

import hunt
from ci_state import LOG_SLOTS, compare, entry_of, is_red, observe

ROOT = Path(__file__).resolve().parent
REPOS = ("uclibc-ng", "uclibc-ng-test")
IMAGES = ("toolchains", "uclibc-ng-qemu-imgs")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (id TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, round TEXT NOT NULL, target TEXT NOT NULL,
    kind TEXT NOT NULL,             -- round, confirm (neues Rot wiederholen), hunt,
                                    -- dropped (abgebrochen, Ergebnis verwerfen)
    state TEXT NOT NULL,            -- queued, running, done
    spec TEXT NOT NULL,             -- uclibc, test, only, until, hunt, nr
    attempt INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
    pid INTEGER, pidstart TEXT, started REAL, finished REAL, out TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY, cmd TEXT NOT NULL);
"""


class Config:
    base = Path("/home/runner/uclibc-ci")
    jobs = 8                    # make -j je Target
    max_building = 10           # Targets, die gerade bauen (nicht in qemu sind)
    max_cpus = 80               # Summe der -smp aller laufenden Targets
    max_load = 90
    start_gap = 5               # s zwischen zwei Starts, die Last folgt nur träge
    poll = 30
    max_hunts = 4               # gleichzeitige Commit-Suchen
    max_red = 12                # so viele rote Targets kommen mit in Stufe 1
    max_steps = 40              # Messungen je Suche
    attempts = 3                # Versuche bei Infrastruktur-Fehlern
    attempt_delay = 120
    full_deadline = 6 * 3600    # so lange darf keine volle Runde fertig werden,
                                # dann lässt sich eine nicht mehr ablösen
    blocked_for = 3 * 3600      # danach läuft Stufe 2 trotz neuem Rot
    keep_work = 14 * 86400
    run_target = [sys.executable, str(ROOT / "run_target")]

    def __init__(self, **kw):
        for k, v in kw.items():
            getattr(self, k)
            setattr(self, k, v)


def pid_start(pid):
    """Startzeit des Prozesses, None wenn er weg oder ein Zombie ist."""
    try:
        f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None
    return None if f[0] == "Z" else f[19]


def tokens(path):
    return set(re.split(r"[^a-z0-9_]+", path.removesuffix(".sh").lower()))


def base_name(test):
    """Name im Testrunner: ohne die Nummer, die parse_log Doppelten gibt."""
    return test.split("#")[0]


class Scheduler:
    def __init__(self, cfg, web, targets=None, stage1=None, version=""):
        self.cfg, self.web, self.version = cfg, web, version
        self.targets = targets or yaml.safe_load((ROOT / "targets.yml").read_text())
        self.stage1 = stage1 or yaml.safe_load((ROOT / "stages.yml").read_text())["stage1"]
        unknown = set(self.stage1) - set(self.targets)
        if unknown:
            raise ValueError(f"stages.yml nennt unbekannte Targets: {sorted(unknown)}")
        self.archs = {t: self.arch(c) for t, c in self.targets.items()}
        self.cpus = {t: int((re.search(r"-smp (\d+)", c.get("qemu_cmd", "")) or [0, 1])[1])
                     for t, c in self.targets.items()}
        self.state = cfg.base / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.state / "ci.db", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.children = {}              # pid: Popen, nur damit keine Zombies bleiben
        self.candidate = None           # Köpfe beim letzten Nachsehen
        self.last_poll = self.last_start = self.last_clean = 0
        self.error = self.update_error = None
        self.import_old()
        self.rounds = {r["id"]: json.loads(r["doc"]) for r in self.db.execute(
            "SELECT * FROM (SELECT * FROM rounds ORDER BY id DESC LIMIT 300) ORDER BY id")}

    # ------------------------------------------------------------ Hilfen

    @staticmethod
    def arch(target):
        f = ROOT / "configs" / target.get("config_file", "-")
        m = re.search(r'^TARGET_ARCH="(.+)"', f.read_text(), re.M) if f.is_file() else None
        return m[1] if m else target.get("arch", "")

    def import_old(self):
        """Runden von vor diesem Dienst, damit "rot seit" weiterläuft."""
        if self.db.execute("SELECT 1 FROM rounds").fetchone():
            return
        with self.db:
            for f in sorted((self.state / "rounds").glob("*.json")):
                r = json.loads(f.read_text())
                if r["state"] == "running":
                    self.close(r, "aborted")
                self.db.execute("INSERT INTO rounds VALUES (?, ?)", (r["id"], json.dumps(r)))

    def meta(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    def save(self, r):
        self.db.execute("INSERT OR REPLACE INTO rounds VALUES (?, ?)", (r["id"], json.dumps(r)))

    def newest(self):
        """Neueste automatische Runde."""
        return next((r for r in reversed(self.rounds.values()) if not r.get("manual")), None)

    def active(self):
        return [r for r in self.rounds.values() if r["state"] in ("running", "blocked")]

    def job(self, r, target, kind, **spec):
        self.db.execute("INSERT INTO jobs (round, target, kind, state, spec) VALUES (?,?,?,?,?)",
                        (r["id"], target, kind, "queued", json.dumps(spec)))

    def jobs(self, state, **where):
        sql = "SELECT * FROM jobs WHERE state = ?" + "".join(f" AND {k} = ?" for k in where)
        return self.db.execute(sql + " ORDER BY id", (state, *where.values())).fetchall()

    def git(self, repo, *args, timeout=120):
        p = subprocess.run(["git", "-C", str(self.cfg.base / repo), *args], timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           errors="replace", env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if p.returncode:
            raise OSError(f"git {args[0]} in {repo}: {p.stderr.strip()[-300:]}")
        return p.stdout.strip()

    @staticmethod
    def close(r, state):
        r["state"], r["finished"] = state, int(time.time())
        for t, e in list(r["targets"].items()):
            if e["status"] in ("queued", "running"):
                del r["targets"][t]

    # ------------------------------------------------------------ Pushes

    def poll(self):
        """Neue Runde, sobald zwei Nachfragen hintereinander denselben neuen
        Stand zeigen: ein Push in beide Repos kurz nacheinander wird so eine."""
        if time.time() - self.last_poll < self.cfg.poll:
            return
        self.last_poll = time.time()
        try:
            heads = [self.git(repo, "ls-remote", "origin", "refs/heads/master").split()[0]
                     for repo in REPOS]
            same, self.candidate = heads == self.candidate, heads
            if same and heads != self.meta("seen"):
                self.changed(heads)
            self.error = None
        except (OSError, subprocess.TimeoutExpired, IndexError, ValueError) as e:
            # Netz oder GitHub weg: beim nächsten Mal wieder versuchen
            self.error = f"{time.strftime('%d.%m. %H:%M')} UTC: {e}"[:300]
            print(self.error, flush=True)

    def changed(self, heads):
        for repo, sha in zip(REPOS, heads):
            self.fetch(repo, sha)
        last = self.newest()
        paths = self.paths(last, heads) if last else None
        # Nur Workflows oder README geändert: nichts zu testen
        if paths and all(p.startswith((".github/", "README")) for p in paths):
            with self.db:
                self.set_meta("seen", heads)
            return
        trees = self.fetch_trees()
        with self.db:
            self.new_round(*heads, trees=trees, paths=paths or [])
            self.set_meta("seen", heads)

    def fetch(self, repo, sha):
        # Unter refs/ci/ festhalten: nach einem Force-Push hängt der Commit an
        # keinem Branch mehr und würde sonst irgendwann aufgeräumt.
        self.git(repo, "fetch", "-q", "origin", f"{sha}:refs/ci/{sha}", timeout=600)

    def paths(self, last, heads):
        out = []
        for repo, key, sha in zip(REPOS, ("uclibc", "test"), heads):
            if last[key]["sha"] != sha:
                out += self.git(repo, "diff", "--name-only", last[key]["sha"], sha).splitlines()
        return out

    def fetch_trees(self):
        """Stand von Toolchains und Images, einmal für die ganze Runde."""
        trees = {}
        for repo in IMAGES:
            p = subprocess.run(["git", "ls-remote", f"https://github.com/lordrasmus/{repo}.git",
                                "refs/heads/main"], stdout=subprocess.PIPE, text=True, timeout=60)
            head = p.stdout.split()[0]
            f = self.state / "trees" / f"{repo}-{head}.json"
            if not f.exists():
                f.parent.mkdir(exist_ok=True)
                url = f"https://api.github.com/repos/lordrasmus/{repo}/git/trees/{head}?recursive=1"
                with urllib.request.urlopen(url, timeout=60) as res:
                    tree = json.load(res)
                if tree.get("truncated"):
                    raise ValueError(f"Dateiliste von {repo} ist unvollständig")
                part = f.with_suffix(".part")
                part.write_text(json.dumps({e["path"]: e["sha"] for e in tree["tree"]}))
                part.rename(f)
            trees[repo] = head, json.loads(f.read_text())
        name = "-".join(trees[r][0][:12] for r in IMAGES) + ".json"
        f = self.state / "trees" / name
        if not f.exists():
            part = f.with_suffix(".part")
            part.write_text(json.dumps(trees))
            part.rename(f)
        return str(f)

    # ------------------------------------------------------------ Runden

    def commit(self, repo, sha):
        return {"sha": sha, "subject": self.git(repo, "log", "-1", "--format=%s", sha)}

    def seconds(self, target):
        for r in reversed(self.rounds.values()):
            s = r["targets"].get(target, {}).get("seconds")
            if s and r["targets"][target]["status"] in ("pass", "tests"):
                return s
        return 1200

    def first_stage(self, paths):
        """Die festen Targets, die der angefassten Architekturen und die gerade
        roten, damit man früh sieht, ob ein Fix wirkt. Sind es viele
        Architekturen, je eines, damit Stufe 1 kurz bleibt."""
        seen = set().union(*map(tokens, paths)) if paths else set()
        archs = {a: sorted((t for t in self.targets if self.archs[t] == a), key=self.seconds)
                 for a in set(self.archs.values()) & seen}
        if len(archs) > 2:
            archs = {a: ts[:1] for a, ts in archs.items()
                     if not any(self.archs[t] == a for t in self.stage1)}
        return list(dict.fromkeys(self.stage1 + [t for a in sorted(archs) for t in archs[a]] + self.red()))

    def red(self):
        """Targets, deren letztes Ergebnis rot ist, höchstens max_red: ist nach
        einem Fehler fast alles rot, genügen die schnellsten davon."""
        last = {}
        for r in reversed(self.rounds.values()):
            for t, e in r["targets"].items():
                if t in self.targets and (e["status"] == "pass" or is_red(e)):
                    last.setdefault(t, e)
        return sorted((t for t, e in last.items() if is_red(e)), key=self.seconds)[:self.cfg.max_red]

    def new_round(self, uclibc, test, trees, paths=(), targets=None):
        now = time.time()
        rid = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        while rid in self.rounds:
            now += 1
            rid = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        first = targets or self.first_stage(paths)
        last = next(reversed(self.rounds.values()), {})
        r = {"id": rid, "state": "running", "started": int(now), "stage": 1,
             "stage1": first, "ci": self.version, "trees": trees,
             "uclibc": self.commit("uclibc-ng", uclibc), "test": self.commit("uclibc-ng-test", test),
             "slot": (last.get("slot", -1) + 1) % LOG_SLOTS, "hunts": [],
             "targets": {t: {"status": "queued"} for t in first}}
        if targets:
            r["manual"] = True
        else:
            self.supersede()
        self.rounds[rid] = r
        for t in first:
            self.job(r, t, "round", uclibc=uclibc, test=test)
        self.save(r)
        print(f"Runde {rid}: uClibc-ng {uclibc[:12]}, Test {test[:12]}, Stufe 1 mit "
              f"{len(first)} Targets", flush=True)
        return r

    def supersede(self):
        """Eine neue Runde löst die alten ab: was läuft, wird fertig, was wartet,
        entfällt. Wurde schon lange keine volle Runde mehr fertig, darf eine
        alte zu Ende laufen, sonst käme bei vielen Pushes nie eine durch."""
        overdue = time.time() - self.meta("last_full", 0) > self.cfg.full_deadline
        for r in self.active():
            if r.get("manual") or r.get("protected"):
                overdue = overdue and not r.get("protected")
                continue
            if overdue and r["state"] == "running" and r["stage"] == 2:
                r["protected"], overdue = True, False
                self.save(r)
                continue
            r["superseded"] = True
            self.db.execute("DELETE FROM jobs WHERE round = ? AND kind = 'round' AND state = 'queued'",
                            (r["id"],))
            for t, e in list(r["targets"].items()):
                if e["status"] == "queued":
                    del r["targets"][t]
            self.save(r)

    def start_stage2(self, r):
        r["stage"], r["state"] = 2, "running"
        r.pop("blocked_until", None)
        for t in self.targets:
            if t not in r["targets"]:
                r["targets"][t] = {"status": "queued"}
                self.job(r, t, "round", uclibc=r["uclibc"]["sha"], test=r["test"]["sha"])
        self.save(r)
        print(f"Runde {r['id']}: Stufe 2", flush=True)

    def stages(self):
        for r in self.active():
            es = r["targets"].values()
            if any(e["status"] in ("queued", "running") or e.get("checking") for e in es):
                continue
            with self.db:
                if r.get("superseded"):
                    self.close(r, "superseded")
                elif r["stage"] == 2 or r.get("manual"):
                    self.close(r, "done")
                    if not r.get("manual"):
                        self.set_meta("last_full", time.time())
                elif r["state"] == "blocked":
                    if time.time() < r["blocked_until"]:
                        continue
                    self.start_stage2(r)
                elif any(is_red(e) and e.get("new") for e in es):
                    r["state"] = "blocked"
                    r["blocked_until"] = int(time.time() + self.cfg.blocked_for)
                else:
                    self.start_stage2(r)
                self.save(r)

    # ------------------------------------------------------------ Aufträge

    def order(self, j):
        """Reihenfolge der Schlange: neues Rot klären, Stufe 1, Commit-Suche,
        Stufe 2. Lange Targets zuerst, damit am Ende keines nachläuft."""
        r = self.rounds[j["round"]]
        rank = {"confirm": 0, "hunt": 2}.get(j["kind"], 1 if r["stage"] == 1 else 3)
        return rank, -self.seconds(j["target"]), j["id"]

    def start(self):
        if (self.meta("paused") or time.time() - self.last_start < self.cfg.start_gap
                or os.getloadavg()[0] > self.cfg.max_load):
            return
        running = self.jobs("running")
        building = sum(self.phase(j) != "qemu" for j in running)
        cpus = sum(self.cpus.get(j["target"], 1) for j in running)
        if building >= self.cfg.max_building or cpus >= self.cfg.max_cpus:
            return
        ready = [j for j in self.jobs("queued") if j["not_before"] <= time.time()]
        if ready:
            self.launch(min(ready, key=self.order))
            self.last_start = time.time()

    @staticmethod
    def phase(j):
        try:
            return (Path(j["out"]) / "phase").read_text() or "vorbereiten"
        except OSError:
            return "vorbereiten"

    def launch(self, j):
        r, spec = self.rounds[j["round"]], json.loads(j["spec"])
        if j["kind"] == "confirm" and self.covered(r, j["target"]):
            # Inzwischen hat ein anderes Target denselben Fehler bestätigt
            with self.db:
                self.db.execute("DELETE FROM jobs WHERE id = ?", (j["id"],))
                self.confirmed(r, j["target"])
            return
        out = self.cfg.base / "work" / f"{j['id']}-{j['attempt']}-{j['target']}"
        cmd = [*self.cfg.run_target, j["target"], "--uclibc", spec["uclibc"], "--test", spec["test"],
               "--uclibc-repo", str(self.cfg.base / "uclibc-ng"),
               "--test-repo", str(self.cfg.base / "uclibc-ng-test"),
               "--cache", str(self.cfg.base / "cache"), "--trees", r["trees"],
               "--out", str(out), "--jobs", str(self.cfg.jobs)]
        if spec.get("only"):
            cmd += ["--only", ",".join(spec["only"])]
        if spec.get("until"):
            cmd += ["--until", spec["until"]]
        if j["kind"] == "round" and not r.get("manual"):
            cmd += ["--devel-packs", str(self.cfg.base / "devel_packs"),
                    "--devel-seq", str(r["started"])]
        # Erst eintragen, dann starten: stirbt der Dienst dazwischen, gilt der
        # Versuch als verloren und wird wiederholt.
        with self.db:
            self.db.execute("UPDATE jobs SET state = 'running', out = ?, started = ?, pid = NULL "
                            "WHERE id = ?", (str(out), time.time(), j["id"]))
        out.mkdir(parents=True, exist_ok=True)
        # Bau und Tests haben mit dem Schlüssel nichts zu tun
        env = {k: v for k, v in os.environ.items() if k != "UPLOAD_KEY"}
        with open(out / "run_target.log", "ab") as log:
            p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True)
        self.children[p.pid] = p
        with self.db:
            self.db.execute("UPDATE jobs SET pid = ?, pidstart = ? WHERE id = ?",
                            (p.pid, pid_start(p.pid), j["id"]))
            if j["kind"] == "round":
                r["targets"][j["target"]] = {"status": "running", "phase": "vorbereiten",
                                             "since": int(time.time())}
                self.save(r)

    def alive(self, j):
        p = self.children.get(j["pid"])
        if p:
            if p.poll() is None:
                return True
            del self.children[j["pid"]]
            return False
        return bool(j["pid"]) and pid_start(j["pid"]) == j["pidstart"]

    def reap(self):
        for j in self.jobs("running"):
            if self.alive(j):
                continue
            try:
                result = json.loads((Path(j["out"]) / "result.json").read_text())
            except (OSError, ValueError):
                result = {"target": j["target"], "status": "infra",
                          "total_seconds": round(time.time() - j["started"]),
                          "reason": "run_target endete ohne Ergebnis, siehe run_target.log"}
            shutil.rmtree(Path(j["out"]) / "src", ignore_errors=True)
            with self.db:
                self.finished(j, result)

    def finished(self, j, result):
        r, target = self.rounds[j["round"]], j["target"]
        if j["kind"] == "dropped":
            self.db.execute("UPDATE jobs SET state = 'done', finished = ? WHERE id = ?",
                            (time.time(), j["id"]))
            return
        if result["status"] == "infra" and j["attempt"] + 1 < self.cfg.attempts \
                and not (j["kind"] == "round" and r.get("superseded")):
            self.db.execute("UPDATE jobs SET state = 'queued', attempt = attempt + 1, not_before = ? "
                            "WHERE id = ?", (time.time() + self.cfg.attempt_delay, j["id"]))
            if j["kind"] == "round":
                r["targets"][target] = {"status": "queued", "reason": result["reason"]}
                self.save(r)
            return
        self.db.execute("UPDATE jobs SET state = 'done', finished = ? WHERE id = ?",
                        (time.time(), j["id"]))
        print(f"{r['id']} {j['kind']} {target}: {result['status']} {result.get('reason') or ''}",
              flush=True)
        if j["kind"] == "round":
            self.round_result(r, target, result, Path(j["out"]))
        elif j["kind"] == "confirm":
            self.confirm_result(r, target, json.loads(j["spec"]), result)
        else:
            self.hunt_result(r, json.loads(j["spec"]), result)

    # ------------------------------------------------------------ Ergebnisse

    def log_name(self, r, target):
        return f"{r['slot']:02d}-{target}.log"

    def compare(self, r, target):
        old = [o for i, o in reversed(self.rounds.items()) if i < r["id"]]
        compare(r["targets"][target], {"round": r["id"], "uclibc": r["uclibc"]["sha"],
                                       "test": r["test"]["sha"]}, old, target)

    def round_result(self, r, target, result, out):
        e = r["targets"][target] = entry_of(result)
        if (out / "infos.log").exists():
            e["log"] = self.log_name(r, target)
            self.web.log(e["log"], out)
            self.web.log_done(e["log"])
        self.compare(r, target)
        if is_red(e) and e.get("new"):
            if e["status"] in ("build", "rootfs"):
                self.confirmed(r, target)       # Bauen ist kein Zufall
            else:
                e["checking"] = True
                only = sorted({base_name(n) for n in e["new"]}) if e["status"] == "tests" else []
                self.job(r, target, "confirm", uclibc=r["uclibc"]["sha"], test=r["test"]["sha"],
                         only=only)
        self.save(r)

    def confirm_result(self, r, target, spec, result):
        e = r["targets"][target]
        if result["status"] == "tests" and spec["only"]:
            bad = {base_name(n) for n, t in result["tests"].items() if t[0] == "FAIL"}
            flaky = [n for n in e["new"] if base_name(n) not in bad]
        elif result["status"] in ("pass", "tests"):
            # Die Suite lief beim zweiten Mal durch, oder die Tests waren grün
            flaky = list(e["new"])
        else:
            flaky = []
        if flaky:
            e["flaky"] = flaky
            if e["status"] == "tests":
                e["fails"] = [n for n in e["fails"] if n not in flaky]
            if e["status"] == "suite" or not e["fails"]:
                e["status"] = "pass"
            for k in ("new", "red_since", "fixed"):
                e.pop(k, None)
            self.compare(r, target)
        e.pop("checking", None)
        if is_red(e) and e.get("new"):
            self.confirmed(r, target)
        self.save(r)

    # ------------------------------------------------------------ Commit-Suche

    def covered(self, r, target):
        new = r["targets"][target].get("new", [])
        return next((h for h in r["hunts"] if set(h["names"]) & set(new)
                     and h["status"] == r["targets"][target]["status"]), None)

    def confirmed(self, r, target):
        e = r["targets"][target]
        e.pop("checking", None)
        h = self.covered(r, target)
        if h:
            if target not in h["targets"]:
                h["targets"].append(target)
        else:
            good = next((g["good"] for g in e["red_since"] if set(g["names"]) & set(e["new"])), None)
            if good and not r.get("manual"):
                r["hunts"].append({
                    "names": e["new"], "status": e["status"], "target": target, "targets": [target],
                    "good": [good["uclibc"], good["test"]],
                    "bad": [r["uclibc"]["sha"], r["test"]["sha"]],
                    "state": "waiting", "steps": []})
        self.save(r)

    def commits(self, repo, a, b):
        """Commits von a (ohne) bis b, älteste zuerst, ohne reine CI-Änderungen."""
        def ancestor(x, y):
            return subprocess.run(["git", "-C", str(self.cfg.base / repo), "merge-base",
                                   "--is-ancestor", x, y]).returncode == 0
        base = a
        if not ancestor(a, b):
            # Historie umgeschrieben: den Commit mit demselben Inhalt suchen
            base = self.git(repo, "merge-base", a, b)
            tree = self.git(repo, "rev-parse", a + "^{tree}")
            for line in self.git(repo, "log", "--first-parent", "--format=%H %T", f"{base}..{b}").splitlines():
                if line.split()[1] == tree:
                    base = line.split()[0]
                    break
        chain = self.git(repo, "rev-list", "--reverse", "--first-parent", f"{base}..{b}", "--", ".",
                         ":(exclude).github", ":(exclude)README*").split()
        return base, chain

    def hunts(self):
        """Bringt jede Suche einen Schritt weiter."""
        busy = sum(h["state"] == "running" for r in self.rounds.values() for h in r.get("hunts", []))
        for r in list(self.rounds.values()):
            for i, h in enumerate(r.get("hunts", [])):
                if h["state"] == "done" or h.get("asked"):
                    continue
                if h["state"] == "waiting":
                    if busy >= self.cfg.max_hunts:
                        continue
                    busy += 1
                with self.db:
                    h["state"] = "running"
                    self.advance(r, i, h)
                    self.save(r)

    def advance(self, r, i, h):
        seen = {(s["uclibc"], s["test"], s["nr"]): s["got"] for s in h["steps"]}
        try:
            what = hunt.plan(tuple(h["good"]), tuple(h["bad"]), seen, self.commits)
        except OSError as e:
            what = "done", {"kind": "unknown", "text": str(e)}
        if what[0] == "need" and len(h["steps"]) >= self.cfg.max_steps:
            what = "done", {"kind": "unknown", "text": f"nach {len(h['steps'])} Messungen aufgegeben"}
        if what[0] == "done":
            res = h["result"] = what[1]
            h["state"] = "done"
            h.pop("left", None)
            if res.get("sha"):
                res["subject"] = self.commit(res["repo"], res["sha"])["subject"]
            print(f"Suche {h['names'][0]} auf {h['target']}: {res}", flush=True)
            return
        (u, t, nr), left = what[1:]
        h["asked"] = True
        if left:
            h["left"] = left
        spec = {"uclibc": u, "test": t, "nr": nr, "hunt": i}
        if h["status"] == "tests":
            spec["only"] = sorted({base_name(n) for n in h["names"]})
        elif h["status"] in ("build", "rootfs"):
            spec["until"] = h["status"]
        self.job(r, h["target"], "hunt", **spec)

    def hunt_result(self, r, spec, result):
        h, status = r["hunts"][spec["hunt"]], result["status"]
        want = h["status"]
        if want == "tests":
            fails = {base_name(n) for n, t in result.get("tests", {}).items() if t[0] == "FAIL"}
            if fails & {base_name(n) for n in h["names"]}:
                got = "bad"
            else:
                # Den Test gab es noch nicht: dann ist der Commit gesucht, der
                # ihn eingeführt hat, davor gilt als grün.
                got = "good" if status in ("pass", "tests", "absent") else "skip"
        elif status == want:
            got = "bad"
        elif status in ("pass", "tests", "absent") or (want, status) == ("build", "rootfs"):
            got = "good"
        else:
            got = "skip"
        h.pop("asked", None)
        h["steps"].append({"uclibc": spec["uclibc"], "test": spec["test"], "nr": spec["nr"], "got": got})
        self.save(r)

    # ------------------------------------------------------------ Befehle

    def commands(self):
        for c in self.db.execute("SELECT * FROM commands ORDER BY id").fetchall():
            cmd = json.loads(c["cmd"])
            print("Befehl:", cmd, flush=True)
            try:
                self.command(cmd)
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as e:
                print("Befehl fehlgeschlagen:", e, flush=True)
            with self.db:
                self.db.execute("DELETE FROM commands WHERE id = ?", (c["id"],))

    def command(self, cmd):
        what = cmd["what"]
        if what == "run":
            shas = []
            for repo, ref in zip(REPOS, (cmd["uclibc"], cmd["test"])):
                if not re.fullmatch("[0-9a-f]{40}", ref):
                    ref = self.git(repo, "ls-remote", "origin", f"refs/heads/{ref}").split()[0]
                self.fetch(repo, ref)
                shas.append(ref)
            trees = self.fetch_trees()
            with self.db:
                self.new_round(*shas, trees=trees, targets=cmd["targets"] or list(self.targets))
        elif what == "stage2":
            r = self.rounds[cmd["round"]]
            if r["state"] == "blocked":
                with self.db:
                    self.start_stage2(r)
        elif what == "abort":
            self.abort(self.rounds[cmd["round"]])
        elif what in ("pause", "resume"):
            with self.db:
                self.set_meta("paused", what == "pause")

    def abort(self, r):
        for j in self.jobs("running", round=r["id"]):
            if self.alive(j):
                os.kill(j["pid"], signal.SIGTERM)       # räumt seinen Prozessbaum selbst ab
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE round = ? AND state = 'queued'", (r["id"],))
            for h in r["hunts"]:
                if h["state"] != "done":
                    h.pop("asked", None)
                    h.update(state="done", result={"kind": "unknown", "text": "abgebrochen"})
            for e in r["targets"].values():
                e.pop("checking", None)
            if r["state"] in ("running", "blocked"):
                self.close(r, "aborted")
            self.db.execute("UPDATE jobs SET kind = 'dropped' WHERE round = ? AND state = 'running'",
                            (r["id"],))
            self.save(r)

    # ------------------------------------------------------------ Dienst

    def clean(self):
        """Alte Arbeitsverzeichnisse löschen, nur die eigenen aus der Datenbank."""
        if time.time() - self.last_clean < 3600:
            return
        self.last_clean = time.time()
        old = time.time() - self.cfg.keep_work
        work = self.cfg.base / "work"
        for j in self.db.execute("SELECT * FROM jobs WHERE state = 'done' AND finished < ? "
                                 "AND out IS NOT NULL", (old,)).fetchall():
            for n in range(j["attempt"] + 1):
                shutil.rmtree(work / f"{j['id']}-{n}-{j['target']}", ignore_errors=True)
            with self.db:
                self.db.execute("UPDATE jobs SET out = NULL WHERE id = ?", (j["id"],))

    def publish(self, now=False):
        for j in self.jobs("running", kind="round"):
            r = self.rounds[j["round"]]
            e = r["targets"].get(j["target"])
            if not e or e["status"] != "running":
                continue
            phase, out = self.phase(j), Path(j["out"])
            if e.get("phase") != phase:
                since = e.get("since", int(time.time()))
                e = r["targets"][j["target"]] = {"status": "running", "phase": phase, "since": since}
            if phase != "vorbereiten":
                e["log"] = self.log_name(r, j["target"])
                self.web.log(e["log"], out)
            observe(e, out)
        waiting = self.db.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0]
        self.web.publish(list(reversed(self.rounds.values())), {"service": {
            "ci": self.version, "paused": bool(self.meta("paused")), "error": self.error or self.update_error,
            "waiting": waiting}}, now)

    def tick(self):
        self.commands()
        self.poll()
        self.reap()
        self.hunts()
        self.stages()
        self.start()
        self.clean()
        self.publish()
