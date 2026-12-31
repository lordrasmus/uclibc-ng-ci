import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pushes import Pushes


class PushesTest(unittest.TestCase):
    def test_meldet_nur_neues(self):
        state, asked = {"a": {"sha": "1", "at": 1}}, []

        def wait(known):
            asked.append(known)
            return {"known": str(len(asked)), "pushes": dict(state)}
        p = Pushes(wait)
        self.assertFalse(p.alive())
        p.once()
        self.assertEqual((p.take(), p.alive()), (set(), True))
        state["b"] = {"sha": "1", "at": 2}
        p.once()
        state["a"] = {"sha": "1", "at": 3}      # derselbe Commit noch einmal gepusht
        p.once()
        self.assertEqual((p.take(), p.take()), ({"a", "b"}, set()))
        self.assertEqual(asked, ["", "1", "2"])


if __name__ == "__main__":
    unittest.main()
