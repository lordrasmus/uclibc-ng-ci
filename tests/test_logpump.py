import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from logpump import LogPump


class Server:
    """Verhält sich wie web/append.php; fail: so viele Versuche scheitern."""

    def __init__(self):
        self.files, self.fail, self.bytes = {}, 0, 0

    def post(self, name, offset, data):
        if self.fail:
            self.fail -= 1
            raise OSError("Netz weg")
        old = self.files.get(name, b"")
        if len(old) < offset:
            return 409
        self.bytes += len(data)
        self.files[name] = old[:offset] + data
        return 200


class LogPumpTest(unittest.TestCase):
    def test_ablauf(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, server = Path(tmp), Server()
            (out / "src").mkdir()
            pump = LogPump(server.post)
            pump.add("x", out)
            (out / "build.log").write_bytes(b"CC a\n")
            pump.once()
            (out / "build.log").write_bytes(b"CC a\nCC b\n")
            (out / "src/log.txt").write_bytes(b"RUN 1\n")
            server.fail = 1
            with self.assertRaises(OSError):
                pump.once()
            pump.once()
            # Aufräumen: aus src/log.txt wird guest.log, mit den letzten Zeilen
            (out / "src/log.txt").unlink()
            (out / "guest.log").write_bytes(b"RUN 1\nPASS 1\n")
            pump.done("x")
            pump.once()
            want = b"\n===== build =====\nCC a\nCC b\n\n===== qemu =====\nRUN 1\nPASS 1\n"
            self.assertEqual(server.files["x"], want)
            self.assertEqual(server.bytes, len(want))       # nichts doppelt
            self.assertEqual(pump.logs, {})

    def test_ein_fehler_haelt_andere_nicht_auf(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, server = Path(tmp), Server()
            (out / "build.log").write_bytes(b"a\n")
            pump = LogPump(server.post)
            pump.add("x", out)
            pump.add("y", out)
            server.fail = 1
            with self.assertRaises(OSError):
                pump.once()
            self.assertEqual(list(server.files), ["y"])

    def test_datei_auf_dem_server_weg(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, server = Path(tmp), Server()
            (out / "build.log").write_bytes(b"a\n")
            pump = LogPump(server.post)
            pump.add("x", out)
            pump.once()
            server.files.clear()
            (out / "build.log").write_bytes(b"a\nb\n")
            pump.once()
            pump.once()
            self.assertEqual(server.files["x"], b"\n===== build =====\na\nb\n")


if __name__ == "__main__":
    unittest.main()
