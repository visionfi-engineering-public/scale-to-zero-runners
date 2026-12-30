"""Scale-to-zero GitHub Actions runners: the always-on part.

Two jobs in one small program:
  - the autoscaler: every 30 seconds, compare queued jobs with running VMs
  - the broker: give a VM a registration that is good for one job

This VM is the only machine that ever holds the GitHub App key.
"""
import base64, json, os, re, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import jwt  # Ubuntu packages python3-jwt and python3-cryptography
except ImportError:
    jwt = None  # the tests make no real calls, so they need no keys

E = os.environ.get
PROJECT, REGION, REPO, APP_ID = E("PROJECT"), E("REGION"), E("REPO"), E("APP_ID")
LABEL = E("LABEL", "")
# Two groups of machines. Each has its own label, cloud account and cache.
GROUPS = {
    "ci-untrusted": {"label": LABEL, "main_only": False},
    "ci-trusted": {"label": LABEL + "-trusted", "main_only": True},
}
MAX_VMS, SLOTS = int(E("MAX_VMS", "2")), int(E("SLOTS", "2"))
IDLE = 60 * int(E("IDLE_MINUTES", "5"))
DARK_LIMIT = 15 * 60  # a VM with no runner online for this long is broken
METADATA = "http://metadata.google.internal/computeMetadata/v1/"
MIGS = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}/regions/{REGION}/instanceGroupManagers/"

draining = {}   # VM name -> when we decided to delete it; the broker refuses these
lock = threading.Lock()


# ---------- HTTP helpers ----------
def call(url, token=None, method="GET", body=None, headers=None):
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=20) as r:
        text = r.read().decode()
    return json.loads(text) if text else {}


_cache = {}


def cached(name, seconds, make):
    value, until = _cache.get(name, (None, 0))
    if time.time() >= until:
        value = make()
        _cache[name] = (value, time.time() + seconds)
    return value


def google_token():
    return cached("google", 300, lambda: call(
        METADATA + "instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"})["access_token"])


def app_key():  # read once, kept in memory, never written to disk
    def read():
        url = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/github-app-key/versions/latest:access"
        return base64.b64decode(call(url, google_token())["payload"]["data"]).decode()
    return cached("key", 10 ** 9, read)


def github(path, method="GET", body=None):
    def make():
        now = int(time.time())
        app = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": APP_ID}, app_key(), algorithm="RS256")
        inst = call(f"https://api.github.com/repos/{REPO}/installation", app)
        return call(f"https://api.github.com/app/installations/{inst['id']}/access_tokens", app, "POST")["token"]
    return call(f"https://api.github.com/repos/{REPO}/{path}", cached("github", 2700, make), method, body)


# ---------- the autoscaler ----------
def queued_jobs():
    """Jobs waiting, per group. A running workflow can still have queued jobs."""
    waiting = dict.fromkeys(GROUPS, 0)
    for status in ("queued", "in_progress"):
        for run in github(f"actions/runs?status={status}&per_page=100")["workflow_runs"]:
            jobs = github(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            from_main = run["head_branch"] == "main" and run["event"] == "push"
            for group, g in GROUPS.items():
                if from_main or not g["main_only"]:  # nothing else may start a trusted machine
                    waiting[group] += sum(j["status"] == "queued" and j["labels"] == [g["label"]] for j in jobs)
    return waiting


def decide(now, queued, vms, idle_since):
    """What to do next. No network calls, so it is easy to test.

    vms: {name: {"created": first seen, "lit": last time a runner was online,
                 "online": runners online, "busy": runners busy}}
    Returns ("resize", new size), ("delete", vm name) or None.
    """
    for name in list(idle_since):
        if name not in vms:
            del idle_since[name]
    booting = [v for v in vms.values() if not v["online"]]
    for name, v in vms.items():
        if not v["online"] and now - v["lit"] > DARK_LIMIT:
            return "delete", name
        if v["busy"] or not v["online"]:
            idle_since.pop(name, None)
        else:
            idle_since.setdefault(name, now)
    if queued:
        free = sum(v["online"] - v["busy"] for v in vms.values()) + SLOTS * len(booting)
        if queued > free and len(vms) < MAX_VMS:
            more = -(-(queued - free) // SLOTS)  # rounded up
            return "resize", min(len(vms) + more, MAX_VMS)
        return None
    for name, since in sorted(idle_since.items(), key=lambda x: vms[x[0]]["created"], reverse=True):
        if now - since >= IDLE:
            return "delete", name  # the newest first: an older VM has warmer caches
    return None


def runners():
    return github("actions/runners?per_page=100")["runners"]


first_seen, last_lit = {}, {}


def read_vms(group, now, all_runners):
    managed = call(MIGS + group + "/listManagedInstances", google_token(), "POST").get("managedInstances", [])
    vms = {}
    for m in managed:
        if m.get("currentAction") == "DELETING":
            continue
        name = m["instance"].rsplit("/", 1)[1]
        mine = [r for r in all_runners if r["name"].startswith(name + "-") and r["status"] == "online"]
        if mine or name not in last_lit:
            last_lit[name] = now
        vms[name] = {"created": first_seen.setdefault(name, now), "lit": last_lit[name], "online": len(mine),
                     "busy": sum(r["busy"] for r in mine), "url": m["instance"]}
    for gone in {n for n in first_seen if n.startswith(group + "-")} - set(vms):
        del first_seen[gone], last_lit[gone]
    return vms


def delete_vm(group, name, url):
    """Unregister a VM's runners, then delete it, so GitHub can't give a job to a dying VM."""
    with lock:
        draining[name] = time.time()  # from now on the broker refuses this VM
    try:
        for r in runners():
            if r["name"].startswith(name + "-"):
                try:
                    github(f"actions/runners/{r['id']}", "DELETE")
                except urllib.error.HTTPError as e:
                    if e.code != 404:  # 404: already gone
                        raise
    except Exception as e:  # 422: it took a job a moment ago. Or GitHub didn't answer. The VM stays.
        with lock:
            draining.pop(name, None)
        print(f"{name}: kept, {e!r}", flush=True)
        return
    # If this call fails, the broker goes on refusing the VM: Google may be deleting it already.
    call(MIGS + group + "/deleteInstances", google_token(), "POST", {"instances": [url]})


def autoscale_forever():
    idle_since = {group: {} for group in GROUPS}
    while True:
        try:
            now = time.time()
            with lock:
                for name in [n for n, t in draining.items() if now - t > 900]:
                    del draining[name]
            waiting, all_runners = queued_jobs(), runners()
            for group in GROUPS:
                if not call(MIGS + group, google_token())["status"]["isStable"]:
                    continue  # one change at a time
                vms = read_vms(group, now, all_runners)
                action = decide(now, waiting[group], vms, idle_since[group])
                if not action:
                    continue
                print(f"{group}: queued={waiting[group]} vms={len(vms)} -> {action[0]} {action[1]}", flush=True)
                if action[0] == "resize":
                    call(f"{MIGS}{group}/resize?size={action[1]}", google_token(), "POST")
                else:
                    delete_vm(group, action[1], vms[action[1]]["url"])
        except Exception as e:  # GitHub or Google had a bad moment: try again next pass
            print(f"pass failed: {e!r}", flush=True)
        time.sleep(30)


# ---------- the broker ----------
def identify(token):
    """Check a VM's Google-signed identity. Returns its name and its group."""
    keys = cached("certs", 3600, lambda: jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs"))
    claims = jwt.decode(token, keys.get_signing_key_from_jwt(token).key, algorithms=["RS256"],
                        audience="runner-broker", issuer="https://accounts.google.com")
    vm = claims["google"]["compute_engine"]
    group = vm["instance_name"].rpartition("-")[0]
    # The account and the name must belong to the same group of the same project.
    if (vm["project_id"] != PROJECT or group not in GROUPS
            or claims.get("email") != f"{group}@{PROJECT}.iam.gserviceaccount.com"):
        raise PermissionError("not one of our CI machines")
    return vm["instance_name"], group


class Broker(BaseHTTPRequestHandler):
    timeout = 20

    def do_POST(self):
        try:
            name, group = identify(self.headers.get("Authorization", "").removeprefix("Bearer "))
            with lock:
                if name in draining:
                    return self.reply(503, "draining")
            # The name and the label come from here, never from the request.
            jit = github("actions/runners/generate-jitconfig", "POST", {
                "name": f"{name}-{time.time_ns() // 1000000:x}", "runner_group_id": 1, "labels": [GROUPS[group]["label"]]})
            with lock:
                if name in draining:  # it was picked for deletion while GitHub was answering
                    return self.reply(503, "draining")
            self.reply(200, jit["encoded_jit_config"])
        except urllib.error.HTTPError as e:
            self.reply(502, f"GitHub answered {e.code}")
        except Exception as e:
            print(f"refused {self.client_address[0]}: {e!r}", flush=True)
            self.reply(403, "refused")

    def reply(self, code, text):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=autoscale_forever, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Broker).serve_forever()
