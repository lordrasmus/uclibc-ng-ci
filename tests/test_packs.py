import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import packs


C = {"qemu_cmd": "qemu -initrd rootfs.img.xz"}


class PacksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "devel_packs").mkdir()
        (self.base / "state").mkdir()
        x, y = {"t1": {"toolchain": "x"}}, {"t1": {"toolchain": "y"}}
        self.rounds = {"1": ("a", {}), "2": ("a", {}), "3": ("b", x), "5": ("b", y), "6": ("b", y)}

    def pack(self, target, seq):
        f = self.base / "devel_packs" / f"devel_pack_{target}.tar"
        f.write_text("x")
        f.with_name(packs.boot_name(target, C)).write_text(f"rootfs {target} {seq}")
        f.with_name(f.name + ".seq").write_text(str(seq))

    def run_all(self, code="", want=("t1", "t2")):
        """Pakete, die hochgeladen wurden; die Rootfs stehen in self.rootfs."""
        seen = self.base / "seen"
        seen.write_text("")
        p = packs.Packs(self.base, "k", [sys.executable, "-c", "import sys,os;"
                        f"open({str(seen)!r},'a').write('|'.join(sys.argv[2:]+[open(sys.argv[1]).read()]"
                        "if sys.argv[2:] else [sys.argv[1][-6:-4]+os.environ['UPLOAD_KEY']])+chr(10));" + code])
        end = time.time() + 20
        while time.time() < end:
            p.last = -100
            p.tick(lambda: self.rounds, dict.fromkeys(want, C))
            if not p.proc:
                break
            time.sleep(0.01)
        lines = seen.read_text().splitlines()
        self.rootfs = [x for x in lines if "|" in x]
        return [x for x in lines if "|" not in x], p

    def test_nur_neuer_uclibc_stand(self):
        self.pack("t1", 1)
        self.pack("t2", 1)
        self.pack("alt", 1)         # gibt es nicht mehr
        self.assertEqual(self.run_all()[0], ["t1k", "t2k"])
        self.assertEqual(self.run_all()[0], [])
        self.pack("t1", 2)          # nur das Test-Repo war neu
        self.assertEqual(self.run_all()[0], [])
        self.pack("t1", 3)
        self.pack("t2", 4)          # von Hand gestartet
        self.assertEqual(self.run_all()[0], ["t1k"])
        self.pack("t1", 5)          # neue Toolchain
        self.assertEqual(self.run_all()[0], ["t1k"])
        self.pack("t1", 6)
        self.assertEqual(self.run_all()[0], [])

    def test_fehler_wird_nachgeholt(self):
        self.pack("t1", 1)
        seen, p = self.run_all("sys.exit(1)")
        self.assertEqual(seen, ["t1k"])
        self.assertIn("t1", p.error)
        self.assertEqual(self.run_all()[0], ["t1k"])

    def test_fehler_haelt_die_anderen_nicht_auf(self):
        self.pack("t1", 1)
        self.pack("t2", 1)
        seen, p = self.run_all("sys.exit('pack_t1' in sys.argv[1])")
        self.assertEqual(seen, ["t1k", "t2k"])
        self.assertEqual(list(p.failed), ["devel_pack_t1.tar"])

    def test_rootfs_nach_jeder_runde(self):
        self.pack("t1", 1)
        self.run_all()
        self.assertEqual(self.rootfs, ["ci|rootfs-t1.img.xz|rootfs t1 1"])
        self.run_all()
        self.assertEqual(self.rootfs, [])
        self.pack("t1", 2)          # nur das Test-Repo war neu
        self.assertEqual(self.run_all()[0], [])
        self.assertEqual(self.rootfs, ["ci|rootfs-t1.img.xz|rootfs t1 2"])
        self.pack("t1", 3)
        (self.base / "devel_packs/rootfs-t1.img.xz").unlink()
        seen, p = self.run_all()
        self.assertEqual((seen, self.rootfs, p.error), (["t1k"], [], None))

    def test_boot_name(self):
        for cmd, want in (("-initrd rootfs.img", "rootfs-t.img.xz"), ("-kernel kernel.img", "kernel-t.img.xz"),
                          ("-drive if=ide,file=rootfs.ext2", "rootfs-t.ext2.xz")):
            self.assertEqual(packs.boot_name("t", {"qemu_cmd": cmd}), want)

    def test_ohne_schluessel(self):
        self.pack("t1", 1)
        p = packs.Packs(self.base)
        p.tick(lambda: self.rounds, {"t1": C})
        self.assertIsNone(p.proc)


if __name__ == "__main__":
    unittest.main()
