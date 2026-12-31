import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import versions


class VersionsTest(unittest.TestCase):
    def test_wechsel(self):
        with tempfile.TemporaryDirectory() as d:
            src, base = Path(d) / "src", Path(d) / "base"
            base.mkdir()

            def git(*args):
                return subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                                      check=True, stdout=subprocess.PIPE, text=True).stdout.strip()

            def commit(ok):
                (src / "probe").write_text(f"#!/bin/sh\nexit {0 if ok else 1}\n")
                (src / "probe").chmod(0o755)
                git("add", "-A")
                git("commit", "-qm", "x")
                return git("rev-parse", "HEAD")
            subprocess.run(["git", "init", "-q", "-b", "master", str(src)], check=True)
            old = commit(True)
            v = versions.Versions(base, str(src))
            self.assertEqual(v.newest(), old)           # ohne Klon, wie beim ersten Start
            with mock.patch("versions.ROOT", v.get(old)):
                self.assertFalse(v.switch(old, [], ["probe"]))
                bad = commit(False)
                self.assertFalse(v.switch(bad, [], ["probe"]))
                self.assertEqual(v.bad, bad)
                new = commit(True)
                self.assertTrue(v.switch(new, [], ["probe"]))
            self.assertEqual((base / "current").resolve().name, new)
            self.assertEqual({p.name for p in v.dir.iterdir()}, {old, new})


if __name__ == "__main__":
    unittest.main()
