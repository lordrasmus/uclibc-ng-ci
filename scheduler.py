"""Der Ablauf der CI: Pushes erkennen, Runden in zwei Stufen fahren, neues Rot
wiederholen und den Commit dazu suchen.

Alles, was über einen Neustart hinweg gelten muss, steht in state/ci.db. Jeder
Schritt von tick() ist eine Transaktion; geht dabei etwas schief, beendet sich
der Dienst, und systemd startet ihn mit dem letzten gültigen Stand neu.

Gebaut und getestet wird nur auf den Workern (worker.py). Sie melden sich alle
paar Sekunden und bekommen dabei ihre Aufträge, siehe sync().
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

import yaml

import hunt
from ci_state import LOG_SLOTS, compare, entry_of, is_red
from packs import boot_name, pack_name

ROOT = Path(__file__).resolve().parent
REPOS = ("uclibc-ng", "uclibc-ng-test")
IMAGES = ("toolchains", "uclibc-ng-qemu-imgs")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (id TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, round TEXT NOT NULL, target TEXT NOT NULL,
    kind TEXT NOT NULL,             -- round, confirm (neues Rot wiederholen), hunt
    state TEXT NOT NULL,            -- queued, running, done
    spec TEXT NOT NULL,             -- uclibc, test, only, until, hunt, nr
    attempt INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
    started REAL, finished REAL, out TEXT, worker TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY, cmd TEXT NOT NULL);
"""


class Config:
    base = Path("/home/uclibc-ci")
    poll = 30                   # s zwischen zwei Nachfragen bei GitHub
    poll_pushed = 10            # nach einem gemeldeten Push
    poll_quiet = 300            # solange die Webhooks ankommen, nur zur Sicherheit
    poll_inputs = 300           # s zwischen zwei Blicken auf Config, Toolchain, Kernel-Image
    max_hunts = 4               # gleichzeitige Commit-Suchen
    max_red = 12                # so viele rote Targets kommen mit in Stufe 1
    max_steps = 40              # Messungen je Suche
    attempts = 3                # Versuche bei Infrastruktur-Fehlern
    attempt_delay = 120
    full_deadline = 6 * 3600    # so lange darf keine volle Runde fertig werden,
                                # dann lässt sich eine nicht mehr ablösen
    max_runtime = 4 * 3600      # danach gilt ein Target als hängengeblieben
    elsewhere = 120             # s, die ein gescheitertes Target auf einen anderen Worker wartet
    lost_after = 300            # so lange darf ein Worker schweigen, dann laufen
                                # seine Targets woanders neu
    lengths = 480, 1080         # s, bis dahin ist ein Target kurz bzw. mittel, siehe length
    warmup = 15                 # s nach dem Start auf alle Worker warten, sonst zählt ihre Priorität nicht

    def __init__(self, **kw):
        for k, v in kw.items():
            getattr(self, k)
            setattr(self, k, v)


def tokens(path):
    return set(re.split(r"[^a-z0-9_]+", path.removesuffix(".sh").lower()))


MAX_ROUNDS = 300        # so viele fertige Runden bleiben im Speicher


def base_name(test):
    """Name im Testrunner: ohne die Nummer, die parse_log Doppelten gibt."""
    return test.split("#")[0]


class Scheduler:
    def __init__(self, cfg, web, targets=None, stage1=None, version="", pushes=None, workers=None):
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
        if "worker" not in [c["name"] for c in self.db.execute("PRAGMA table_info(jobs)")]:
            self.db.execute("ALTER TABLE jobs ADD COLUMN worker TEXT")
        self.known = workers or (lambda: {})    # siehe api.py
        self.workers = {}               # Name: letzte Meldung, dazu seen
        self.live = {}                  # Job: Fortschritt laut Worker
        self.begin = time.time()
        self.toggle = False
        self.lists = {}                 # Targets je CI-Fassung
        self.candidate = None           # Köpfe beim letzten Nachsehen
        self.pushes, self.hot = pushes, {}      # hot: Repo, bis wann öfter nachsehen
        self.last_inputs, self.candidate_inputs = 0, None
        self.last_poll = self.last_clean = 0
        self.error = self.update_error = None
        self.wanted = self.expected()
        self.import_old()
        # Die letzten 300 und alles, woran noch gearbeitet wird
        self.rounds = {r["id"]: json.loads(r["doc"]) for r in self.db.execute(
            """SELECT * FROM rounds WHERE id IN (SELECT id FROM rounds ORDER BY id DESC LIMIT ?)
               OR id IN (SELECT round FROM jobs WHERE state != 'done')
               OR doc LIKE '%"state": "running"%' OR doc LIKE '%"state": "waiting"%' ORDER BY id""", (MAX_ROUNDS,))}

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
        self.web.changed.add(r["id"])

    def newest(self):
        """Neueste automatische Runde."""
        return next((r for r in reversed(self.rounds.values()) if not r.get("manual")), None)

    def active(self):
        return [r for r in self.rounds.values() if r["state"] == "running"]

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

    def head(self, repo, ref):
        out = self.git(repo, "ls-remote", "origin", f"refs/heads/{ref}", timeout=20).split()
        if not out:
            raise ValueError(f"{repo} hat keinen Branch {ref}")
        return out[0]

    def home(self, r):
        """Die CI-Fassung, mit der die Runde begann: nach einem Selbst-Update
        sollen ihre übrigen Targets und die Suche genauso messen."""
        d = self.cfg.base / "versions" / r.get("ci", "-")
        return d if r.get("ci") and d.is_dir() else ROOT

    def target_list(self, r):
        d = self.home(r)
        if d == ROOT:
            return self.targets
        if d not in self.lists:
            self.lists[d] = yaml.safe_load((d / "targets.yml").read_text())
        return self.lists[d]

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
        pushed = self.pushes.take() if self.pushes else set()
        for repo in pushed:
            print("Push gemeldet:", repo, flush=True)
            # git kann dem Webhook um Sekunden nachhinken
            self.hot[repo] = time.time() + 60
        if pushed & set(REPOS):
            self.last_poll = 0
        if pushed & set(IMAGES):
            self.last_inputs = 0
        if time.time() - self.last_poll < self.poll_gap():
            return
        try:
            heads = [self.head(repo, "master") for repo in REPOS]
            same, self.candidate = heads == self.candidate, heads
            if same and heads != self.meta("seen"):
                self.changed(heads)
            self.error = None
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            # Netz oder GitHub weg: beim nächsten Mal wieder versuchen
            self.error = f"{time.strftime('%d.%m. %H:%M')} UTC: {e}"[:300]
            print(self.error, flush=True)
        self.last_poll = time.time()

    def poll_gap(self):
        if not self.pushes:
            return self.cfg.poll
        if self.is_hot(*REPOS) or self.candidate != self.meta("seen"):
            return self.cfg.poll_pushed
        return self.cfg.poll_quiet

    def is_hot(self, *repos):
        return any(self.hot.get(r, 0) > time.time() for r in repos)

    def changed(self, heads):
        for repo, sha in zip(REPOS, heads):
            self.fetch(repo, sha)
        last = self.newest()
        try:
            paths = self.paths(last, heads) if last else None
        except OSError:
            paths = None    # der letzte Stand ist nach einem Force-Push weg
        # Nur Workflows oder README geändert: nichts zu testen
        if paths and all(p.startswith((".github/", "README")) for p in paths):
            with self.db:
                self.set_meta("seen", heads)
            return
        trees = self.fetch_trees()
        with self.db:
            self.new_round(*heads, trees=trees, paths=paths or [])
            self.set_meta("seen", heads)

    def tree_file(self, name):
        return self.state / "trees" / Path(name).name

    def inputs(self, trees):
        """Je Target, wovon sein Ergebnis außer den beiden Repos abhängt. Was es
        noch nicht gibt (Config schon da, Toolchain noch nicht), fehlt."""
        trees, out = json.loads(self.tree_file(trees).read_text()), {}
        tc, img = (trees[r][1] for r in IMAGES)

        def digest(*x):
            return hashlib.sha1(json.dumps(x, sort_keys=True).encode()).hexdigest()[:10]
        for t, c in self.targets.items():
            f = ROOT / "configs" / c.get("config_file", "-")
            chain, kernel = c.get("toolchain"), c.get("qemu_kernel")
            if chain and chain + ".tar.xz" not in tc or kernel and kernel not in img:
                continue
            out[t] = {"config": digest(c, f.read_text() if f.is_file() else ""),
                      "toolchain": digest(tc.get(f"{chain}.tar.xz")),
                      # Kernelquellen liegen nur ausnahmsweise bei den Toolchains
                      "kernel": digest(img.get(kernel), tc.get(f"linux-{c.get('kernel_vers')}.tar.xz"))}
        return out

    def check_inputs(self):
        """Hat sich eine Config, Toolchain oder ein Kernel-Image geändert, eine
        Runde nur mit den betroffenen Targets. Läuft schon eine Runde, danach."""
        if time.time() - self.last_inputs < self.cfg.poll_inputs:
            return
        heads = self.meta("seen")
        if not heads or self.candidate != heads:
            return                      # erst die Pushes in die beiden Repos
        self.last_inputs = time.time()
        if any(not r.get("manual") for r in self.active()):
            self.candidate_inputs = None
            return
        try:
            trees = self.fetch_trees()
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            print("Toolchains und Images:", e, flush=True)
            return
        now, old = self.inputs(trees), self.meta("inputs")
        if old is None:                 # erster Start mit dieser Prüfung
            last = self.newest()
            old = self.inputs(last["trees"] if last and self.tree_file(last["trees"]).exists() else trees)
            with self.db:
                self.set_meta("inputs", old)
        why = {t: [k for k in v if v[k] != old.get(t, {}).get(k)] for t, v in now.items()}
        why = {t: ks for t, ks in why.items() if ks}
        # Zweimal dasselbe abwarten: Image und qemu_cmd liegen in zwei Repos und
        # kommen kurz nacheinander.
        same, self.candidate_inputs = self.candidate_inputs == (why, now), (why, now)
        if why and same:
            with self.db:
                self.new_round(*heads, trees=trees, why=why)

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
                                "refs/heads/main"], stdout=subprocess.PIPE, text=True, timeout=20)
            if not p.stdout:
                raise OSError(f"{repo}: Stand nicht lesbar")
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
        return name

    # ------------------------------------------------------------ Runden

    def commit(self, repo, sha):
        return {"sha": sha, "subject": self.git(repo, "log", "-1", "--format=%s", sha)}

    def seconds(self, target):
        for r in reversed(self.rounds.values()):
            s = r["targets"].get(target, {}).get("seconds")
            if s and r["targets"][target]["status"] in ("pass", "tests"):
                return s
        return 1200

    def scale(self):
        """Der Worker, an dem die Länge der Targets gemessen wird"""
        known = self.known()
        return max(known, key=lambda n: known[n].get("priority", 0), default=None)

    def took(self, target):
        """Dauer auf scale(), der mittlere der bekannten Läufe, oder None"""
        ref = self.scale()
        runs = (r["targets"].get(target, {}) for r in self.rounds.values())
        # Ohne worker: von früher, als es nur diesen einen gab
        own = sorted(e["seconds"] for e in runs if e.get("seconds") and e["status"] in ("pass", "tests")
                     and e.get("worker", ref) == ref)
        return own[len(own) // 2] if own else None

    def length(self, target):
        """1 kurz, 2 mittel, 3 lang oder noch nie gemessen, Grenzen in lengths"""
        return 1 + sum((self.took(target) or 1e9) > s for s in self.cfg.lengths)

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
                if not r.get("manual") and t in self.targets and (e["status"] == "pass" or is_red(e)):
                    last.setdefault(t, e)
        return sorted((t for t, e in last.items() if is_red(e)), key=self.seconds)[:self.cfg.max_red]

    def new_round(self, uclibc, test, trees, paths=(), targets=None, why=None):
        """targets: von Hand, nur diese. why: nur diese, {Target: [was sich änderte]}."""
        now = time.time()
        rid = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        while rid <= next(reversed(self.rounds), ""):   # auch wenn die Uhr zurücksprang
            now += 1
            rid = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        first = targets or sorted(why or ()) or self.first_stage(paths)
        last = next(reversed(self.rounds.values()), {})
        r = {"id": rid, "state": "running", "started": int(now), "stage": 1,
             "stage1": first, "ci": self.version, "trees": trees,
             "uclibc": self.commit("uclibc-ng", uclibc), "test": self.commit("uclibc-ng-test", test),
             "slot": (last.get("slot", -1) + 1) % LOG_SLOTS, "hunts": [],
             "targets": {t: {"status": "queued"} for t in first}}
        if targets:
            r["manual"] = True
        else:
            now = self.inputs(trees)
            self.set_meta("inputs:" + rid, now)
            if why:
                r["partial"] = why
                self.set_meta("inputs", {**self.meta("inputs", {}), **{t: now[t] for t in why}})
            else:
                self.set_meta("inputs", now)
                self.supersede()
        self.rounds[rid] = r
        for t in first:
            self.job(r, t, "round", uclibc=uclibc, test=test)
        self.save(r)
        print(f"Runde {rid}: uClibc-ng {uclibc[:12]}, Test {test[:12]}, "
              f"{'geändert: ' + str(why) if why else f'Stufe 1 mit {len(first)} Targets'}", flush=True)
        return r

    def supersede(self):
        """Eine neue Runde löst die alten ab: was läuft, wird fertig, was wartet,
        entfällt. Wurde schon lange keine volle Runde mehr fertig, darf eine
        alte zu Ende laufen, sonst käme bei vielen Pushes nie eine durch."""
        overdue = time.time() - self.meta("last_full", 0) > self.cfg.full_deadline
        old = [r for r in self.active() if not r.get("manual") and not r.get("superseded")]
        full = [r for r in old if not r.get("partial")]
        if overdue and full and not any(r.get("protected") for r in full):
            full[0]["protected"] = True
            self.save(full[0])
        for r in old:
            if r.get("protected"):
                continue
            r["superseded"] = True
            # Auch das Wiederholen entfällt, das macht die neue Runde: sie
            # nimmt die roten Targets mit.
            for j in self.jobs("queued", round=r["id"]):
                if j["kind"] == "confirm":
                    self.unchecked(r["targets"][j["target"]])
                if j["kind"] != "hunt":
                    self.db.execute("DELETE FROM jobs WHERE id = ?", (j["id"],))
            for t, e in list(r["targets"].items()):
                if e["status"] == "queued":
                    del r["targets"][t]
            self.save(r)

    @staticmethod
    def unchecked(e):
        if e.pop("checking", None):
            e["unchecked"] = True

    def start_stage2(self, r):
        r["stage"] = 2
        for t in self.target_list(r):
            if t not in r["targets"]:
                r["targets"][t] = {"status": "queued"}
                self.job(r, t, "round", uclibc=r["uclibc"]["sha"], test=r["test"]["sha"])
        self.save(r)
        print(f"Runde {r['id']}: Stufe 2", flush=True)

    def stages(self):
        for r in self.active():
            es = r["targets"].values()
            more = r["stage"] == 1 and not (r.get("manual") or r.get("partial") or r.get("superseded"))
            # Stufe 2 füllt auf, sobald aus Stufe 1 alles gestartet ist. Sonst
            # steht der Rechner still, bis der letzte lange Testlauf durch ist.
            if any(e["status"] in (("queued",) if more else ("queued", "running")) for e in es):
                continue
            if not more and any(e.get("checking") for e in es):
                continue
            with self.db:
                if more:        # auch wenn Stufe 1 rot ist
                    self.start_stage2(r)
                elif r.get("superseded") and set(self.target_list(r)) - set(r["targets"]):
                    self.close(r, "superseded")
                else:
                    self.close(r, "done")
                    if not r.get("manual") and not r.get("partial"):
                        self.set_meta("last_full", time.time())
                self.save(r)

    # ------------------------------------------------------------ Aufträge

    def order(self, j):
        """Reihenfolge der Schlange: neues Rot klären, Stufe 1, Commit-Suche,
        Stufe 2. Lange Targets zuerst, damit am Ende keines nachläuft."""
        r = self.rounds[j["round"]]
        rank = {"confirm": 0, "hunt": 2}.get(j["kind"], 1 if r["stage"] == 1 else 3)
        # Jeder zweite Start gehört der geschützten Runde, sonst kämen ihr bei
        # vielen Pushes immer neue Stufen 1 zuvor.
        if self.toggle and r.get("protected") and j["kind"] == "round":
            rank = -1
        return rank, -self.seconds(j["target"]), j["id"]

    def free(self, name):
        """Aufträge, die dieser Worker übernehmen darf. Neues Rot und die Suche
        nach dem Commit gehören auf die Rechner mit "reference", solange einer
        davon da ist: auf einem langsamen kann ein Timeout wie ein Fehler aussehen."""
        ready = [j for j in self.jobs("queued") if j["not_before"] <= time.time()]
        known = self.known()
        if time.time() - self.begin < self.cfg.warmup and set(known) - set(self.workers):
            return []
        if not known.get(name, {}).get("reference") and any(
                w.get("reference") and self.here(n) for n, w in known.items()):
            ready = [j for j in ready if j["kind"] == "round"]
        # Was hier an der Umgebung scheiterte, soll erst einmal ein anderer versuchen
        if any(n != name and self.here(n) for n in known):
            ready = [j for j in ready if j["worker"] != name or time.time() - j["not_before"] > self.cfg.elsewhere]
        # Wer eine höhere Priorität hat, bekommt zuerst; die anderen nur, wofür dort
        # kein Platz mehr ist
        prio = known.get(name, {}).get("priority", 0)
        better = sum(self.workers[n]["room"] for n, w in known.items()
                     if w.get("priority", 0) > prio and self.here(n))
        if len(ready) <= better:
            return []
        # Ein langsamer Rechner hält mit einem langen Target die ganze Runde auf
        # Neue Targets zuerst dorthin, wo ihre Länge gemessen wird
        ref = self.scale()
        if name != ref and self.here(ref):
            ready = [j for j in ready if self.took(j["target"])]
        mine = known.get(name, {}).get("max_length", 3)
        most = max([w.get("max_length", 3) for n, w in known.items() if self.here(n)], default=3)
        return [j for j in ready if not mine < self.length(j["target"]) <= most]

    def here(self, name):
        return time.time() - self.workers.get(name, {}).get("seen", 0) < self.cfg.lost_after

    def assign(self, name):
        """Der nächste Auftrag für den Worker, oder None."""
        while ready := self.free(name) if not self.meta("paused") else []:
            j = min(ready, key=self.order)
            self.toggle = not self.toggle
            r = self.rounds[j["round"]]
            with self.db:
                if j["kind"] == "confirm" and not self.missing(r, j["target"]):
                    # Inzwischen hat ein anderes Target denselben Fehler bestätigt
                    self.db.execute("DELETE FROM jobs WHERE id = ?", (j["id"],))
                    self.confirmed(r, j["target"])
                    continue
                self.db.execute("UPDATE jobs SET state = 'running', worker = ?, started = ? WHERE id = ?",
                                (name, time.time(), j["id"]))
                if j["kind"] == "round":
                    r["targets"][j["target"]] = {"status": "running", "phase": "vorbereiten",
                                                 "worker": name, "since": int(time.time())}
                    self.save(r)
            return j

    @staticmethod
    def key(j):
        return f"{j['id']}-{j['attempt']}"

    def spec(self, j):
        """Der Auftrag für den Worker."""
        r, spec = self.rounds[j["round"]], json.loads(j["spec"])
        auto = j["kind"] == "round" and not r.get("manual")
        return {"key": self.key(j), "target": j["target"], "uclibc": spec["uclibc"], "test": spec["test"],
                "only": spec.get("only"), "until": spec.get("until"), "trees": Path(r["trees"]).name,
                "ci": self.home(r).name, "cpus": self.cpus.get(j["target"], 1), "packs": auto,
                "max_runtime": self.cfg.max_runtime,
                "log": self.log_name(r, j["target"]) if j["kind"] == "round" else None}

    def sync(self, name, report):
        """Meldung eines Workers. Maßgeblich ist immer die Datenbank: was er nicht
        kennt, bekommt er (noch einmal), was sie nicht kennt, soll er lassen."""
        self.workers[name] = {**{k: report.get(k) for k in ("cpu", "ram", "model", "load", "cores", "room", "error", "ci")},
                              "seen": time.time()}
        mine = {self.key(j): j for j in self.jobs("running", worker=name)}
        done, stop, start = {}, [], []
        for key, got in report["jobs"].items():
            j = mine.pop(key, None)
            if j and "result" in got:
                with self.db:
                    self.finished(j, got["result"], name)
                self.live.pop(j["id"], None)
            elif j:
                self.live[j["id"]] = got
            if "result" in got:
                done[key] = [n for (k, n), w in self.wanted.items() if k == key and w["worker"] == name]
            elif not j:
                stop.append(key)
        start += [self.spec(j) for j in mine.values()]      # die Antwort ging verloren
        if not start:
            # Nacheinander, damit nicht alle zugleich entpacken; große Rechner mehrere
            for _ in range(min(report["room"], self.known().get(name, {}).get("starts", 1))):
                j = self.assign(name)
                if not j:
                    break
                start.append(self.spec(j))
                self.workers[name]["room"] -= 1
        self.workers[name]["running"] = len(self.jobs("running", worker=name))
        return {"done": done, "stop": stop, "start": start, "ci": self.version,
                "limits": self.known().get(name, {}).get("limits", {})}

    def lost(self):
        """Targets von Workern, die sich nicht mehr melden, neu einreihen."""
        for j in self.jobs("running"):
            seen = self.workers.get(j["worker"], {}).get("seen", self.begin)
            if time.time() - seen > self.cfg.lost_after:
                self.live.pop(j["id"], None)
                with self.db:
                    self.finished(j, {"target": j["target"], "status": "infra",
                                      "total_seconds": round(time.time() - j["started"]),
                                      "reason": f"{j['worker']} meldet sich nicht mehr"}, j["worker"])

    # ------------------------------------------------------------ Dateien

    def expected(self):
        """{(key, Name): ...} aller Dateien, die ein Worker noch hochladen soll."""
        return {(d["key"], k[5:]): d for k, d in ((r["key"], json.loads(r["value"])) for r in
                self.db.execute("SELECT * FROM meta WHERE key LIKE 'file:%'")) if not d["done"]}

    def want_files(self, j, r, worker):
        """Das Rootfs nach jeder Runde, denn die Tests stecken darin; das große
        Devel-Package nur, wenn uClibc-ng, Config, Toolchain oder Kernel-Image neu
        sind. Eine ältere Runde kann später fertig werden und darf nichts Neueres
        ersetzen."""
        t = j["target"]
        inputs = self.meta("inputs:" + r["id"], {}).get(t, {})
        for name, state in ((boot_name(t, self.target_list(r)[t]), r["id"]),
                            (pack_name(t), " ".join([r["uclibc"]["sha"], *inputs.values()]))):
            old = self.meta("file:" + name)
            if old and (old["round"] > r["id"] or old["done"] and old["state"] == state):
                continue
            self.set_meta("file:" + name, {"key": self.key(j), "worker": worker, "round": r["id"],
                                           "state": state, "done": False})
        self.wanted = self.expected()

    def file_arrived(self, key, name):
        d = self.meta("file:" + name)
        if d and d["key"] == key:
            with self.db:
                self.set_meta("file:" + name, dict(d, done=True))
                self.wanted = self.expected()

    def finished(self, j, result, worker):
        r, target = self.rounds[j["round"]], j["target"]
        if result["status"] == "infra" and j["attempt"] + 1 < self.cfg.attempts \
                and not (j["kind"] != "hunt" and r.get("superseded")):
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
            self.round_result(r, target, result, worker)
            if result.get("devel_pack") == "ok" and not r.get("manual"):
                self.want_files(j, r, worker)
        elif j["kind"] == "confirm":
            self.confirm_result(r, target, json.loads(j["spec"]), result)
        else:
            self.hunt_result(r, json.loads(j["spec"]), result)

    # ------------------------------------------------------------ Ergebnisse

    def log_name(self, r, target):
        return f"{r['slot']:02d}-{target}.log"

    def last(self, r, target):
        """Letztes Ergebnis des Targets vor dieser Runde."""
        return next((o["targets"][target] for i, o in reversed(self.rounds.items())
                     if i < r["id"] and not o.get("manual")
                     and o["targets"].get(target, {}).get("status") in ("pass", "tests")), {})

    def compare(self, r, target):
        # Runden von Hand testen beliebige Stände, die sagen über die Reihe der
        # Pushes nichts
        old = [o for i, o in reversed(self.rounds.items()) if i < r["id"] and not o.get("manual")]
        compare(r["targets"][target], {"round": r["id"], "uclibc": r["uclibc"]["sha"],
                                       "test": r["test"]["sha"]}, old, target)

    def round_result(self, r, target, result, worker):
        e = r["targets"][target] = {**entry_of(result), "worker": worker}
        if result["status"] != "infra" or result.get("seconds"):
            e["log"] = self.log_name(r, target)
        self.judge(r, target)
        self.save(r)

    def judge(self, r, target):
        """Vergleicht mit früher und lässt neues Rot wiederholen."""
        e = r["targets"][target]
        self.compare(r, target)
        if is_red(e) and e.get("new") and not r.get("manual"):
            if r.get("superseded"):
                e["unchecked"] = True           # klärt die neue Runde
            elif e["status"] in ("build", "rootfs"):
                self.confirmed(r, target)       # Bauen ist kein Zufall
            else:
                e["checking"] = True
                only = sorted({base_name(n) for n in e["new"]}) if e["status"] == "tests" else []
                self.job(r, target, "confirm", uclibc=r["uclibc"]["sha"], test=r["test"]["sha"],
                         only=only)

    def confirm_result(self, r, target, spec, result):
        e, status = r["targets"][target], result["status"]
        if r.get("superseded") or status in ("infra", "build", "rootfs", "absent") \
                or e["status"] == "tests" and status == "suite":
            self.unchecked(e)               # sagt nichts, die nächste Runde klärt es
            self.save(r)
            return
        if e["status"] == "suite" and status != "suite":
            # Diesmal lief die Suite durch: ab jetzt gilt dieses Ergebnis
            new = entry_of(result)
            new.update({k: e[k] for k in ("log", "devel_pack", "worker") if k in e}, flaky=["suite"])
            r["targets"][target] = new
            self.judge(r, target)
            self.save(r)
            return
        e.pop("checking", None)
        if e["status"] == "tests" and status in ("pass", "tests"):
            good, bad = ({base_name(n) for n, t in result["tests"].items() if t[0] == s}
                         for s in ("PASS", "FAIL"))
            flaky = [n for n in e["new"] if base_name(n) in good - bad]
            # Allein grün, aber beim letzten Mal war es genauso: dann ist es
            # kein Zufall, sondern der Test scheitert nur im vollen Lauf.
            again = set(self.last(r, target).get("flaky", []))
            e["full_only"] = [n for n in flaky if n in again]
            if not e["full_only"]:
                del e["full_only"]
            flaky = [n for n in flaky if n not in again]
            if flaky:
                e["flaky"] = e.get("flaky", []) + flaky
                e["fails"] = [n for n in e["fails"] if n not in flaky]
                e["counts"] = [e["counts"][0] + len(flaky), e["counts"][1] - len(flaky), e["counts"][2]]
                e["reason"] = f"{e['counts'][1]} Tests fehlgeschlagen"
                if not e["fails"]:
                    e["status"] = "pass"
                    del e["reason"]
                for k in ("new", "red_since", "fixed"):
                    e.pop(k, None)
                self.compare(r, target)
        if is_red(e) and e.get("new"):
            self.confirmed(r, target)
        self.save(r)

    # ------------------------------------------------------------ Commit-Suche

    def missing(self, r, target):
        """Neues Rot dieses Targets, nach dem noch keine Suche läuft. Sucht
        schon ein anderes Target danach, genügt das."""
        e = r["targets"][target]
        have = {base_name(n) for h in r["hunts"] if h["status"] == e["status"] for n in h["names"]}
        return [n for n in e.get("new", []) if base_name(n) not in have
                and n not in e.get("full_only", [])]

    def confirmed(self, r, target):
        e = r["targets"][target]
        e.pop("checking", None)
        names = self.missing(r, target)
        for h in r["hunts"]:
            if h["status"] == e["status"] and set(h["names"]) & set(e["new"]) and target not in h["targets"]:
                h["targets"].append(target)
        good = next((g["good"] for g in e["red_since"] if set(g["names"]) & set(names)), None)
        if names and good:
            r["hunts"].append({
                "names": names, "status": e["status"], "target": target, "targets": [target],
                "good": [good["uclibc"], good["test"]],
                "bad": [r["uclibc"]["sha"], r["test"]["sha"]], "state": "waiting", "steps": []})
        self.save(r)

    def commits(self, repo, a, b):
        """Siehe hunt.plan. Ohne reine CI-Änderungen."""
        if a is None:
            parents = self.git(repo, "rev-list", "--parents", "-n", "1", b).split()[1:]
            if len(parents) < 2:
                return None
            base, end = self.git(repo, "merge-base", *parents[:2]), parents[1]
        else:
            base, end = a, b
            p = subprocess.run(["git", "-C", str(self.cfg.base / repo), "merge-base",
                                "--is-ancestor", a, b], stderr=subprocess.DEVNULL)
            if p.returncode:
                # Historie umgeschrieben: den Commit mit demselben Inhalt suchen
                base = self.git(repo, "merge-base", a, b)
                tree = self.git(repo, "rev-parse", a + "^{tree}")
                for line in self.git(repo, "log", "--first-parent", "--reverse", "--format=%H %T",
                                     f"{base}..{b}").splitlines():
                    if line.split()[1] == tree:
                        base = line.split()[0]
                        break
        chain = self.git(repo, "rev-list", "--reverse", "--first-parent", f"{base}..{end}", "--", ".",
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
        """Jeder rote Test wird für sich beurteilt, aber alle teilen sich die
        Messungen: ein Lauf sagt über jeden etwas."""
        need, found, cache = None, {}, {}

        def commits(*args):
            if args not in cache:
                cache[args] = self.commits(*args)
            return cache[args]
        for name in sorted({base_name(n) for n in h["names"]}):
            seen = {(s["uclibc"], s["test"], s["nr"]): "skip" if s["got"] == "skip" else
                    "bad" if name in s["bad"] else "good" for s in h["steps"]
                    if name in s.get("only", [name])}
            try:
                what = hunt.plan(tuple(h["good"]), tuple(h["bad"]), seen, commits)
            except OSError as e:
                what = "done", {"kind": "unknown", "text": str(e)}
            if what[0] == "need" and len(h["steps"]) >= self.cfg.max_steps:
                what = "done", {"kind": "unknown", "text": f"nach {len(h['steps'])} Messungen aufgegeben"}
            if what[0] == "done":
                found[name] = what[1]
            elif not need:
                need = what
        if need:
            (u, t, nr), left = need[1:]
            h["asked"] = True
            if left:
                h["left"] = left
            spec = {"uclibc": u, "test": t, "nr": nr, "hunt": i}
            if h["status"] == "tests":
                spec["only"] = sorted({base_name(n) for n in h["names"]} - set(found))
            elif h["status"] in ("build", "rootfs"):
                spec["until"] = h["status"]
            self.job(r, h["target"], "hunt", **spec)
            return
        h["state"] = "done"
        h.pop("left", None)
        groups = {}
        for name, res in found.items():
            names = [n for n in h["names"] if base_name(n) == name]
            before = res.pop("before", None)
            if res.get("sha"):
                res["subject"] = self.commit(res["repo"], res["sha"])["subject"]
                # Den Test gab es vorher nicht: der Commit hat ihn eingeführt
                key = "uclibc" if res["repo"] == "uclibc-ng" else "test"
                if any(s[key] == before and name in s.get("absent", []) for s in h["steps"]):
                    res["new_test"] = True
            groups.setdefault(json.dumps(res, sort_keys=True), dict(res, names=[]))["names"] += names
        h["results"] = list(groups.values())
        print(f"Suche auf {h['target']}: {h['results']}", flush=True)

    def hunt_result(self, r, spec, result):
        h, status = r["hunts"][spec["hunt"]], result["status"]
        want, got, bad, absent = h["status"], "ok", [], []
        if want == "tests":
            # Wo es den Test noch nicht gab, gilt er als grün: gesucht ist dann
            # der Commit, der ihn eingeführt hat.
            if status in ("pass", "tests"):
                bad = sorted({base_name(n) for n, t in result["tests"].items() if t[0] == "FAIL"})
                absent = sorted(set(spec["only"]) - {base_name(n) for n in result["tests"]})
            elif status == "absent":
                absent = spec["only"]
            else:
                got = "skip"
        elif status == want:
            bad = [want]
        elif status not in ("pass", "tests", "absent") and (want, status) != ("build", "rootfs"):
            got = "skip"
        h.pop("asked", None)
        step = {"uclibc": spec["uclibc"], "test": spec["test"], "nr": spec["nr"], "got": got, "bad": bad}
        if "only" in spec:
            step["only"] = spec["only"]
        if absent:
            step["absent"] = absent
        h["steps"].append(step)
        self.save(r)

    # ------------------------------------------------------------ Befehle

    def commands(self):
        """Jeder Befehl verschwindet in derselben Transaktion, in der er wirkt."""
        for c in self.db.execute("SELECT * FROM commands ORDER BY id").fetchall():
            cmd = json.loads(c["cmd"])
            print("Befehl:", cmd, flush=True)
            try:
                act = self.command(cmd)
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as e:
                print("Befehl fehlgeschlagen:", e, flush=True)
                act = lambda: None
            with self.db:
                act()
                self.db.execute("DELETE FROM commands WHERE id = ?", (c["id"],))

    def command(self, cmd):
        """Bereitet vor, was schiefgehen kann, und liefert den Rest als Funktion."""
        what = cmd["what"]
        if what == "run":
            shas = []
            for repo, ref in zip(REPOS, (cmd["uclibc"], cmd["test"])):
                if not re.fullmatch("[0-9a-f]{40}", ref):
                    ref = self.head(repo, ref)
                self.fetch(repo, ref)
                shas.append(ref)
            trees = self.fetch_trees()
            return lambda: self.new_round(*shas, trees=trees, targets=cmd["targets"] or list(self.targets))
        if what == "abort":
            r = self.rounds[cmd["round"]]
            return lambda: self.abort(r)
        if what in ("pause", "resume"):
            return lambda: self.set_meta("paused", what == "pause")
        raise ValueError(f"unbekannter Befehl {what}")

    def abort(self, r):
        # Die Worker erfahren es bei ihrer nächsten Meldung
        self.db.execute("DELETE FROM jobs WHERE round = ? AND state = 'queued'", (r["id"],))
        self.db.execute("UPDATE jobs SET state = 'done', finished = ? WHERE round = ? AND state = 'running'",
                        (time.time(), r["id"]))
        for h in r.get("hunts", []):
            if h["state"] != "done":
                h.pop("asked", None)
                h.update(state="done", results=[{"kind": "unknown", "text": "abgebrochen",
                                                 "names": h["names"]}])
        for e in r["targets"].values():
            self.unchecked(e)
        if r["state"] == "running":
            self.close(r, "aborted")
        self.save(r)

    # ------------------------------------------------------------ Dienst

    def clean(self):
        """Einmal je Stunde: fertige Runden aus dem Speicher; täglich eine Kopie der
        Datenbank, die letzten sieben bleiben."""
        if time.time() - self.last_clean < 3600:
            return
        self.last_clean = time.time()
        self.backup()
        need = {j["round"] for s in ("queued", "running") for j in self.jobs(s)}
        for rid, r in list(self.rounds.items())[:-MAX_ROUNDS]:
            if rid not in need and r["state"] != "running" and rid not in self.web.changed \
                    and all(h["state"] == "done" for h in r.get("hunts", [])):
                del self.rounds[rid]
                with self.db:
                    self.db.execute("DELETE FROM meta WHERE key = ?", ("inputs:" + rid,))

    def backup(self):
        d = self.state / "backup"
        d.mkdir(exist_ok=True)
        f = d / time.strftime("ci-%Y%m%d.db")
        if not f.exists():
            part = f.with_suffix(".part")
            part.unlink(missing_ok=True)
            # Eigene Verbindung: aus der mit einer offenen Änderung wartete es ewig
            src, dst = sqlite3.connect(self.state / "ci.db"), sqlite3.connect(part)
            src.backup(dst)
            src.close()
            dst.close()
            part.rename(f)
            for old in sorted(d.glob("ci-*.db"))[:-7]:
                old.unlink()

    def publish(self, now=False):
        if not now and not self.web.due():
            return
        for j in self.jobs("running", kind="round"):
            r, got = self.rounds[j["round"]], self.live.get(j["id"])
            e = r["targets"].get(j["target"])
            if not e or e["status"] != "running" or not got:
                continue
            e = r["targets"][j["target"]] = {"status": "running", "worker": j["worker"],
                                             "since": e.get("since", int(time.time())), **got}
            if got["phase"] != "vorbereiten":
                e["log"] = self.log_name(r, j["target"])
        waiting = self.db.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0]
        self.web.publish(list(reversed(self.rounds.values())), {"workers": self.worker_list(), "lengths": {t: self.length(t) for t in self.targets}, "service": {
            "ci": self.version, "paused": bool(self.meta("paused")),
            "error": self.error or self.update_error or self.worker_error(waiting), "waiting": waiting}})

    def worker_list(self):
        """Alle angemeldeten, auch die sich noch nie gemeldet haben, nach Priorität."""
        known = self.known()
        return {n: {"priority": known[n].get("priority", 0), "max_length": known[n].get("max_length", 3), "seen": None, "running": 0, **self.workers.get(n, {})}
                for n in sorted(known, key=lambda n: (-known[n].get("priority", 0), n))}

    def worker_error(self, waiting):
        bad = [f"{n}: {w['error']}" for n, w in self.workers.items() if w["error"] and self.here(n)]
        bad += [f"{n} meldet sich nicht" for n, w in self.workers.items() if not self.here(n)]
        if waiting and not any(map(self.here, self.workers)) and time.time() - self.begin > 60:
            bad.append("kein Worker da")
        return "; ".join(dict.fromkeys(bad)) or None

    def tick(self):
        self.commands()
        self.poll()
        self.check_inputs()
        self.lost()
        self.hunts()
        self.stages()
        self.clean()
        self.publish()
