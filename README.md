# uclibc-ng-ci

CI für uClibc-ng. Getestet wird immer ein festes Paar aus uClibc-ng und
[uclibc-ng-test](https://github.com/lordrasmus/uclibc-ng-test).

- `run_target` baut ein Target und lässt die Testsuite in qemu laufen, auch lokal:
  `./run_target mips32r6-le-npt-gcc-15-kernel-6.18.37-shared-elf --uclibc <sha> --test <sha>`
- `ci_service serve` ist der Scheduler, er läuft auf dem Webserver (`deploy/uclibc-ci.service`) und
  steuert nur. Je Push in eines der beiden Repos fährt er eine Runde: Stufe 1 (`stages.yml`, dazu
  angefasste Architekturen und gerade rote Targets), und sobald davon alles gestartet ist, Stufe 2
  mit allen übrigen. Neues Rot wird wiederholt; bleibt es rot, sucht er den Commit (`hunt.py`).
- `worker` baut und testet auf beliebig vielen Rechnern (`worker.py`, `deploy/`). Er meldet sich
  alle 5 s per HTTPS beim Scheduler und braucht selbst keinen offenen Port (`api.py`). Fällt einer
  aus, laufen seine Targets nach 5 Minuten woanders neu.
- Beide holen sich neue Fassungen dieses Repos selbst, der Scheduler nur, wenn sie startet und seine Datenbank lesen kann.
- Ändert sich nur eine Config, `targets.yml`, eine Toolchain oder ein Kernel-Image, läuft eine Runde
  mit den betroffenen Targets, sobald sich zehn Minuten nichts mehr daran tut und keine andere läuft.
- Die Devel-Packages für `uc_devel -d` lädt der Worker bei jedem neuen Stand hoch, das Rootfs nach
  jeder Runde auch einzeln (`ci/rootfs-<target>.*`, bei Rootfs im Kernel `ci/kernel-<target>.img.xz`).
- Pushes melden GitHub-Webhooks (nur Ereignis `push`, in uclibc-ng, uclibc-ng-test, uclibc-ng-ci,
  toolchains und uclibc-ng-qemu-imgs) an `web/hook.php`. Der letzte Stand je Repo steht in
  <https://uclibc-ng.tangotanzen.de/ci/pushes.json>, der Scheduler liest ihn dort und startet rund
  10 s nach dem Push. GitHub fragt er zur Sicherheit alle 5 Minuten selbst.
- Bedienung auf dem Webserver, als root: `ci status|run|abort|pause|resume` (`deploy/ci`)
- Übersicht: <https://uclibc-ng.tangotanzen.de/ci/>, dieselben Daten für Skripte als
  `status.json` daneben (Aufbau in `ci_state.py`). Die Seite selbst ist `web/index.html`.
- Tests der CI: `tests/run.py`, vor jedem Push; der Scheduler spielt jeden Push sofort ein und prüft nur, ob die neue Fassung startet
- Die Targets stehen in `targets.yml`, ihre uClibc-ng-Configs in `configs/`, Stufe 1 in `stages.yml`.

## Einen Worker dazunehmen

1. Schlüssel erzeugen (`openssl rand -hex 32`) und seinen SHA-256 auf dem Webserver in
   `/home/uclibc-ci/workers.json` eintragen, Aufbau in `api.py`. `"reference": true` nur für
   schnelle Rechner: dort wird neues Rot wiederholt. Wer die höhere `"priority"` hat, bekommt
   seine Aufträge zuerst. Mit `"limits": {"max_building": 10}` lassen
   sich die Grenzen eines Workers ändern, mit `"max_length": 1` bekommt ein langsamer nur kurze Targets, mit `2` auch mittlere. Gemessen wird am Worker mit der höchsten Priorität, neue Targets laufen deshalb zuerst dort. Alles gilt sofort, ohne Neustart.
2. Auf Ubuntu 22.04 (LXC, VM): `deploy/install-worker.sh <Name> <Schlüssel>` als root, die Grenzen
   danach in `/etc/uclibc-worker.env`.
3. Mit Docker: `docker build -t uclibc-worker deploy`, dann
   `docker run -d --name uclibc-worker --restart unless-stopped --init --env-file worker.env -v uclibc-ci:/home/runner/uclibc-ci uclibc-worker`.
   In `worker.env` (nur für dich lesbar) stehen `WORKER_NAME`, `WORKER_KEY` und die Grenzen, z. B. `WORKER_MAX_RUNNING=4`.
