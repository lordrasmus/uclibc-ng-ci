"""Erfährt von Pushes, sobald sie passieren: GitHub meldet sie per Webhook an
web/hook.php, das schreibt sie in pushes.json auf diesem Rechner.
"""
import json


class Pushes:
    def __init__(self, path):
        self.path, self.stamp, self.seen = path, None, None
        self.take()                     # beim ersten Mal nur den Stand merken

    def take(self):
        """Repos mit einem Push seit dem letzten Aufruf."""
        try:
            stat = self.path.stat()
            stamp = stat.st_mtime_ns, stat.st_ino
            if stamp == self.stamp:
                return set()
            now = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return set()
        old, self.seen, self.stamp = self.seen, now, stamp
        return set() if old is None else {r for r, p in now.items() if old.get(r) != p}
