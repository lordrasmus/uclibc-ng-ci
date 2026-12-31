import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pushes import Pushes


class PushesTest(unittest.TestCase):
    def test_meldet_nur_neues(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "pushes.json"

            def write(**state):         # wie hook.php
                part = Path(d) / "part"
                part.write_text(json.dumps(state))
                os.replace(part, f)
            write(a={"sha": "1", "at": 1})
            p = Pushes(f)
            self.assertEqual(p.take(), set())
            write(a={"sha": "1", "at": 3}, b={"sha": "1", "at": 2})     # a noch einmal gepusht
            self.assertEqual((p.take(), p.take()), ({"a", "b"}, set()))


if __name__ == "__main__":
    unittest.main()
