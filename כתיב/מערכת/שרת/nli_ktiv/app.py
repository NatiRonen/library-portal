"""Entry point for the packaged viewer that ships on the archive drive.

The audience is someone who plugs in a USB drive and double-clicks. There is
no Python on that machine, no terminal, and no internet — so everything is
bundled, every path is discovered rather than configured, and nothing is
fetched. The browser it opens talks only to 127.0.0.1; a local address needs
no network of any kind.

Three things differ from `ktiv.py serve`:

* The corpus is found relative to the executable, so the drive can be mounted
  anywhere and under any name.
* The databases are opened read-only. exFAT has no dependable POSIX locking
  and SQLite taking a write lock there is what hung the viewer before; reads
  are fine (an indexed lookup measured 0.01 s off that drive).
* Anything the viewer needs to write goes to the local machine, never to the
  drive, which may be write-protected, full, or shared with someone else.
"""

import os
import pathlib
import socket
import sys
import threading
import time
import webbrowser

APP_NAME = "Ktiv"
PORT_RANGE = range(8778, 8800)


def base_dir():
    """The folder holding this program, frozen or not."""
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).resolve().parent
    return pathlib.Path(__file__).resolve().parent.parent


def bundled(name):
    """A file packaged inside the executable.

    A one-file build unpacks its bundled data to a temporary directory and
    points sys._MEIPASS at it, so the viewer's HTML is not next to the
    executable at run time the way it is in a source checkout.
    """
    root = getattr(sys, "_MEIPASS", None)
    return pathlib.Path(root) / name if root else base_dir() / name


def find_corpus(start):
    """Locate the `data` directory holding ktiv.sqlite.

    Searched rather than configured: the drive mounts under whatever name the
    host gives it, and inside a macOS .app the executable sits three levels
    below the bundle. Walking up from wherever we are and then trying the
    usual spots covers every layout without asking the user anything.
    """
    seen = []
    for root in [start, *start.parents][:6]:
        for cand in (root / "data", root / "library" / "data", root):
            seen.append(cand)
            if (cand / "ktiv.sqlite").is_file():
                return cand, seen
    return None, seen


def state_dir():
    """A writable place on the local machine for the viewer's own files."""
    if sys.platform == "darwin":
        d = pathlib.Path.home() / "Library" / "Application Support" / APP_NAME
    elif os.name == "nt":
        d = pathlib.Path(os.environ.get("LOCALAPPDATA",
                                        pathlib.Path.home())) / APP_NAME
    else:
        d = pathlib.Path(os.environ.get("XDG_STATE_HOME",
                                        pathlib.Path.home() / ".local/state")) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def free_port():
    for p in PORT_RANGE:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return 0            # let the OS choose


def wait_until_up(port, timeout=180):
    """Block until the port accepts connections, so the browser never opens on
    nothing.

    A plain TCP connect, deliberately, not a request: the socket is bound only
    after every bit of startup work is done, which is exactly the question
    being asked. Probing a real endpoint instead was worse than useless here —
    `/api/stats` counts 485,000 rows twice and takes seconds off a spinning
    drive, so every probe hit its own timeout, the readiness check never
    succeeded, and a server that had been up all along was reported as failed.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def main():
    from . import db, search

    # Frozen console output goes to a pipe more often than a terminal, and a
    # block-buffered "starting up" message that appears only on exit is worse
    # than none at all.
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except (AttributeError, OSError):
        pass

    here = base_dir()
    out_dir, tried = find_corpus(here)
    if out_dir is None:
        print("לא נמצא אוסף כתבי היד.\n"
              "יש להניח את התוכנה לצד תיקיית data שבתוכה ktiv.sqlite.\n")
        print("חיפשתי ב:")
        for c in tried:
            print("   ", c)
        input("\nהקש Enter לסגירה. ")
        return 1

    st = state_dir()
    port = free_port()
    store = db.Store(out_dir / "ktiv.sqlite", readonly=True)

    print(f"אוסף:   {out_dir}")
    print(f"נתונים מקומיים: {st}")
    print(f"כתובת:  http://127.0.0.1:{port}")
    print("\nמכין את האוסף… (בפעם הראשונה זה יכול לקחת דקה)\n")

    t = threading.Thread(
        target=search.serve,
        kwargs=dict(store=store, out_dir=out_dir,
                    viewer_dir=bundled("viewer"), port=port,
                    host="127.0.0.1", state_dir=st),
        daemon=True)
    t.start()

    if wait_until_up(port):
        webbrowser.open(f"http://127.0.0.1:{port}/")
        print("נפתח בדפדפן. אפשר להשאיר את החלון הזה פתוח ברקע.")
        print("לסגירה: סגור חלון זה.\n")
    else:
        print("השרת לא עלה בזמן. נסה שוב, ואם זה חוזר — פנה לתמיכה.\n")
        input("הקש Enter לסגירה. ")
        return 1

    try:
        while t.is_alive():
            t.join(1)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
