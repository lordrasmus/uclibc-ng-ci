#!/bin/bash
# Richtet einen Worker als Dienst ein: install-worker.sh <Name> <Schlüssel>
set -e
[ $# = 2 ] && [ "$(id -u)" = 0 ] || { echo "als root: $0 <Name> <Schlüssel>"; exit 1; }
cd "$(dirname "$0")"
bash packages.sh
(umask 077; printf 'WORKER_NAME=%s\nWORKER_KEY=%s\n' "$1" "$2" > /etc/uclibc-worker.env)
sudo -u runner bash "$PWD/first-version.sh" /home/runner/uclibc-ci
cp uclibc-worker.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now uclibc-worker
