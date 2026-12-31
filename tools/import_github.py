#!/usr/bin/env python3
"""Übernimmt Targets, Configs und Hilfsskripte aus .github des uClibc-ng-Forks.

Solange die alte CI läuft, ist .github im Fork die Quelle: dort ändern, dann
dieses Skript laufen lassen. targets.yml, configs/ und die kopierten Skripte
hier nicht von Hand ändern.

Aufruf: tools/import_github.py <uclibc-ng-Klon> [<ref>]   (ref: Default origin/master)
"""
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FIELDS = ["toolchain", "gcc_prefix", "kernel_vers", "kernel_dir", "kernel_arch",
          "config_file", "qemu_kernel", "qemu_cmd", "qemu_max_minutes"]
COPY = {
    ".github/tools/run_qemu.py": "tools/run_qemu.py",
    ".github/tools/xtensa-cpio-hack.py": "tools/xtensa-cpio-hack.py",
    ".github/tools/upload.py": "tools/upload.py",
    ".github/workflows/build_infos.sh": "tools/build_infos.sh",
}


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    repo = sys.argv[1]
    ref = sys.argv[2] if len(sys.argv) == 3 else "origin/master"

    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], check=True,
                              stdout=subprocess.PIPE).stdout

    sha = git("rev-parse", ref + "^{commit}").decode().strip()
    files = git("ls-tree", "-r", "--name-only", sha, ".github").decode().split("\n")

    out = [f"# Erzeugt von tools/import_github.py aus uclibc-ng {sha[:12]}.",
           "# Nicht von Hand ändern, solange .github im Fork die Quelle ist.", ""]
    count = 0
    for path in files:
        name = path.rsplit("/", 1)[-1]
        if not (path.startswith(".github/workflows/make-") and name.endswith(".yml")):
            continue
        text = git("show", f"{sha}:{path}").decode()
        doc = yaml.safe_load(text)
        args = doc["jobs"]["call_build"]["with"]
        unknown = set(args) - set(FIELDS)
        if unknown:
            sys.exit(f"{path}: unbekannte Felder {sorted(unknown)}")
        # Die Begründungen in den Kommentaren mitnehmen, aber nur die ab "jobs:";
        # davor steht in allen Workflows derselbe Text zu "concurrency".
        for line in text[text.index("\njobs:"):].splitlines():
            if line.strip().startswith("#"):
                out.append(line.strip())
        entry = {k: str(args[k]) for k in FIELDS if k in args}
        out.append(yaml.safe_dump({doc["name"]: entry}, sort_keys=False,
                                  allow_unicode=True, width=10**6))
        count += 1
    (ROOT / "targets.yml").write_text("\n".join(out))

    configs = ROOT / "configs"
    configs.mkdir(exist_ok=True)
    for old in configs.iterdir():
        old.unlink()
    for path in files:
        if path.startswith(".github/configs/"):
            (configs / path.rsplit("/", 1)[-1]).write_bytes(git("show", f"{sha}:{path}"))
    for src, dst in COPY.items():
        (ROOT / dst).write_bytes(git("show", f"{sha}:{src}"))
        (ROOT / dst).chmod(0o755)

    targets = yaml.safe_load((ROOT / "targets.yml").read_text())
    if len(targets) != count:
        sys.exit("doppelte Target-Namen")
    missing = [n for n, t in targets.items() if not (configs / t["config_file"]).exists()]
    if missing:
        sys.exit(f"Config fehlt: {missing}")
    print(f"{count} Targets aus {sha[:12]}")


main()
