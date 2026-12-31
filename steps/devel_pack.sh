#!/bin/bash
# Packt das Devel-Package für uc_devel (früher in z_images_workflow.yml).
# Aufruf im Arbeitsverzeichnis: devel_pack.sh <target> <zielverzeichnis>
# kernel.img muss das unveränderte sein (der cpio-Schritt schreibt hinein). Name und Aufbau
# liest uc_devel (uc_dev/dev_package.py), nicht ohne Gegenstück dort ändern.
set -e
name=devel_pack_$1
mkdir -p "$name/files"
tar -cf sysroot.tar sysroot
nice -n 19 xz -e -9 sysroot.tar
mv sysroot.tar.xz "$name/files/"
# Nur gepackt, roh sind es bis zu 1,2 GB; uc_devel entpackt es selbst
cp rootfs.img.xz uclibc-ng-config "$DOWNLOAD_TOOLCHAIN" "$DOWNLOAD_BUSYBOX" "$DOWNLOAD_KERNEL" "$name/files/"
if [ -e kernel.img ] ; then cp kernel.img "$name/files/" ; fi
if [ -e kernel.config ] ; then cp kernel.config "$name/files/" ; fi
cp infos.json "$name"
mkdir -p "$2"
trap 'rm -f "$2/$name.tar.$$"' EXIT
tar -cf "$2/$name.tar.$$" "$name"
mv "$2/$name.tar.$$" "$2/$name.tar"
rm -r "$name"
