#!/usr/bin/env python3
"""The portal as a desktop program: its own window instead of a browser tab.

    desktop.py [hub options]        start the portal and open its window
    desktop.py --install-gui        fetch the window library (pywebview), once
    desktop.py --check-gui          exit 0 if a window can be opened

Starts hub.py (same options; --open is implied) and shows it in a window.
Closing the window stops the portal and the servers it started. If a portal
is already running on the port, the window just shows it and leaves it
running when closed.

The window comes from pywebview, which uses the system's own web view
(WebKit on a Mac, WebView2 on Windows), so nothing as heavy as a browser is
bundled. It is kept in the user's folder, one copy per Python version,
beside the notes: pylib-<major>.<minor>. Where it is missing, Windows opens
Edge (or Chrome) as an app window with its own profile, which behaves the
same; a Mac without it exits with code 3 and the launcher falls back to the
browser.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = pathlib.Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(HERE))
from hub import user_dir  # noqa: E402  (stdlib only, no side effects)

NAME = "פורטל הספרייה"
LIB = user_dir() / f"pylib-{sys.version_info[0]}.{sys.version_info[1]}"
LOG = user_dir() / "portal.log"
NO_GUI = 3

LOADING = """<!doctype html><html dir="rtl"><meta charset="utf-8">
<body style="margin:0;height:100vh;display:grid;place-items:center;
background:#f7f3ec;color:#5b4632;font:20px -apple-system,'Segoe UI',sans-serif">
<div style="text-align:center"><div style="font-size:42px">📖</div>
<p>פותח את הפורטל…</p>
<p style="font-size:14px;opacity:.7">בפעם הראשונה זה יכול לקחת דקה</p></div>"""

FAILED = """<!doctype html><html dir="rtl"><meta charset="utf-8">
<body style="margin:0;height:100vh;display:grid;place-items:center;
background:#f7f3ec;color:#7a2b1b;font:18px -apple-system,'Segoe UI',sans-serif">
<div style="text-align:center;max-width:36em"><p>הפורטל לא עלה.</p>
<p style="font-size:14px;color:#5b4632">פרטים ביומן: {log}</p></div>"""


# ---- the window library ---------------------------------------------------

def load_webview():
    if LIB.is_dir() and str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))
    try:
        import webview  # noqa: F401
        return webview
    except ImportError:
        return None


def install_gui():
    """pip install pywebview into LIB. Uses a fresh pip from a temporary
    folder: Apple's Python ships a pip too old to pick the right wheels."""
    if load_webview():
        print("pywebview: already installed")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        pip = [sys.executable, "-m", "pip", "--disable-pip-version-check", "-q"]
        env = dict(os.environ)
        if subprocess.call(pip + ["install", "--target", tmp, "pip"]) == 0:
            env["PYTHONPATH"] = tmp
        tmp_lib = LIB.with_name(LIB.name + ".new")
        shutil.rmtree(tmp_lib, ignore_errors=True)
        rc = subprocess.call(pip + ["install", "--prefer-binary", "--target",
                                    str(tmp_lib), "pywebview"], env=env)
    if rc != 0:
        shutil.rmtree(tmp_lib, ignore_errors=True)
        print("pywebview: install failed")
        return 1
    shutil.rmtree(LIB, ignore_errors=True)
    tmp_lib.rename(LIB)
    print("pywebview: installed" if load_webview() else "pywebview: installed but does not load")
    return 0 if load_webview() else 1


# ---- the portal process ---------------------------------------------------

def arg_value(args, name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def answering(base):
    try:
        with urllib.request.urlopen(base + "api/projects", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


class Portal:
    """hub.py as a child process, or a portal that was already running."""

    def __init__(self, args):
        self.args = [a for a in args if a != "--open"]
        port = arg_value(self.args, "--port") or "8780"
        self.base = f"http://127.0.0.1:{port}/"
        self.proc = None
        self.url = None
        self.ready = threading.Event()

    def start(self):
        if answering(self.base):
            pid = arg_value(self.args, "--open-project")
            self.url = self.base + (f"p/{pid}/" if pid else "")
            self.ready.set()
            return
        log = open(LOG, "a", encoding="utf-8")
        log.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} desktop\n")
        log.flush()
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True
        env = dict(os.environ, PORTAL_PARENT_PID=str(os.getpid()))
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(HERE / "hub.py")] + self.args, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", **kw)

        def pump():
            for line in self.proc.stdout:
                log.write(line)
                log.flush()
                if line.startswith("portal on "):
                    self.url = line.split("portal on ", 1)[1].strip()
                    self.ready.set()
            log.close()
            self.ready.set()      # it exited: stop waiting either way
        threading.Thread(target=pump, daemon=True).start()

    def wait(self, timeout=180):
        self.ready.wait(timeout)
        if self.url and self.proc:
            # The line comes just before serve_forever(); give it a moment.
            for _ in range(40):
                if answering(self.base):
                    break
                time.sleep(0.1)
        return self.url

    def stop(self):
        p = self.proc
        if not p or p.poll() is not None:
            return
        if os.name == "nt":
            # No SIGTERM on Windows: take the whole tree, servers included.
            subprocess.call(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            p.terminate()         # hub's atexit stops the servers it started
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


# ---- windows --------------------------------------------------------------

def mac_identity():
    """Without an app bundle of its own the Dock would say "Python" and show
    its rocket; name and icon the running process instead."""
    try:
        from Foundation import NSBundle
        from AppKit import NSApplication, NSImage
    except ImportError:
        return
    info = NSBundle.mainBundle().infoDictionary()
    if info is not None:
        info["CFBundleName"] = NAME
    icon = HERE / "web" / "icon.png"
    if icon.is_file():
        img = NSImage.alloc().initWithContentsOfFile_(str(icon))
        if img:
            NSApplication.sharedApplication().setApplicationIconImage_(img)


def mac_fullscreen():
    """WebKit refuses element.requestFullscreen() (the viewer's full-screen
    button and its F key) unless the web view is created with
    elementFullscreenEnabled; pywebview does not set it, and turning it on
    afterwards has no effect. Hand pywebview a configuration that has it."""
    try:
        import objc
        import WebKit
    except ImportError:
        return
    base = WebKit.WKWebViewConfiguration
    if not base.instancesRespondToSelector_(b"preferences") or \
            not WebKit.WKPreferences.instancesRespondToSelector_(b"setElementFullscreenEnabled:"):
        return            # macOS before 12.3

    class PortalWebViewConfiguration(base):
        def init(self):
            self = objc.super(PortalWebViewConfiguration, self).init()
            if self is not None:
                self.preferences().setElementFullscreenEnabled_(True)
            return self
    WebKit.WKWebViewConfiguration = PortalWebViewConfiguration


def run_webview(webview, portal):
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    if sys.platform == "darwin":
        mac_identity()
        mac_fullscreen()
    win = webview.create_window(NAME, html=LOADING, width=1400, height=900,
                                min_size=(800, 560), text_select=True, zoomable=True)

    def boot():
        portal.start()
        url = portal.wait()
        if url:
            win.load_url(url)
        else:
            win.load_html(FAILED.format(log=LOG))
    webview.start(boot, private_mode=False,
                  storage_path=str(user_dir() / "webview"))


def find_app_browser():
    """Edge ships with Windows 10 and 11; Chrome if it is there instead."""
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    rels = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
    if sys.platform == "darwin":
        cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    else:
        cands = [os.path.join(r, rel) for rel in rels for r in roots if r]
    return next((c for c in cands if os.path.isfile(c)), None)


def run_app_browser(exe, portal):
    """A browser window with no tabs or address bar. Its own profile makes it
    a separate process that ends when its last window closes."""
    portal.start()
    url = portal.wait()
    if not url:
        print(f"the portal did not start; see {LOG}")
        return 1
    profile = user_dir() / "app-window"
    subprocess.call([exe, f"--app={url}", f"--user-data-dir={profile}",
                     "--no-first-run", "--no-default-browser-check",
                     "--window-size=1400,900"])
    return 0


def show_console(show):
    """The .bat launcher's console: hidden while the window is up, shown
    again if something went wrong, so its message can be read."""
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.GetConsoleWindow()
            if h:
                ctypes.windll.user32.ShowWindow(h, 5 if show else 0)
        except Exception:
            pass


def main():
    args = sys.argv[1:]
    if "--install-gui" in args:
        return install_gui()
    webview = load_webview()
    if "--check-gui" in args:
        return 0 if (webview or (os.name == "nt" and find_app_browser())) else NO_GUI
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    portal = Portal(args)
    rc = 1
    try:
        if webview:
            show_console(False)
            run_webview(webview, portal)
            rc = 0
        elif os.name == "nt" and find_app_browser():
            show_console(False)
            rc = run_app_browser(find_app_browser(), portal)
        else:
            print("no window library (pywebview); run with --install-gui")
            rc = NO_GUI
        return rc
    finally:
        portal.stop()
        if rc:
            show_console(True)


if __name__ == "__main__":
    sys.exit(main())
