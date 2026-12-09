#!/usr/bin/env python3
"""One portal for every collection: a home screen, one shared viewer, and a
pass-through to each project's own server.

The projects keep their servers, databases and harvests exactly as they are.
This process only does three things:

  /                     the home screen (web/index.html)
  /p/<id>/              the shared viewer, for project <id>
  /p/<id>/b/<path>      forwarded to that project's backend as /<path>
  /api/projects         the registry (projects.json) plus whether each is up
  /web/<file>           static files

Adding a collection = one entry in projects.json and, if its API differs from
the existing ones, one adapter in web/adapters/. Standard library only.
"""
import argparse
import atexit
import http.client
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
# The embeddable Python used on Windows does not put the script's own folder
# on the path; userdata.py lives beside this file.
sys.path.insert(0, str(HERE))
WEB = HERE / "web"

# Headers that describe one hop, not the response; never forwarded.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "server", "date"}
PASS_REQ = ("Range", "If-Modified-Since", "If-None-Match", "Content-Type",
            "Accept", "Accept-Language")
CTYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
          ".css": "text/css; charset=utf-8", ".json": "application/json",
          ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


def load_projects(path):
    path = pathlib.Path(path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for p in data.get("projects", []):
        if not p.get("id") or not p.get("backend"):
            continue
        st = p.get("start")
        if st and st.get("cwd"):
            # Relative to the registry, so a copy on a removable drive works
            # whatever letter or mount point the drive gets.
            st["cwd"] = str((path.parent / st["cwd"]).resolve())
        u = urllib.parse.urlparse(p["backend"])
        p["_host"], p["_port"] = u.hostname, u.port or 80
        p["_prefix"] = u.path.rstrip("/")
        out.append(p)
    return out


SYSTEM = "מערכת"          # each project folder keeps its programs here
LITE_MARK = "lite.txt"     # in נתונים/: this copy has no photographs or PDFs


USER_FOLDER = "הערות ומאגרים"   # on the drive, beside the collection folders


def user_dir():
    """Per-machine, on the local disk: caches only (Python libraries, the
    window's profile, logs, backend state). What the reader makes — notes
    and collections — is kept both here and on the drive; see user_places()."""
    name = "פורטל הספרייה"
    if sys.platform == "darwin":
        d = pathlib.Path.home() / "Library" / "Application Support" / name
    elif os.name == "nt":
        d = pathlib.Path(os.environ.get("APPDATA", pathlib.Path.home())) / name
    else:
        d = pathlib.Path.home() / ".local" / "share" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def package_root():
    """In a delivered package the portal sits at <root>/<project>/מערכת/פורטל;
    returns <root>, or None when running from a development checkout. Not
    resolved, so a folder reached through a link is searched where it is."""
    here = pathlib.Path(os.path.abspath(__file__)).parent
    if here.parent.name == SYSTEM and (here.parent / "project.json").is_file():
        return here.parent.parent.parent
    return None


def user_places(root):
    """The two places notes and collections are kept, kept equal: on the
    drive, in <root>/הערות ומאגרים/user.sqlite (the drive is the project's
    source and goes from computer to computer), and on this computer, in
    the per-user folder. Which one the portal works from is chosen in its
    settings (userdata.UserStore); every change is copied to the other.
    Without a package root (a development checkout) only the local one."""
    places = {}
    if root:
        places["drive"] = pathlib.Path(root) / USER_FOLDER / "user.sqlite"
    places["computer"] = user_dir() / "user.sqlite"
    return places


def discover(root):
    """Every project folder beside this one: <root>/*/מערכת/project.json.
    A folder handed over on its own finds only itself; put next to the
    others, the same portal shows them all."""
    out = []
    for child in sorted(pathlib.Path(root).iterdir()):
        mf = child / SYSTEM / "project.json"
        if child.name.startswith(".") or not mf.is_file():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"  skipped {mf}: {e}")
            continue
        base = mf.parent
        port = int(m.get("port", 0))
        p = {k: v for k, v in m.items() if k not in ("server", "data", "port")}
        p["backend"] = f"http://127.0.0.1:{port}"
        p["folder"] = child.name
        # Written by publish.sh; absent in a drive built by hand.
        try:
            p["version"] = (base / "version.txt").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        data = next((str((base / d).resolve()) for d in m.get("data", [])
                     if (base / d).is_dir()), None)
        # A lite copy (package/lite.sh): the catalogue and search only, no
        # photographs or PDFs. Marked in the data folder, which no update
        # touches -- project.json is replaced by every update.
        if data and (pathlib.Path(data) / LITE_MARK).is_file():
            p["lite"] = True
            if p.get("lite_description"):
                p["description"] = p["lite_description"]
        p.pop("lite_description", None)
        srv = m.get("server")
        if srv and data:
            # A lite copy keeps its own state: Ktiv's pdf_index.sqlite there
            # lists the full drive's PDFs, which a lite copy does not have.
            state = user_dir() / (p["id"] + ("-lite" if p.get("lite") else ""))
            state.mkdir(exist_ok=True)
            subst = {"{data}": data, "{state}": str(state)}
            cmd = []
            for a in srv["cmd"]:
                for k, v in subst.items():
                    a = a.replace(k, v)
                cmd.append(a)
            # "{port}" stays in: the port is chosen when the backend starts.
            # A delivered portal only ever talks to backends it started, so a
            # program already on that port — another copy's server, an old
            # viewer on the machine it was built on — is never mistaken for
            # this drive's collection.
            p["start"] = {"cwd": str((base / srv.get("cwd", ".")).resolve()),
                          "cmd": cmd, "own": True}
        elif srv:
            p["problem"] = "תיקיית הנתונים של האוסף לא נמצאה"
        # A folder copied off the drive it was prepared for (lock.py).
        import lock
        if lock.check(child) == "bad":
            p["locked"] = True
        out.append(p)
    out.sort(key=lambda p: (p.get("order", 99), p["id"]))
    for p in out:
        u = urllib.parse.urlparse(p["backend"])
        p["_host"], p["_port"], p["_prefix"] = u.hostname, u.port or 80, ""
    return out


def update_info():
    """Where new versions are published (build.sh writes update-repo.txt next
    to the portal), so the pages can say when a newer one exists."""
    f = pathlib.Path(os.path.abspath(__file__)).parent / "update-repo.txt"
    try:
        return {"update_repo": f.read_text(encoding="utf-8").strip()}
    except OSError:
        return {}


def is_up(p, timeout=1.5):
    if (p.get("start") or {}).get("own"):
        proc = p.get("_proc")
        if proc is None or proc.poll() is not None:
            return False          # whatever answers on the port is not ours
    try:
        c = http.client.HTTPConnection(p["_host"], p["_port"], timeout=timeout)
        # The page itself, not /api/stats: the Genizah counts every image
        # table for its stats, which on a cold USB drive takes seconds.
        c.request("GET", p["_prefix"] + p.get("probe", "/"))
        r = c.getresponse()
        r.read()
        c.close()
        return r.status < 500
    except OSError:
        return False


def running(p):
    """A backend this portal started that has not exited. It may still be
    loading and not answer yet: off a slow or busy drive the Genizah reads
    for many minutes before it listens."""
    proc = p.get("_proc")
    return proc is not None and proc.poll() is None


CHILDREN = []


def port_free(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_port(want):
    """The registry's port if nothing holds it, else any free one."""
    if want and port_free(want):
        return want
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_START_LOCK = threading.Lock()


def start_backend(p):
    """Start one backend if it is down and the registry knows how. Safe to
    call from several request threads: the lock makes the first one start it
    and the rest find it up, or still loading. A backend that is already
    running (launchd, or another portal) is left alone and is not stopped
    when the portal exits."""
    st = p.get("start")
    if not st:
        return False
    with _START_LOCK:
        own = st.get("own")
        if own:
            if running(p):
                # Up, or still loading. Starting another copy here, each time
                # the collection was opened, left two and three servers
                # reading the same drive, and none of them came up sooner.
                return is_up(p, timeout=0.5)
        elif is_up(p, timeout=0.5):
            return True
        cwd = pathlib.Path(st.get("cwd", "."))
        if not cwd.is_dir():
            print(f"  {p['id']}: backend down and {cwd} is not mounted — skipped")
            return False
        cmd = list(st["cmd"])
        if own:
            port = pick_port(p["_port"])
            if port != p["_port"]:
                print(f"  {p['id']}: port {p['_port']} is taken by another program — using {port}")
            p["_port"] = port
            p["backend"] = f"http://127.0.0.1:{port}"
            cmd = [a.replace("{port}", str(port)) for a in cmd]
        if cmd and cmd[0] in ("python3", "python"):
            cmd[0] = sys.executable
        log = open(user_dir() / f"{p['id']}-backend.log", "ab")
        proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=log, stderr=log,
                                start_new_session=(os.name != "nt"))
        CHILDREN.append(proc)
        p["_proc"] = proc
        for _ in range(120):
            if proc.poll() is not None or is_up(p, timeout=0.5):
                break
            time.sleep(0.5)
        ok = proc.poll() is None
        print(f"  {p['id']}: started backend (pid {proc.pid})"
              + ("" if ok else " — it exited, see the log"))
        return ok


def start_backends(projects, only=None):
    """Start the backends that are down. With `only`, just those ids now; the
    rest start the first time someone opens them."""
    for p in projects:
        if only and p["id"] not in only:
            continue
        start_backend(p)


def stop_children():
    for proc in CHILDREN:
        if proc.poll() is None:
            try:
                if os.name == "nt":
                    proc.terminate()
                else:
                    os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass


LOCKED_PAGE = """<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<title>העותק אינו מורשה</title><style>body{font-family:system-ui,sans-serif;background:#f6f4ef;
color:#222;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
div{max-width:32em;padding:2em;text-align:center;line-height:1.6}h1{font-size:1.4em}</style>
</head><body><div><h1>העותק הזה אינו מורשה</h1>
<p>התוכנה הוכנה עבור כונן מסוים, והיא לא פועלת מעותק שהועבר לכונן או למחשב אחר.</p>
<p>לקבלת עותק משלך יש לפנות למי שמסר לך את הכונן.</p></div></body></html>"""


def make_handler(projects, registry_path, store, locked=False):
    by_id = {p["id"]: p for p in projects}

    def user_get(path, one):
        # The copy in use now: the settings screen can switch it.
        user = store.data
        if path == "/api/user/storage":
            return store.status()
        if path == "/api/user/notes":
            return user.notes(one("project"), one("q"))
        if path == "/api/user/collections":
            return user.collections(one("project"))
        if path == "/api/user/collection":
            return user.members(int(one("id") or 0), one("project"))
        if path == "/api/user/state":
            return user.state(one("project"), one("key"))
        if path == "/api/user/marks":
            return user.marks(one("project"))
        if path == "/api/user/search":
            return user.search(one("project"), one("q"))
        if path == "/api/user/row":
            return {"row": user.row(one("project"), one("key"))}
        if path == "/api/user/summary":
            return user.summary(one("project"))
        return None

    # Method names, looked up on the copy in use when the request comes.
    USER_POST = {
        "/api/user/notes/add": "add_note",
        "/api/user/notes/add_many": "add_notes",
        "/api/user/notes/edit": "edit_note",
        "/api/user/notes/delete": "delete_note",
        "/api/user/collections/add": "create_collection",
        "/api/user/collections/rename": "rename_collection",
        "/api/user/collections/delete": "delete_collection",
        "/api/user/members/add": "add_member",
        "/api/user/members/delete": "remove_member",
        "/api/user/members/add_many": "add_members",
        "/api/user/members/delete_many": "remove_members",
        "/api/user/members/move": "move_members",
    }

    # The settings screen: which copy to work from, clearing the drive's.
    STORAGE_POST = {
        "/api/user/storage/use": lambda d: store.use(d["source"]),
        "/api/user/storage/clear": lambda d: store.clear(d["place"]),
        "/api/user/storage/enable": lambda d: store.enable(d["place"]),
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = "library-portal"
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        # ---- helpers -------------------------------------------------------
        def _send(self, code, body, ctype="application/json; charset=utf-8",
                  extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _static(self, rel):
            f = (WEB / rel).resolve()
            if not str(f).startswith(str(WEB)) or not f.is_file():
                return self._send(404, '{"error":"not found"}')
            # No heuristic caching: edits to the viewer must show on reload.
            return self._send(200, f.read_bytes(),
                              CTYPES.get(f.suffix, "application/octet-stream"),
                              {"Cache-Control": "no-cache"})

        def _registry(self):
            public = []
            for p in projects:
                public.append({k: v for k, v in p.items()
                               if not k.startswith("_") and k != "start"})
            # Probe in parallel so one dead backend costs ~1.5 s, not n×.
            ups = {}
            ts = [threading.Thread(target=lambda p=p: ups.__setitem__(p["id"], is_up(p)))
                  for p in projects]
            [t.start() for t in ts]
            [t.join() for t in ts]
            for p, pub in zip(projects, public):
                pub["up"] = ups.get(p["id"], False)
                # Started and still loading: the pages say so, not "off".
                pub["starting"] = not pub["up"] and running(p)
            return self._send(200, json.dumps({"projects": public, **update_info()},
                                              ensure_ascii=False))

        def _proxy(self, p, rest, query):
            path = p["_prefix"] + "/" + rest + (("?" + query) if query else "")
            body = None
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                body = self.rfile.read(n)
            hdrs = {k: self.headers[k] for k in PASS_REQ if self.headers.get(k)}
            st = p.get("start")
            if st and st.get("own") and not running(p):
                start_backend(p)
            try:
                c = http.client.HTTPConnection(p["_host"], p["_port"], timeout=300)
                c.request(self.command, path, body=body, headers=hdrs)
                r = c.getresponse()
            except OSError as e:
                # Down: start it on first use (a collection launched from
                # another folder's file), then try once more.
                if p.get("start") and start_backend(p):
                    try:
                        c = http.client.HTTPConnection(p["_host"], p["_port"], timeout=300)
                        c.request(self.command, path, body=body, headers=hdrs)
                        r = c.getresponse()
                        e = None
                    except OSError as e2:
                        e = e2
                if e is not None:
                    return self._send(502, json.dumps(
                        {"error": "backend_down", "project": p["id"],
                         "starting": running(p), "detail": str(e)},
                        ensure_ascii=False))
            self.send_response(r.status)
            length = r.getheader("Content-Length")
            for k, v in r.getheaders():
                if k.lower() not in HOP and k.lower() != "content-length" \
                        and k.lower() != "set-cookie":
                    self.send_header(k, v)
            if length is not None:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                if self.command == "HEAD":
                    return
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    if length is None:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    else:
                        self.wfile.write(chunk)
                if length is None:
                    self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                c.close()

        # ---- routing -------------------------------------------------------
        def _route(self):
            u = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(u.path)
            if locked and not path.startswith("/web/"):
                if path.startswith("/api/"):
                    return self._send(403, '{"error":"locked copy"}')
                return self._send(403, LOCKED_PAGE, "text/html; charset=utf-8",
                                  {"Cache-Control": "no-store"})
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path == "/api/projects":
                return self._registry()
            if path in ("/my", "/my/"):
                return self._static("my.html")
            if path in ("/settings", "/settings/"):
                return self._static("settings.html")
            if path.startswith("/api/user/"):
                qs = urllib.parse.parse_qs(u.query)
                res = user_get(path, lambda k: (qs.get(k) or [None])[0])
                if res is None:
                    return self._send(404, '{"error":"no route"}')
                return self._send(200, json.dumps(res, ensure_ascii=False),
                                  extra={"Cache-Control": "no-store"})
            if path.startswith("/web/"):
                return self._static(path[len("/web/"):])
            if path.startswith("/p/"):
                pid, _, rest = path[3:].partition("/")
                p = by_id.get(pid)
                if not p:
                    return self._send(404, '{"error":"no such project"}')
                if not rest and not u.path.endswith("/"):
                    # Relative URLs in the viewer assume the trailing slash.
                    self.send_response(301)
                    self.send_header("Location", f"/p/{pid}/" +
                                     (("?" + u.query) if u.query else ""))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if rest.startswith("b/"):
                    # Forward the raw (still-quoted) tail, so file names with
                    # spaces or Hebrew reach the backend exactly as sent.
                    raw = u.path.split("/b/", 1)[1]
                    return self._proxy(p, raw, u.query)
                if rest.rstrip("/") == "my":
                    # The same additions page, held inside this one collection.
                    return self._static("my.html")
                if p.get("start"):
                    # Warm it up while the page loads.
                    threading.Thread(target=start_backend, args=(p,),
                                     daemon=True).start()
                return self._static("viewer.html")
            return self._send(404, '{"error":"no route"}')

        def do_GET(self):
            try:
                self._route()
            except (BrokenPipeError, ConnectionResetError):
                pass

        do_HEAD = do_GET

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            if (u.path in USER_POST or u.path in STORAGE_POST) and not locked:
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    d = json.loads(self.rfile.read(n) or b"{}")
                    if u.path in STORAGE_POST:
                        res = STORAGE_POST[u.path](d)
                    else:
                        res = getattr(store.data, USER_POST[u.path])(d)
                        if "error" not in res:
                            store.changed()    # copied to the other place
                except (ValueError, KeyError, TypeError) as e:
                    res = {"error": f"bad request: {e}"}
                return self._send(400 if "error" in res else 200,
                                  json.dumps(res, ensure_ascii=False))
            if u.path.startswith("/p/") and "/b/" in u.path:
                pid = u.path[3:].split("/", 1)[0]
                p = by_id.get(pid)
                if p and not locked:
                    return self._proxy(p, u.path.split("/b/", 1)[1], u.query)
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            self._send(404, '{"error":"no route"}')

    return Handler


def watch_parent():
    """Started by desktop.py (its window): stop when that process is gone,
    however it went, so a killed window leaves no portal or servers behind.
    Its own session means the hub is not killed along with it; once orphaned
    its parent becomes launchd/init, which is what this looks for."""
    parent = os.environ.get("PORTAL_PARENT_PID")
    if not parent or os.name == "nt":
        return

    def run():
        while os.getppid() == int(parent):
            time.sleep(2)
        # No print: stdout was a pipe to that process, and writing to it
        # now would kill this thread before it stops anything.
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=run, daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--host", default="127.0.0.1",
                    help="localhost only: the portal forwards writes (page "
                         "rotation) that the backends allow from localhost")
    ap.add_argument("--projects", default=None,
                    help="a projects.json registry (development). Without it, a "
                         "delivered package finds its project folders by itself")
    ap.add_argument("--root", default=None,
                    help="look for project folders here instead")
    ap.add_argument("--userdb", default=None,
                    help="keep your notes and collections in this one file only "
                         f"(default: in '{USER_FOLDER}' on the drive and on this "
                         "computer, kept equal)")
    ap.add_argument("--open", action="store_true",
                    help="open the browser once the portal is up")
    ap.add_argument("--start", action="append", metavar="ID",
                    help="start only this collection's backend now (repeatable); "
                         "the others start when first opened")
    ap.add_argument("--open-project", metavar="ID",
                    help="open the browser on this collection instead of the home screen")
    ap.add_argument("--no-start", action="store_true",
                    help="do not start backends that are down")
    args = ap.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("the portal binds localhost only — see --help")

    root = args.root or (None if args.projects else package_root())
    if root:
        projects = discover(root)
        print(f"library portal — {len(projects)} projects found in {root}")
        bad = [p["id"] for p in projects if p.get("locked")]
        projects = [p for p in projects if not p.get("locked")]
        if bad:
            print(f"  not authorised on this drive (copied?): {', '.join(bad)}")
        locked = bool(bad) and not projects
    else:
        projects = load_projects(args.projects or HERE / "projects.json")
        print(f"library portal — {len(projects)} projects")
        locked = False
    if locked:
        print("  this copy is not authorised: serving only the notice page")
    if not args.no_start:
        atexit.register(stop_children)
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    watch_parent()
    if not args.no_start:
        start_backends(projects, args.start)
    for p in projects:
        print(f"  {p['id']:<10} {p['backend']:<26} "
              f"{'up' if is_up(p) else 'DOWN'}")
    from userdata import UserStore
    places = {"computer": pathlib.Path(args.userdb)} if args.userdb else user_places(root)
    store = UserStore(places, user_dir() / "settings.json")
    for k, f in places.items():
        note = ", in use" if k == store.source else ", cleared: not kept here" if k in store.off else ""
        print(f"  your notes and collections ({k}{note}): {f}")
    srv = ThreadingHTTPServer((args.host, args.port),
                              make_handler(projects, args.projects, store, locked))
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{args.port}/"
    if args.open_project and any(p["id"] == args.open_project for p in projects):
        url += f"p/{args.open_project}/"
    elif len(projects) == 1:
        url += f"p/{projects[0]['id']}/"
    print(f"portal on {url}")
    if args.open:
        import webbrowser
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
