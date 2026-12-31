"""Lädt die Devel-Packages für uc_devel auf den Webserver.

run_target legt sie als devel_packs/devel_pack_<target>.tar ab, die Startzeit
der Runde daneben in .seq. Hochgeladen wird nur, wenn uClibc-ng, Config, Toolchain
oder Kernel-Image neu sind, nicht für jede Änderung an den Tests: in .sent steht
der Stand, der auf dem Server liegt. Was liegen bleibt, holt der nächste Durchgang nach.

Das Rootfs (boot_name) liegt für die Webseite noch einmal einzeln auf dem Server.
Es hat nur ein paar MB und die Tests stecken darin, deshalb kommt es nach jeder
Runde neu: in .boot steht die Startzeit der Runde, aus der es stammt.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

UPLOAD = [sys.executable, str(Path(__file__).resolve().parent / "tools/upload.py")]
RETRY = 3600


def boot_name(target, c):
    """Das Rootfs so, wie das Target es braucht: als Platte, als initrd oder schon
    im Kernel-Image. Dieselbe Regel steht in web/index.html."""
    if "rootfs.ext2" in c["qemu_cmd"]:
        return f"rootfs-{target}.ext2.xz"
    if "rootfs.img" in c["qemu_cmd"]:
        return f"rootfs-{target}.img.xz"
    return f"kernel-{target}.img.xz"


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
        """(Name, Argumente für upload.py, Merkdatei, Stand) des nächsten, das auf
        dem Server veraltet ist."""
        for t, c in targets.items():
            pack = self.dir / f"devel_pack_{t}.tar"
            try:
                seq = (self.dir / (pack.name + ".seq")).read_text()
                sha, inputs = rounds[seq]
            except (OSError, KeyError):
                continue
            state = " ".join([sha, *inputs.get(t, {}).values()])
            boot = self.dir / boot_name(t, c)
            for file, args, mark, want in (
                    (boot, ["ci", boot.name], ".boot", seq), (pack, [], ".sent", state)):
                mark = self.dir / (pack.name + mark)
                if not file.exists() or mark.exists() and mark.read_text() == want:
                    self.failed.pop(file.name, None)
                elif time.monotonic() >= self.failed.get(file.name, 0):
                    return file.name, [file, *args], mark, want

    def tick(self, rounds, targets):
        """rounds: Scheduler.pack_keys"""
        if not self.key:
            return
        if self.proc:
            if self.proc.poll() is None:
                return
            name, _, mark, state = self.current
            if self.proc.returncode:
                # Die anderen gehen trotzdem weiter
                self.failed[name] = time.monotonic() + RETRY
                print("Upload fehlgeschlagen:", name, self.log.read_text()[-200:], flush=True)
            else:
                self.failed.pop(name, None)
                mark.write_text(state)
                print("hochgeladen:", name, state[:12], flush=True)
            self.proc = None
        elif time.monotonic() < self.last + 5:
            return
        self.last = time.monotonic()
        # Eins nach dem anderen: jedes hat rund 200 MB und liegt dabei im Speicher
        self.current = self.pending(rounds(), targets)
        if self.current:
            with open(self.log, "wb") as log:
                self.proc = subprocess.Popen(
                    [*self.command, *map(str, self.current[1])], stdout=log, stderr=log,
                    stdin=subprocess.DEVNULL, env={**os.environ, "UPLOAD_KEY": self.key})

    def close(self):
        """Ein halber Upload zählt nicht, der nächste Dienst fängt ihn neu an."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait()
