"""Lädt die Devel-Packages für uc_devel auf den Webserver.

run_target legt sie als devel_packs/devel_pack_<target>.tar ab, die Startzeit
der Runde daneben in .seq. Hochgeladen wird wie bisher nur für einen neuen Stand
von uClibc-ng, nicht für jede Änderung an den Tests: in .sent steht der Stand,
der auf dem Server liegt. Was liegen bleibt, holt der nächste Durchgang nach.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

UPLOAD = [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py")]
RETRY = 3600


class Packs:
    def __init__(self, base, key=None, command=UPLOAD):
        self.dir, self.log = base / "devel_packs", base / "state/packs.log"
        self.key, self.command = key, command
        self.proc = self.current = None
        self.last = 0
        self.failed = {}        # Paket: wann wieder versuchen

    @property
    def error(self):
        if self.failed:
            return "Upload fehlgeschlagen, siehe state/packs.log: " + ", ".join(sorted(self.failed))

    def pending(self, rounds, targets):
        """(Paket, uClibc-SHA) des nächsten, das auf dem Server veraltet ist."""
        shas = {str(r.get("started")): r["uclibc"]["sha"] for r in rounds if not r.get("manual")}
        for t in targets:
            pack = self.dir / f"devel_pack_{t}.tar"
            try:
                sha = shas.get((self.dir / (pack.name + ".seq")).read_text())
            except OSError:
                continue
            sent = self.dir / (pack.name + ".sent")
            if sha and pack.exists() and not (sent.exists() and sent.read_text() == sha):
                if time.monotonic() >= self.failed.get(pack.name, 0):
                    return pack, sha
            else:
                self.failed.pop(pack.name, None)

    def tick(self, rounds, targets):
        if not self.key:
            return
        if self.proc:
            if self.proc.poll() is None:
                return
            pack, sha = self.current
            if self.proc.returncode:
                # Die anderen gehen trotzdem weiter
                self.failed[pack.name] = time.monotonic() + RETRY
                print("Upload fehlgeschlagen:", pack.name, self.log.read_text()[-200:], flush=True)
            else:
                self.failed.pop(pack.name, None)
                (self.dir / (pack.name + ".sent")).write_text(sha)
                print("hochgeladen:", pack.name, sha[:12], flush=True)
            self.proc = None
        elif time.monotonic() < self.last + 5:
            return
        self.last = time.monotonic()
        # Eins nach dem anderen: jedes hat rund 200 MB und liegt dabei im Speicher
        self.current = self.pending(rounds, targets)
        if self.current:
            with open(self.log, "wb") as log:
                self.proc = subprocess.Popen(
                    [*self.command, str(self.current[0])], stdout=log, stderr=log,
                    stdin=subprocess.DEVNULL, env={**os.environ, "UPLOAD_KEY": self.key})

    def close(self):
        """Ein halber Upload zählt nicht, der nächste Dienst fängt ihn neu an."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait()
