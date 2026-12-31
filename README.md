# uclibc-ng-ci

CI für uClibc-ng. Getestet wird immer ein festes Paar aus uClibc-ng und
[uclibc-ng-test](https://github.com/lordrasmus/uclibc-ng-test).

- `run_target` baut ein Target und lässt die Testsuite in qemu laufen, auch lokal:
  `./run_target mips32r6-le-npt-gcc-15-kernel-6.18.37-shared-elf --uclibc <sha> --test <sha>`
- `ci_service serve` ist der Dienst auf dem Runner-Container (`deploy/uclibc-ci.service`). Er
  fragt beide Repos ab und fährt je Push eine Runde: Stufe 1 (`stages.yml`, dazu angefasste
  Architekturen und gerade rote Targets), und sobald davon alles gestartet ist, Stufe 2 mit allen übrigen. Neues Rot wird
  wiederholt; bleibt es rot, sucht der Dienst den Commit (`hunt.py`).
  Neue Fassungen dieses Repos holt er sich selbst, wenn deren Tests laufen.
- Ändert sich nur eine Config, `targets.yml`, eine Toolchain oder ein Kernel-Image, läuft eine Runde
  mit den betroffenen Targets, sobald sich zehn Minuten nichts mehr daran tut und keine andere läuft.
- Die Devel-Packages für `uc_devel -d` lädt der Dienst bei jedem neuen Stand hoch,
  das Rootfs nach jeder Runde auch einzeln (`ci/rootfs-<target>.*`, bei Rootfs im Kernel `ci/kernel-<target>.img.xz`), siehe `packs.py`.
- Pushes melden GitHub-Webhooks (nur Ereignis `push`, in uclibc-ng, uclibc-ng-test, uclibc-ng-ci,
  toolchains und uclibc-ng-qemu-imgs) an `web/hook.php`. Der letzte Stand je Repo steht in
  <https://uclibc-ng.tangotanzen.de/ci/pushes.json>. Der Dienst
  hält dorthin eine Verbindung offen (`pushes.py`, `web/wait.php`) und startet rund 10 s nach dem
  Push. GitHub fragt er dann nur alle 5 Minuten selbst, ohne diese Verbindung alle 30 s.
- Bedienung auf dem Container: `ci_service status|run|abort|pause|resume`
- Übersicht: <https://uclibc-ng.tangotanzen.de/ci/>, dieselben Daten für Skripte als
  `status.json` daneben (Aufbau in `ci_state.py`). Die Seite selbst ist `web/index.html`.
- Tests der CI: `python3 -m unittest discover -s tests`
- Die Targets stehen in `targets.yml`, ihre uClibc-ng-Configs in `configs/`, Stufe 1 in `stages.yml`.
