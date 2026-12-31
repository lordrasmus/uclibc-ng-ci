"""Erfährt von Pushes, sobald sie passieren: GitHub meldet sie per Webhook an
web/hook.php, web/wait.php hält eine Anfrage offen, bis etwas Neues da ist.

Fällt das aus, ist alive() falsch und der Dienst fragt GitHub wieder öfter selbst.
"""
import hashlib
import hmac
import threading
import time

URL = "https://uclibc-ng.tangotanzen.de/ci/wait.php"


def http_wait(key):
    import requests

    def wait(known):
        mac = hmac.new(key.encode(), f"wait\n{known}".encode(), hashlib.sha256).hexdigest()
        res = requests.get(URL, params={"known": known}, headers={"X-Key": mac}, timeout=(20, 70))
        res.raise_for_status()
        return res.json()
    return wait


class Pushes:
    def __init__(self, wait, retry=15):
        self.wait, self.retry = wait, retry
        self.known, self.seen = "", None
        self.repos, self.lock = set(), threading.Lock()
        self.ok, self.failing = None, False
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def alive(self):
        return self.ok is not None and time.monotonic() - self.ok < 120

    def take(self):
        """Repos mit einem Push seit dem letzten Aufruf."""
        with self.lock:
            repos, self.repos = self.repos, set()
        return repos

    def once(self):
        got = self.wait(self.known)
        now = dict(got["pushes"])
        if self.seen is not None:       # beim ersten Mal nur den Stand merken
            with self.lock:
                self.repos |= {r for r, p in now.items() if self.seen.get(r) != p}
        self.known, self.seen, self.ok = got["known"], now, time.monotonic()

    def loop(self):
        while True:
            start = time.monotonic()
            try:
                self.once()
                if self.failing:
                    print("Webhooks: Verbindung steht wieder", flush=True)
                self.failing = False
            except Exception as e:      # Netz oder Webserver weg
                if not self.failing:
                    print("Webhooks:", e, flush=True)
                self.failing = True
                time.sleep(self.retry)
            # Falls der Server einmal sofort antwortet: nicht im Kreis rennen
            time.sleep(max(0, 0.5 - (time.monotonic() - start)))
