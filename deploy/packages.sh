#!/bin/bash
# Was ein Worker auf Ubuntu 22.04 braucht. Diese Fassung ist gewollt: die
# Toolchains sind gegen deren glibc 2.35 gebaut.
set -e
. /etc/os-release
[ "$VERSION_ID" = 22.04 ] || { echo "Ubuntu 22.04 nötig, hier ist $PRETTY_NAME"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -qy --no-install-recommends build-essential mksh gawk bison flex bc bzip2 xz-utils \
  cpio file jq rsync curl wget git ca-certificates python3 python3-yaml python-is-python3 \
  autoconf automake libtool e2fsprogs procps libncurses-dev libssl-dev zlib1g-dev locales-all sudo
id runner >/dev/null 2>&1 || useradd -m -u 1001 -s /bin/bash runner
install -d -o runner -g runner /home/runner/uclibc-ci
