#!/bin/bash
# Macht aus rootfs/ die Platte rootfs.ext2: doppelt so groß wie der Inhalt, dazu
# Platz für die .out-Dateien. Die Größe ist die scheinbare: auf einem Dateisystem
# mit Kompression (die Runner liegen auf ZFS) meldet du viel weniger.
set -e
SIZE=$(du -sm --apparent-size rootfs | cut -f1)
rm -f rootfs.ext2
mke2fs -q -t ext2 -b 1024 -d rootfs rootfs.ext2 $((SIZE * 2 + 32))M
echo "rootfs.ext2: $(du -h --apparent-size rootfs.ext2 | cut -f1) for ${SIZE} MB"
