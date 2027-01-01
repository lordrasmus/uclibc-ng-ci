#!/usr/bin/env python3
"""Alle Tests, mehrere zugleich: sie warten die meiste Zeit. tests/run.py [Anzahl]"""
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def names(suite):
    for t in suite:
        yield from names(t) if isinstance(t, unittest.TestSuite) else [t.id()]


def run(name):
    begin = time.monotonic()
    p = subprocess.run([sys.executable, "-B", "-W", "ignore", "-m", "unittest", name], cwd=HERE,
                       env={**os.environ, "PYTHONPATH": str(HERE.parent)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return name, p.returncode, p.stdout, time.monotonic() - begin


def main():
    begin = time.monotonic()
    todo = list(names(unittest.defaultTestLoader.discover(str(HERE))))
    # Die langen zuerst, sonst wartet am Ende alles auf einen
    todo.sort(key=lambda n: "test_scheduler" not in n)
    with ThreadPoolExecutor(int(sys.argv[1]) if len(sys.argv) > 1 else 8) as pool:
        got = list(pool.map(run, todo))
    bad = [g for g in got if g[1]]
    for name, _, out, _ in bad:
        print(f"=== {name}\n{out}")
    slow = max(got, key=lambda g: g[3])
    print(f"{len(got)} Tests, {len(bad)} fehlgeschlagen, {time.monotonic() - begin:.0f} s, "
          f"der längste {slow[0].split('.')[-1]} {slow[3]:.0f} s")
    return bool(bad) or not got


if __name__ == "__main__":
    sys.exit(main())
