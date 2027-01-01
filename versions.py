"""Die Fassungen dieses Repos auf einem Rechner: jede liegt in versions/<sha>,
"current" zeigt auf die gültige. Laufende Targets behalten ihre alte."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
URL = "https://github.com/lordrasmus/uclibc-ng-ci.git"


class Versions:
    def __init__(self, base, url=URL):
        self.base, self.dir, self.repo, self.url = base, base / "versions", base / "uclibc-ng-ci.git", url
        self.bad = None         # diese Fassung taugt nichts

    def git(self, *args):
        if not self.repo.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(self.repo)], check=True)
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, timeout=60,
                              stdout=subprocess.PIPE, text=True,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout.strip()

    def newest(self):
        return self.git("ls-remote", self.url, "refs/heads/master").split()[0]

    def get(self, sha):
        """Verzeichnis der Fassung, notfalls geholt."""
        d = self.dir / sha
        if d.is_dir():
            return d
        self.git("fetch", "-q", self.url, f"{sha}:refs/ci/{sha}")
        part = self.dir / (sha + ".part")
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir(parents=True)
        self.git("--work-tree", str(part), "checkout", "-q", "-f", sha, "--", ".")
        part.rename(d)
        return d

    def switch(self, sha, used, *checks):
        """True, wenn ab jetzt eine andere Fassung gilt als die, die gerade läuft.
        checks: Aufrufe in der neuen, die gelingen müssen. used: noch gebraucht."""
        if ROOT.parent != self.dir or sha in (self.bad, ROOT.name):
            return False
        try:
            new = self.get(sha)
            self.bad = sha          # bis alles geklappt hat
            for cmd in checks:
                exe = cmd[0] if cmd[0].startswith("/") else str(new / cmd[0])
                p = subprocess.run([exe, *cmd[1:]], cwd=new, timeout=600, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if p.returncode:
                    print(p.stdout, flush=True)
                    return False
        except (OSError, subprocess.SubprocessError) as e:
            if isinstance(e, subprocess.TimeoutExpired):
                self.bad = None     # Netz oder Last, nächstes Mal nochmal
            print("Selbst-Update:", e, flush=True)
            return False
        link = self.base / "current.part"
        link.unlink(missing_ok=True)
        link.symlink_to(new)
        link.rename(self.base / "current")
        for d in self.dir.iterdir():
            if d.name not in {*used, sha, ROOT.name}:
                shutil.rmtree(d, ignore_errors=True)
        print("neue Fassung", sha, flush=True)
        return True
