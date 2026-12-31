import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path

loader = importlib.machinery.SourceFileLoader(
    "run_target", str(Path(__file__).resolve().parent.parent / "run_target"))
rt = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_target", loader))
loader.exec_module(rt)

START = "-------------------- tests_start ------------------------\r\n"
END = "-------------------- tests_end --------------------------\r\n"


def parse(text):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "log"
        p.write_bytes(text.encode())
        return rt.parse_log(p)


class ParseLog(unittest.TestCase):
    def test_zweiter_test_gleichen_namens_verdeckt_fail_nicht(self):
        tests, reason = parse(START + "RUN a\r\nFAIL a got 1 expected 0\r\nRUN a\r\nPASS a\r\n" + END)
        self.assertIsNone(reason)
        self.assertEqual(tests["a"], ["FAIL", "got 1 expected 0"])
        self.assertEqual(tests["a#2"][0], "PASS")

    def test_abbruch(self):
        tests, reason = parse(START + "RUN a\r\nPASS a\r\nRUN b\r\n")
        self.assertIn("zuletzt gestartet: b", reason)

    def test_panic(self):
        self.assertEqual(parse("Kernel panic - not syncing\n")[1], "Kernel panic")

    def test_nie_erreicht(self):
        self.assertEqual(parse("Linux version\n")[1], "Gast hat die Tests nie erreicht")

    def test_leere_suite(self):
        self.assertEqual(parse(START + END)[1], "keine Testergebnisse")


if __name__ == "__main__":
    unittest.main()
