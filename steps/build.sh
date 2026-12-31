#!/bin/bash
# Baut uClibc-ng und das Sysroot (früher z_build_workflow.yml).
# Läuft im Arbeitsverzeichnis des Laufs (uClibc-ng-Quellen in SHA X), aufgerufen
# von run_target, das die Variablen CONFIG_* und JOBS setzt.
set -e

echo "=== check Toolchain files"
(
if [ ! -e ${CONFIG_TOOLCHAIN}/config ] ;     then echo "Toolchain config not found" ; exit 1 ; fi
if [ ! -e ${CONFIG_TOOLCHAIN}/os-release ] ; then echo "Toolchain os-release not found" ; exit 1 ; fi
if [ ! -e ${CONFIG_TOOLCHAIN}/sysroot ] ;    then echo "Toolchain sysroot not found" ; exit 1 ; fi
)

echo "=== Isolate toolchain elf2flt.ld"
(
# ld-elf2flt looks up elf2flt.ld via <ld-binary>/../lib/elf2flt.ld
# which resolves to <toolchain>/usr/<target>/lib/elf2flt.ld.
# pack.py now points that symlink at sysroot/usr/lib so the link
# resolves — but that ALSO exposes the toolchain's pre-built
# uClibc-ng (libc.so ldscript with absolute /lib/libc.so.1 refs,
# uclibc_nonshared.a, etc.) on the default lib search path. When
# we later link against the freshly built uClibc-ng in
# artifacts/sysroot, ld picks up the toolchain copy instead and
# fails (e.g. aarch64: "cannot find /lib/libc.so.1").
# Replace the symlink with a real directory containing only
# elf2flt.ld so ld-elf2flt still finds its script. Also re-expose
# the binutils ldscripts (ld looks for them at <target>/lib/
# ldscripts on arches whose binutils does not embed them, e.g.
# nds32); they contain no libc so there is no leak.
shopt -s nullglob
for L in "$CONFIG_TOOLCHAIN"/usr/*-*linux*/lib; do
  if [ -L "$L" ]; then
    rm "$L"
    mkdir -p "$L"
    SCRIPT="$CONFIG_TOOLCHAIN/sysroot/usr/lib/elf2flt.ld"
    [ -f "$SCRIPT" ] && cp "$SCRIPT" "$L/"
    [ -d "$CONFIG_TOOLCHAIN/sysroot/usr/lib/ldscripts" ] && ln -s ../../../sysroot/usr/lib/ldscripts "$L/ldscripts"
    echo "isolated: $L (elf2flt.ld + ldscripts)"
  fi
done
true
)

echo "=== Install Kernel Headers"
(
# ohne pipefail frisst "make | tee" den Exit-Code
set -o pipefail
echo "\nKernel : $CONFIG_KERNEL_VERS   Arch : $CONFIG_KERNEL_ARCH \n" > build.log
make -C linux-$CONFIG_KERNEL_VERS/ INSTALL_HDR_PATH=$(pwd)/artifacts/sysroot/usr/ headers_install ARCH=$CONFIG_KERNEL_ARCH 2>&1 | tee -a build.log
)

echo "=== Copy GCC Libs"
(
mkdir -p artifacts/sysroot/usr/lib/
if [ -e $CONFIG_TOOLCHAIN/sysroot/usr/lib/libatomic.a ] ; then cp $CONFIG_TOOLCHAIN/sysroot/usr/lib/libatomic* artifacts/sysroot/usr/lib/ ; fi
if [ -e $CONFIG_TOOLCHAIN/sysroot/usr/lib/libgcc_s.so ] ; then cp $CONFIG_TOOLCHAIN/sysroot/usr/lib/libgcc* artifacts/sysroot/usr/lib/ ; fi
ls artifacts/sysroot/
( cd artifacts/sysroot/; ln -s lib lib32; ln -s lib lib64; ln -s lib libx32; )
( cd artifacts/sysroot/usr; ln -s lib lib32; ln -s lib lib64; ln -s lib libx32; )
)

echo "=== Build"
(
set -o pipefail
sed -i 's|KERNEL_HEADERS=.*|KERNEL_HEADERS="artifacts/sysroot/usr/include"|g'  .config
# FLAT (bFLT) builds need elf2flt invocation at link time. For
# rv32/rv64 the compiler also needs -fPIC so the linker emits
# R_RISCV_RELATIVE for GOT slots — without it elf2flt has no
# source for the GOT relocs and binfmt_flat can't fix them up
# at load time (init crashes early with a store fault).
# Mirrors openadk's mk/vars.mk treatment of ADK_TARGET_BINFMT_FLAT.
# Start from what the arch config asks for.  Passing
# UCLIBC_EXTRA_CFLAGS on the make command line overrides the .config
# value outright -- command-line variables win in make, even over an
# included .config -- so anything a config sets was silently dropped
# here.  28 of the configs set it; uc_devel honours them (it only
# passes the variable when it has something to add), the CI did not.
EXTRA=$(sed -n 's/^UCLIBC_EXTRA_CFLAGS="\(.*\)"$/\1/p' .config)
if [ -n "$EXTRA" ]; then
  echo "config asks for UCLIBC_EXTRA_CFLAGS='$EXTRA'" | tee -a build.log
fi
if grep -q '^UCLIBC_FORMAT_FLAT=y' .config; then
  EXTRA="-Wl,-elf2flt=-r $EXTRA"
  if grep -qE '^TARGET_ARCH="?riscv(32|64)"?' .config; then
    EXTRA="-fPIC $EXTRA"
  fi
  echo "FLAT build: passing UCLIBC_EXTRA_CFLAGS='$EXTRA' to make" | tee -a build.log
fi
# ColdFire addresses the GOT with 16 bit offsets by default, and a
# full rootfs overflows that ("R_68K_GOT16O truncated to fit"), so it
# needs the large GOT model. Same two flags openadk passes for
# ADK_TARGET_CPU_CF. Ask the compiler rather than matching on names:
# m68k is also the 68040 target, which does not want them.
if ${CONFIG_GCC_PREFIX}gcc -dM -E - < /dev/null 2>/dev/null | grep -q __mcoldfire__ ; then
  EXTRA="-mxgot -fno-dwarf2-cfi-asm $EXTRA"
  echo "ColdFire: passing UCLIBC_EXTRA_CFLAGS='$EXTRA' to make" | tee -a build.log
fi
CROSS_COMPILE=$CONFIG_GCC_PREFIX make UCLIBC_EXTRA_CFLAGS="$EXTRA" oldconfig
CROSS_COMPILE=$CONFIG_GCC_PREFIX nice -n 19 make UCLIBC_EXTRA_CFLAGS="$EXTRA" -j$JOBS 2>&1 | tee -a build.log
CROSS_COMPILE=$CONFIG_GCC_PREFIX make UCLIBC_EXTRA_CFLAGS="$EXTRA" install DESTDIR=artifacts/sysroot
# Linking -pie needs Scrt1.o. uClibc-ng only ships it for some
# configurations, so fall back to crt1.o when it is missing -- same
# as openadk does in toolchain/uclibc-ng/Makefile. Only when absent,
# a real Scrt1.o must win.
CRT1=$(find artifacts/sysroot -name crt1.o -print -quit)
if [ -n "$CRT1" ] && [ ! -e "$(dirname "$CRT1")/Scrt1.o" ] ; then
  ln -f "$CRT1" "$(dirname "$CRT1")/Scrt1.o"
  echo "Scrt1.o: not shipped, linked to crt1.o" | tee -a build.log
fi
# noMMU ELF binaries are loaded through ld-uClibc, but install_runtime
# only installs it under HAVE_SHARED, which this format does not set --
# so the sysroot, and with it the rootfs, ends up without the
# interpreter and every exec fails with ENOEXEC. It is built, so copy
# it over; openadk does the same in package/uclibc-ng/Makefile.
if ls lib/ld*-uClibc*.so* >/dev/null 2>&1 && \
   ! ls artifacts/sysroot/lib/ld*-uClibc*.so* >/dev/null 2>&1 ; then
  mkdir -p artifacts/sysroot/lib
  cp -a lib/ld*-uClibc*.so* artifacts/sysroot/lib/
  echo "ld-uClibc: not installed by make install, copied from lib/" | tee -a build.log
fi
)

mv artifacts/sysroot sysroot
