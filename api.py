"""Die Verbindung zwischen Scheduler und Workern, über HTTPS hinter dem Apache.

  POST sync                 Meldung eines Workers, Antwort {start, stop, done, ci}
  GET  trees?name=          Stand von Toolchains und Images einer Runde
  POST log?name=&offset=    Abschnitt eines Logs; 409: davor fehlt etwas
  GET  file?key=&name=      wird die Datei noch gebraucht? sonst 410
  POST file?key=&name=      Devel-Package oder Rootfs eines fertigen Laufs

Der Worker weist sich mit X-Worker und X-Key aus. workers.json auf dem Server:
{Name: {"key": SHA-256 des Schlüssels,
        "priority": Zahl, höhere bekommen ihre Aufträge zuerst (sonst 0),
        "reference": true, wenn er neues Rot wiederholen und Commits suchen soll,
        "max_length": 1 nur kurze Targets (bis 8 min), 2 auch mittlere (bis 18 min),
                      sonst alle. Längere bekommt er nur, wenn keiner da ist, der sie darf,
        "starts": so viele Targets bekommt er je Meldung (alle 5 s) höchstens, sonst 1,
        "limits": {"max_building": 10, ...}, geht vor der Einstellung auf dem Worker;
                  möglich sind worker.LIMITS}}
"""
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

URL = "https://uclibc-ng.tangotanzen.de/ci/api/"
MAX_BODY = 16 << 20         # für alles außer file
MAX_FILE = 2 << 30
LOG_NAME = r"[0-9]{2}-[A-Za-z0-9][A-Za-z0-9._-]*\.log"


class Client:
    def __init__(self, name, key, url=URL):
        self.url = urllib.parse.urlsplit(url)
        self.headers = {"X-Worker": name, "X-Key": key}

    def call(self, method, path, body=None, timeout=150, size=None, **params):
        cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        c = cls(self.url.netloc, timeout=timeout)
        try:
            c.request(method, self.url.path + path + ("?" + urllib.parse.urlencode(params) if params else ""),
                      body, self.headers if size is None else {**self.headers, "Content-Length": str(size)})
            res = c.getresponse()
            return res.status, res.read()
        except http.client.HTTPException as e:
            raise OSError(f"{path}: {e!r}")
        finally:
            c.close()

    def ok(self, *args, **kw):
        code, data = self.call(*args, **kw)
        if code != 200:
            raise OSError(f"{args[1]}: HTTP {code} {data[:200].decode(errors='replace').strip()}")
        return data

    def sync(self, report):
        return json.loads(self.ok("POST", "sync", json.dumps(report).encode()))

    def trees(self, name):
        return self.ok("GET", "trees", name=name)

    def log(self, name, offset, data):
        return self.call("POST", "log", data, name=name, offset=offset)[0]

    def file(self, key, name, path):
        # Erst fragen: wer ablehnt, ohne zu lesen, bricht die Verbindung ab
        code, data = self.call("GET", "file", key=key, name=name)
        if code == 410:                 # inzwischen gibt es etwas Neueres
            return
        with open(path, "rb") as f:
            # Mit Länge, sonst schickt http.client die Datei in Stücken ohne sie
            code, data = self.call("POST", "file", iter(lambda: f.read(1 << 20), b""), timeout=1800,
                                   size=os.fstat(f.fileno()).st_size, key=key, name=name)
        if code != 200:
            raise OSError(f"HTTP {code} {data[:200].decode(errors='replace').strip()}")


class Server:
    """Nimmt Anfragen an. sync beantwortet der Scheduler in seinem eigenen Takt
    (requests), der Rest läuft hier nebenher.

    workers: Funktion, liefert workers.json. web: Verzeichnis der Webseite.
    trees: Verzeichnis. wanted(key, name): Zielpfad einer Datei oder None."""

    def __init__(self, port, workers, web, trees, wanted):
        self.workers, self.web, self.trees, self.wanted = workers, web, trees, wanted
        self.requests, self.uploaded = queue.Queue(), queue.Queue()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 300

            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.handle(self)

            do_POST = do_GET

        class Http(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 128    # viele Worker und Logs auf einmal
        self.http = Http(("127.0.0.1", port), Handler)
        self.port = self.http.server_address[1]
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)

    def handle(self, h):
        h.close_connection = True       # nie einen ungelesenen Rumpf als Anfrage deuten
        try:
            code, data = self.answer(h)
        except (ValueError, KeyError) as e:
            code, data = 400, repr(e).encode()
        except OSError as e:
            code, data = 500, str(e).encode()
        try:
            h.send_response(code)
            h.send_header("Content-Length", str(len(data)))
            h.send_header("Connection", "close")
            h.end_headers()
            h.wfile.write(data)
        except OSError:
            pass                        # der Worker ist weg und fragt wieder

    def answer(self, h):
        url = urllib.parse.urlsplit(h.path)
        what, q = url.path.rsplit("/", 1)[-1], dict(urllib.parse.parse_qsl(url.query))
        name = h.headers.get("X-Worker", "")
        want = self.workers().get(name, {}).get("key", "")
        have = hashlib.sha256(h.headers.get("X-Key", "").encode()).hexdigest()
        if not want or not hmac.compare_digest(want, have):
            return 403, b"unbekannter Worker\n"
        size = int(h.headers.get("Content-Length") or 0)
        if h.command == "GET" and what == "trees":
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json", q["name"]):
                return 400, b"name\n"
            f = self.trees / q["name"]
            return (200, f.read_bytes()) if f.is_file() else (404, b"unbekannt\n")
        if h.command == "GET" and what == "file":
            return (200, b"ok\n") if self.wanted(name, q["key"], q["name"]) else (410, b"wird nicht mehr gebraucht\n")
        if h.command != "POST":
            return 405, b"nur POST\n"
        if what == "file":
            return self.file(h, name, q["key"], q["name"], size)
        if not 0 <= size <= MAX_BODY:
            return 413, b"zu lang\n"
        data = h.rfile.read(size)
        if len(data) != size:
            return 400, b"abgebrochen\n"
        if what == "log":
            return self.log(q["name"], int(q["offset"]), data)
        if what == "sync":
            reply = queue.Queue()
            self.requests.put((name, json.loads(data), reply))
            try:
                got = reply.get(timeout=140)
            except queue.Empty:
                return 503, b"Scheduler antwortet nicht\n"
            return (200, json.dumps(got).encode()) if got is not None else (500, b"Fehler, siehe Protokoll\n")
        return 404, b"unbekannt\n"

    def log(self, name, offset, data):
        """Was ab offset schon da ist, wird ersetzt; ein wiederholter Versuch
        schadet also nicht."""
        if not re.fullmatch(LOG_NAME, name) or offset < 0:
            return 400, b"name oder offset\n"
        fd = os.open(self.web / name, os.O_RDWR | os.O_CREAT, 0o644)
        with open(fd, "r+b") as f:
            if os.fstat(fd).st_size < offset:
                return 409, "Lücke\n".encode()
            f.truncate(offset)
            f.seek(offset)
            f.write(data)
        return 200, b"ok\n"

    def file(self, h, worker, key, name, size):
        dest = self.wanted(worker, key, name)
        if not dest:
            return 410, b"wird nicht mehr gebraucht\n"
        if not 0 < size <= MAX_FILE:
            return 413, b"zu lang\n"
        part = dest.with_name(f".{dest.name}.{key}.part")
        try:
            with open(part, "wb") as f:
                left = size
                while left:
                    block = h.rfile.read(min(left, 1 << 20))
                    if not block:
                        return 400, b"abgebrochen\n"
                    f.write(block)
                    left -= len(block)
            if self.wanted(worker, key, name) != dest:
                return 410, b"wird nicht mehr gebraucht\n"
            os.chmod(part, 0o644)
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)
        self.uploaded.put((key, name))
        return 200, b"ok\n"
