#!/usr/bin/env python3
"""Vergleicht results.json einer Runde Test für Test mit der alten CI im Fork.

Aufruf: tools/compare_old_ci.py results.json [event]   (Default: repository_dispatch)

Nur für die Übergangszeit. Nimmt je Target den neuesten beendeten Lauf der alten
CI zur selben uClibc-ng-SHA; braucht gh.
"""
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "lordrasmus/uclibc-ng"
sys.path.insert(0, str(ROOT))
loader = importlib.machinery.SourceFileLoader("run_target", str(ROOT / "run_target"))
sys.dont_write_bytecode = True
rt = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_target", loader))
loader.exec_module(rt)


def old_runs(sha, event):
    out = subprocess.run(
        ["gh", "api", "--paginate", f"repos/{REPO}/actions/runs?head_sha={sha}&event={event}&per_page=100",
         "--jq", '.workflow_runs[]|select(.status=="completed" and .conclusion!="cancelled")|"\\(.id) \\(.name)"'],
        check=True, stdout=subprocess.PIPE, text=True).stdout
    runs = {}
    for line in out.splitlines():
        run_id, name = line.split(" ", 1)
        runs.setdefault(name, run_id)      # neueste zuerst
    return runs


def compare(r, runs):
    name = r["target"]
    if name not in runs:
        return name, "kein beendeter alter Lauf", None
    with tempfile.TemporaryDirectory() as tmp:
        p = subprocess.run(["gh", "run", "download", runs[name], "-R", REPO, "-n", "Test_Result", "-D", tmp],
                           stderr=subprocess.PIPE, text=True)
        if p.returncode:
            return name, "alter Lauf ohne Gast-Log", None
        tests, reason = rt.parse_log(Path(tmp) / "log.txt")
    new = r.get("tests", {})
    diff = [f"{t}: alt {tests.get(t, ['fehlt'])[0]}, neu {new.get(t, ['fehlt'])[0]}"
            for t in sorted(set(tests) | set(new))
            if tests.get(t, [None])[0] != new.get(t, [None])[0]]
    text = f"{len(tests)} alt / {len(new)} neu"
    if reason:
        text += f", alt: {reason}"
    if r["status"] not in ("pass", "tests"):
        text += f", neu: {r['reason']}"
    return name, text, diff


def main():
    results = json.loads(Path(sys.argv[1]).read_text())
    event = sys.argv[2] if len(sys.argv) > 2 else "repository_dispatch"
    runs = old_runs(results[0]["uclibc"], event)
    same = 0
    with ThreadPoolExecutor(8) as pool:
        for name, text, diff in pool.map(lambda r: compare(r, runs), results):
            if diff == [] and "neu:" not in text:
                same += 1
            print(f"{'=' if diff == [] else '?' if diff is None else '!'} {name}: {text}")
            for d in (diff or [])[:15]:
                print("     ", d)
    print(f"{same} von {len(results)} gleich")


main()
