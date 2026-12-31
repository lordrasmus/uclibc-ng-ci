import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import packs


class PacksTest(unittest.TestCase):
    def test_boot_name(self):
        for cmd, want in (("-initrd rootfs.img", "rootfs-t.img.xz"), ("-kernel kernel.img", "kernel-t.img.xz"),
                          ("-drive if=ide,file=rootfs.ext2", "rootfs-t.ext2.xz")):
            self.assertEqual(packs.boot_name("t", {"qemu_cmd": cmd}), want)


if __name__ == "__main__":
    unittest.main()
