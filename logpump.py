"""Bringt die Logs laufender Targets fortlaufend auf den Webserver.

Je Target gibt es dort ein Log mit allen Schritten hintereinander. Übertragen
wird nur, was seit dem letzten Mal dazukam (web/append.php).
"""
import hashlib
import hmac
import threading
import time

URL = "https://uclibc-ng.tangotanzen.de/ci/append.php"
STEPS = ("infos", "build", "rootfs", "cpio")
CHUNK = 4 << 20


def http_post(key):
    import requests
    session = requests.Session()

    def post(name, offset, data):
        mac = hmac.new(key.encode(), f"{name}\n{offset}\n".encode() + data, hashlib.sha256)
        for last in (False, True):
            try:
                return session.post(URL, params={"name": name, "offset": offset}, data=data,
                                    headers={"X-Key": mac.hexdigest()}, timeout=60).status_code
            except requests.ConnectionError:
                # Meist hat nur der Server die ruhende Verbindung geschlossen.
                # Kam der erste Versuch doch an, antwortet er jetzt mit 409.
                if last:
                    raise
    return post


class Log:
    """Die Schritt-Logs eines Targets, gelesen wie eine einzige Datei."""

    def __init__(self, out):
        self.out = out
        self.restart()

    def restart(self):
        self.sent, self.pos, self.data = 0, {}, b""

    def read(self):
        if self.data:           # letzter Versuch kam nicht an
            return self.data
        for step in STEPS:
            self.take(step, self.out / f"{step}.log")
        # Beim Aufräumen wird aus src/log.txt das gleiche guest.log
        if not self.take("qemu", self.out / "guest.log"):
            self.take("qemu", self.out / "src" / "log.txt")
        self.take("devel_pack", self.out / "devel_pack.log")
        return self.data

    def take(self, step, path):
        try:
            with open(path, "rb") as f:
                f.seek(self.pos.get(step, 0))
                new = f.read(max(0, CHUNK - len(self.data)))
        except OSError:
            return False
        if new:
            if step not in self.pos:
                self.data += f"\n===== {step} =====\n".encode()
            self.pos[step] = self.pos.get(step, 0) + len(new)
            self.data += new
        return True


class LogPump:
    def __init__(self, post, interval=5):
        self.post, self.interval = post, interval
        self.logs, self.closing = {}, set()
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def add(self, name, out):
        with self.lock:
            if name not in self.logs or self.logs[name].out != out:
                self.logs[name] = Log(out)
                self.closing.discard(name)

    def done(self, name):
        """Target ist fertig: Rest noch übertragen, dann vergessen."""
        with self.lock:
            self.closing.add(name)

    def send(self, name, log):
        """True, wenn alles bisher Geschriebene auf dem Server ist."""
        while log.read():
            code = self.post(name, log.sent, log.data)
            if code == 409:
                log.restart()
                return False
            if code != 200:
                raise OSError(f"{name}: HTTP {code}")
            log.sent, log.data = log.sent + len(log.data), b""
        return True

    def once(self):
        with self.lock:
            logs, closing = dict(self.logs), set(self.closing)
        failed = []
        for name, log in logs.items():
            try:
                complete = self.send(name, log)
            except Exception as e:      # ein Log darf die anderen nicht aufhalten
                failed.append(str(e))
                if len(failed) == 3:    # der Server ist weg, nicht alle durchprobieren
                    break
                continue
            if complete and name in closing:
                with self.lock:
                    if self.logs[name] is log:      # sonst schon neu vergeben
                        del self.logs[name]
                        self.closing.discard(name)
        if failed:
            raise OSError(f"{len(failed)} Fehler, z. B. {failed[0]}")

    def loop(self):
        while True:
            last = self.stop.is_set()
            try:
                self.once()
                if last:
                    return
            except Exception as e:      # Netz weg o. Ä.: Lauf nicht stören
                print("Log-Übertragung:", e, flush=True)
            self.stop.wait(self.interval)
            if self.stop.is_set():
                time.sleep(0.2)

    def finish(self, timeout=120):
        self.stop.set()
        self.thread.join(timeout)
