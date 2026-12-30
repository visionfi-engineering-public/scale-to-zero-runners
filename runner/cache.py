"""A small cache for jobs: GET and PUT files in this machine group's storage bucket.

A file can be saved once and never replaced, so one job can't swap a file another job relies on.

Runs on the CI machine, outside the job containers. Jobs use plain HTTP and never see a cloud
credential, and which bucket they reach depends only on which machine they run on.
"""
import json, os, re, shutil, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BUCKET = os.environ["CACHE_BUCKET"]
STORAGE = os.environ.get("STORAGE", "https://storage.googleapis.com")
TOKEN_URL = os.environ.get("TOKEN_URL") or "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
MAX_BYTES = 5 * 1024 ** 3
_token = ("", 0)


def token():
    global _token
    if time.time() >= _token[1]:
        req = urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=10) as r:
            _token = (json.load(r)["access_token"], time.time() + 240)
    return _token[0]


class Body:
    """The request's body and no more: reading a socket past its end waits forever."""
    def __init__(self, source, size):
        self.source, self.left = source, size

    def read(self, n=-1):
        data = self.source.read(self.left if n < 0 else min(n, self.left))
        self.left -= len(data)
        return data


class Cache(BaseHTTPRequestHandler):
    timeout = 300

    def key(self):
        key = self.path.lstrip("/")
        return urllib.parse.quote(key, safe="") if re.fullmatch(r"[\w.-]{1,200}", key) else None

    def storage(self, url, **kw):
        req = urllib.request.Request(STORAGE + url, **kw)
        req.add_header("Authorization", "Bearer " + token())
        return urllib.request.urlopen(req, timeout=300)

    def answer(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self.key():
            return self.answer(400)
        try:
            with self.storage(f"/storage/v1/b/{BUCKET}/o/{self.key()}?alt=media") as r:
                self.send_response(200)
                self.send_header("Content-Length", r.headers["Content-Length"])
                self.end_headers()
                shutil.copyfileobj(r, self.wfile)
        except urllib.error.HTTPError as e:
            self.answer(404 if e.code == 404 else 502)

    def do_PUT(self):
        size = int(self.headers.get("Content-Length") or -1)
        if not self.key() or not 0 <= size <= MAX_BYTES:
            self.close_connection = True
            return self.answer(400)
        try:
            self.storage(f"/upload/storage/v1/b/{BUCKET}/o?uploadType=media&ifGenerationMatch=0&name={self.key()}", method="POST",
                         data=Body(self.rfile, size), headers={"Content-Length": str(size),
                                                   "Content-Type": "application/octet-stream"}).close()
            self.answer(201)
        except urllib.error.HTTPError as e:
            self.close_connection = True
            self.answer(409 if e.code == 412 else 502)  # 409: that key is already taken

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("", int(os.environ.get("PORT", "8090"))), Cache).serve_forever()
