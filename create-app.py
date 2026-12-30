"""Creates the GitHub App in two clicks and stores its key in Secret Manager.

  python create-app.py ORG REPO PROJECT      then open http://localhost:8931

The key is never printed or written to disk. The App's ID goes into config.env.
"""
import html, json, re, secrets, shutil, subprocess, sys, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

org, repo, project = sys.argv[1:4]
state = secrets.token_urlsafe(24)
manifest = json.dumps({
    "name": f"{repo}"[:34], "url": f"https://github.com/{org}/{repo}", "public": False,
    "redirect_url": "http://localhost:8931/done", "hook_attributes": {"url": "https://example.com", "active": False},
    # administration: register and remove this repository's runners. It also covers the repository's
    # settings, so guard this key like an admin's password. actions: read its job queue.
    "default_permissions": {"administration": "write", "actions": "read", "metadata": "read"},
})


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/":
            return self.show(f'<h1>Create the GitHub App</h1><form method="post" action="https://github.com/organizations/{org}/settings/apps/new?state={state}">'
                             f'<input type="hidden" name="manifest" value="{html.escape(manifest)}"><button>Continue on GitHub</button></form>')
        if url.path != "/done" or query.get("state") != state or not re.fullmatch(r"[\w-]+", query.get("code", "")):
            return self.show("Nothing here.", 404)
        req = urllib.request.Request(f"https://api.github.com/app-manifests/{query['code']}/conversions", method="POST")
        app = json.load(urllib.request.urlopen(req, timeout=20))
        subprocess.run([shutil.which("gcloud"), "secrets", "create", "github-app-key", f"--project={project}",
                        "--data-file=-", "--quiet"], input=app["pem"].encode(), check=True)
        text = open("config.env", encoding="utf8").read()
        open("config.env", "w", encoding="utf8", newline="\n").write(re.sub(r"(?m)^APP_ID=.*$", f"APP_ID={app['id']}", text))
        print(f"created App {app['id']}", flush=True)
        self.show(f'<h1>Created. One more step</h1><p>Install it on <b>{repo}</b> only.</p><a href="{app["html_url"]}/installations/new">Install the App</a>')
        self.server.finished = True

    def show(self, body, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


HTTPServer.allow_reuse_address = False  # on Windows, True would let two programs share the port
server = HTTPServer(("127.0.0.1", 8931), Page)
server.finished = False
while not server.finished:
    server.handle_request()
