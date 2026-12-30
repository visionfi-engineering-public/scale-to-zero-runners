"""Runs the cache against a stand-in for Google's storage and token servers."""
import json, os, socket, subprocess, sys, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

store = {}


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"access_token": "t"}).encode() if self.path == "/token" else \
            store.get(self.path.split("/o/")[-1].split("?")[0])
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def do_POST(self):
        name, body = self.path.split("name=")[1], self.rfile.read(int(self.headers["Content-Length"]))
        taken = "ifGenerationMatch=0" in self.path and name in store
        if not taken:
            store[name] = body
        self.send_response(412 if taken else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class CacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{fake.server_port}"
        cls.url = "http://127.0.0.1:18090/"
        cls.proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("cache.py"))], env={
            **os.environ, "CACHE_BUCKET": "b", "STORAGE": base, "TOKEN_URL": base + "/token", "PORT": "18090"})
        for _ in range(150):  # up to 30 seconds for it to start
            try:
                return socket.create_connection(("127.0.0.1", 18090), 1).close()
            except OSError:
                time.sleep(0.2)
        cls.proc.terminate()
        raise RuntimeError("cache.py did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()

    def ask(self, key, data=None):
        req = urllib.request.Request(self.url + key, data=data, method="PUT" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    def test_what_goes_in_comes_out(self):
        for name, data in (("small", b"hello"), ("empty", b""), ("big", os.urandom(20_000_000))):
            self.assertEqual(self.ask(name, data)[0], 201)
            self.assertEqual(self.ask(name), (200, data))

    def test_a_file_cannot_be_replaced(self):
        self.assertEqual(self.ask("once", b"first")[0], 201)
        self.assertEqual(self.ask("once", b"second")[0], 409)
        self.assertEqual(self.ask("once"), (200, b"first"))

    def test_a_miss_is_a_404(self):
        self.assertEqual(self.ask("nothing")[0], 404)

    def test_keys_cannot_leave_the_bucket(self):
        for key in ("a/b", "../x", "a%2Fb", "x?y=1"):
            self.assertEqual(self.ask(key)[0], 400)


if __name__ == "__main__":
    unittest.main()
