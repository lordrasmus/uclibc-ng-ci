#!/bin/bash
# Legt in <Verzeichnis> die neueste Fassung des CI-Repos (Branch: WORKER_BRANCH) an, falls noch keine da
# ist. Danach aktualisiert sich der Dienst selbst.
set -e
cd "$1"
[ ! -e current ] || exit 0
url=https://github.com/lordrasmus/uclibc-ng-ci.git
sha=$(git ls-remote $url "refs/heads/${WORKER_BRANCH:-master}" | cut -f1)
[ -d uclibc-ng-ci.git ] || git init -q --bare uclibc-ng-ci.git
git -C uclibc-ng-ci.git fetch -q $url "$sha"
rm -rf "versions/$sha.part"; mkdir -p "versions/$sha.part"
git -C uclibc-ng-ci.git --work-tree "$PWD/versions/$sha.part" checkout -q -f "$sha" -- .
mv "versions/$sha.part" "versions/$sha"
ln -s "$PWD/versions/$sha" current
