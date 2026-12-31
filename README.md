# uclibc-ng-ci

CI für uClibc-ng. Getestet wird immer ein festes Paar aus uClibc-ng und
[uclibc-ng-test](https://github.com/lordrasmus/uclibc-ng-test).

- `run_target` baut ein Target und lässt die Testsuite in qemu laufen, auch lokal:
  `./run_target mips32r6-le-npt-gcc-15-kernel-6.18.37-shared-elf --uclibc <sha> --test <sha>`
- `run_round` lässt viele Targets parallel laufen.
- `.github/workflows/round.yml` startet eine Runde auf dem Runner (Label `uclibc-ci`).
- `targets.yml` und `configs/` kommen aus `.github` des Forks lordrasmus/uclibc-ng
  (`tools/import_github.py`), solange die alte CI läuft.
