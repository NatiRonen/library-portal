"""The reader's own additions: notes and collections ("מאגרים").

Kept in the portal's own database, never in a project's: the Genizah archive
is served read-only, Ktiv's database belongs to the harvest, and a note has
to survive either being rebuilt. The database is kept in two places, on the
drive and on this computer (hub.user_places); UserStore, at the end, keeps
them equal and lets the settings screen choose which one is worked from.

Everything is addressed by (project, key, page): `key` is the record key the
adapter gives a row, `page` is a page id inside it, '' for the whole record.
Each item keeps a snapshot of the row (and of the page) taken when it was
first annotated, so the "my additions" screen and the search can show and
open an item without asking its backend.
"""
import contextlib
import json
import os
import pathlib
import sqlite3
import threading
import time

# The database lives on the drive (exFAT, moved between Macs and Windows
# machines, sometimes pulled out): a plain rollback journal, not WAL, so the
# whole state is in the one file and nothing depends on shared memory.
SCHEMA = """
PRAGMA journal_mode = DELETE;
CREATE TABLE IF NOT EXISTS items (
    project TEXT NOT NULL, key TEXT NOT NULL, page TEXT NOT NULL DEFAULT '',
    title TEXT, sub TEXT, page_label TEXT, thumb TEXT,
    row_json TEXT, page_json TEXT, created REAL, updated REAL,
    PRIMARY KEY (project, key, page));
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY, project TEXT NOT NULL, key TEXT NOT NULL,
    page TEXT NOT NULL DEFAULT '', text TEXT NOT NULL,
    created REAL, updated REAL);
CREATE INDEX IF NOT EXISTS ix_notes_item ON notes(project, key);
CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY, project TEXT, name TEXT NOT NULL COLLATE NOCASE,
    created REAL, used REAL, UNIQUE(project, name));
CREATE TABLE IF NOT EXISTS members (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    project TEXT NOT NULL, key TEXT NOT NULL, page TEXT NOT NULL DEFAULT '',
    added REAL, PRIMARY KEY (collection_id, project, key, page));
CREATE INDEX IF NOT EXISTS ix_members_item ON members(project, key);
"""


class UserData:
    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        with self._c() as c:
            c.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Collections belong to one project since 2026-11-25 (each collection
        is its own world: the Genizah folder goes to people who never see
        Ktiv). Older databases had one global list with a global unique
        name; each collection goes to the project its items come from."""
        c = sqlite3.connect(str(self.path), timeout=30)
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(collections)")]
            if "project" in cols:
                return
            c.execute("PRAGMA foreign_keys = OFF")
            c.executescript("""
                BEGIN;
                CREATE TABLE collections_new (
                    id INTEGER PRIMARY KEY, project TEXT, name TEXT NOT NULL COLLATE NOCASE,
                    created REAL, used REAL, UNIQUE(project, name));
                INSERT INTO collections_new(id, project, name, created, used)
                  SELECT c.id, (SELECT CASE WHEN COUNT(DISTINCT m.project)=1
                                THEN max(m.project) END FROM members m
                                WHERE m.collection_id=c.id), c.name, c.created, c.used
                  FROM collections c;
                DROP TABLE collections;
                ALTER TABLE collections_new RENAME TO collections;
                COMMIT;""")
        finally:
            c.close()

    @contextlib.contextmanager
    def _c(self):
        """One connection per use, committed (or rolled back) and closed at
        the end: an open handle would keep Windows from replacing the file
        when the other copy is written over it (UserStore)."""
        c = sqlite3.connect(str(self.path), timeout=30)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys = ON")
            with c:
                yield c
        finally:
            c.close()

    # ---- items ---------------------------------------------------------
    def _touch(self, c, d):
        """Insert or refresh the snapshot for (project, key, page)."""
        now = time.time()
        row, page = d.get("row") or {}, d.get("pageinfo") or {}
        c.execute(
            "INSERT INTO items(project,key,page,title,sub,page_label,thumb,"
            "row_json,page_json,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project,key,page) DO UPDATE SET "
            "title=coalesce(excluded.title,title), sub=coalesce(excluded.sub,sub),"
            "page_label=coalesce(excluded.page_label,page_label),"
            "thumb=coalesce(excluded.thumb,thumb),"
            "row_json=coalesce(excluded.row_json,row_json),"
            "page_json=coalesce(excluded.page_json,page_json),updated=excluded.updated",
            (d["project"], d["key"], d.get("page") or "", row.get("title"),
             row.get("sub"), page.get("label") or page.get("caption"),
             page.get("thumb") or d.get("thumb"),
             json.dumps(row, ensure_ascii=False) if row else None,
             json.dumps(page, ensure_ascii=False) if page else None, now, now))

    def _prune(self, c, project, key, page):
        """Drop an item snapshot nothing refers to any more."""
        c.execute(
            "DELETE FROM items WHERE project=? AND key=? AND page=? "
            "AND NOT EXISTS(SELECT 1 FROM notes n WHERE n.project=items.project "
            " AND n.key=items.key AND n.page=items.page) "
            "AND NOT EXISTS(SELECT 1 FROM members m WHERE m.project=items.project "
            " AND m.key=items.key AND m.page=items.page)", (project, key, page))

    @staticmethod
    def _item(r):
        d = dict(r)
        for k in ("row_json", "page_json"):
            v = d.pop(k, None)
            d[k[:-5]] = json.loads(v) if v else None
        return d

    def row(self, project, key):
        with self._c() as c:
            r = c.execute("SELECT row_json FROM items WHERE project=? AND key=? "
                          "AND row_json IS NOT NULL ORDER BY page='' DESC LIMIT 1",
                          (project, key)).fetchone()
        return json.loads(r["row_json"]) if r else None

    # ---- notes ---------------------------------------------------------
    def add_note(self, d):
        text = (d.get("text") or "").strip()
        if not text:
            return {"error": "empty"}
        now = time.time()
        with self.lock, self._c() as c:
            self._touch(c, d)
            cur = c.execute("INSERT INTO notes(project,key,page,text,created,updated)"
                            " VALUES(?,?,?,?,?,?)",
                            (d["project"], d["key"], d.get("page") or "", text, now, now))
            return {"ok": True, "id": cur.lastrowid}

    def add_notes(self, d):
        """The same note on several items (the list's multi-select)."""
        text = (d.get("text") or "").strip()
        items = [x for x in d.get("items") or [] if x.get("key")]
        if not text or not items:
            return {"error": "empty"}
        now = time.time()
        with self.lock, self._c() as c:
            for x in items:
                self._touch(c, x)
                c.execute("INSERT INTO notes(project,key,page,text,created,updated)"
                          " VALUES(?,?,?,?,?,?)",
                          (x["project"], x["key"], x.get("page") or "", text, now, now))
        return {"ok": True, "n": len(items)}

    def edit_note(self, d):
        text = (d.get("text") or "").strip()
        with self.lock, self._c() as c:
            if not text:
                return self._delete_note(c, int(d["id"]))
            c.execute("UPDATE notes SET text=?, updated=? WHERE id=?",
                      (text, time.time(), int(d["id"])))
        return {"ok": True}

    def delete_note(self, d):
        with self.lock, self._c() as c:
            return self._delete_note(c, int(d["id"]))

    def _delete_note(self, c, nid):
        r = c.execute("SELECT project,key,page FROM notes WHERE id=?", (nid,)).fetchone()
        c.execute("DELETE FROM notes WHERE id=?", (nid,))
        if r:
            self._prune(c, r["project"], r["key"], r["page"])
        return {"ok": True}

    def notes(self, project=None, q=None, limit=2000):
        sql = ("SELECT n.id, n.project, n.key, n.page, n.text, n.created, n.updated,"
               " i.title, i.sub, i.page_label, i.thumb FROM notes n LEFT JOIN items i"
               " ON i.project=n.project AND i.key=n.key AND i.page=n.page WHERE 1=1")
        args = []
        if project:
            sql += " AND n.project=?"; args.append(project)
        for w in (q or "").split():
            sql += " AND (n.text LIKE ? OR i.title LIKE ? OR i.sub LIKE ?)"
            args += [f"%{w}%"] * 3
        sql += " ORDER BY n.updated DESC LIMIT ?"
        args.append(limit)
        with self._c() as c:
            return [dict(r) for r in c.execute(sql, args)]

    # ---- collections ---------------------------------------------------
    # A collection with no project (an empty one from before collections
    # were per project) shows in every project, so it is not lost.
    def collections(self, project=None):
        where, args = ("WHERE c.project=? OR c.project IS NULL ", [project]) if project else ("", [])
        with self._c() as c:
            return [dict(r) for r in c.execute(
                "SELECT c.id, c.project, c.name, c.created, c.used, COUNT(m.key) n,"
                " (SELECT i.thumb FROM members m2 JOIN items i ON i.project=m2.project"
                "  AND i.key=m2.key AND i.page=m2.page WHERE m2.collection_id=c.id"
                "  AND i.thumb IS NOT NULL ORDER BY m2.added DESC LIMIT 1) thumb "
                "FROM collections c LEFT JOIN members m ON m.collection_id=c.id " + where +
                "GROUP BY c.id ORDER BY coalesce(c.used,c.created) DESC", args)]

    def _collection_id(self, c, d):
        if d.get("collection_id"):
            return int(d["collection_id"])
        name = (d.get("name") or "").strip()
        if not name:
            raise ValueError("collection name required")
        project = d.get("project") or None
        r = c.execute("SELECT id FROM collections WHERE name=? AND"
                      " (project=? OR project IS NULL) ORDER BY project IS NULL",
                      (name, project)).fetchone()
        if r:
            return r["id"]
        return c.execute("INSERT INTO collections(project,name,created) VALUES(?,?,?)",
                         (project, name, time.time())).lastrowid

    def create_collection(self, d):
        with self.lock, self._c() as c:
            try:
                return {"ok": True, "id": self._collection_id(c, d)}
            except ValueError as e:
                return {"error": str(e)}

    def rename_collection(self, d):
        name = (d.get("name") or "").strip()
        if not name:
            return {"error": "name required"}
        with self.lock, self._c() as c:
            try:
                c.execute("UPDATE collections SET name=? WHERE id=?", (name, int(d["id"])))
            except sqlite3.IntegrityError:
                return {"error": "כבר יש מאגר בשם הזה"}
        return {"ok": True}

    def delete_collection(self, d):
        with self.lock, self._c() as c:
            gone = c.execute("SELECT project,key,page FROM members WHERE collection_id=?",
                             (int(d["id"]),)).fetchall()
            c.execute("DELETE FROM members WHERE collection_id=?", (int(d["id"]),))
            c.execute("DELETE FROM collections WHERE id=?", (int(d["id"]),))
            for r in gone:
                self._prune(c, r["project"], r["key"], r["page"])
        return {"ok": True}

    def add_member(self, d):
        return self.add_members({**d, "items": [d]})

    def add_members(self, d):
        """Add several items to one collection in one go (the list's
        multi-select). `items` are targets like add_member's; the collection
        is `collection_id` or `name` (created when new) of `project`."""
        items = [x for x in d.get("items") or [] if x.get("key")]
        if not items:
            return {"error": "nothing selected"}
        with self.lock, self._c() as c:
            try:
                cid = self._collection_id(c, d)
            except ValueError as e:
                return {"error": str(e)}
            # An old project-less collection becomes this project's on first use.
            c.execute("UPDATE collections SET project=? WHERE id=? AND project IS NULL",
                      (items[0]["project"], cid))
            now, added = time.time(), 0
            for x in items:
                self._touch(c, x)
                added += c.execute(
                    "INSERT OR IGNORE INTO members(collection_id,project,key,page,added)"
                    " VALUES(?,?,?,?,?)",
                    (cid, x["project"], x["key"], x.get("page") or "", now)).rowcount
            c.execute("UPDATE collections SET used=? WHERE id=?", (now, cid))
            name = c.execute("SELECT name FROM collections WHERE id=?", (cid,)).fetchone()["name"]
        return {"ok": True, "collection_id": cid, "name": name,
                "added": added, "already": len(items) - added}

    def remove_member(self, d):
        return self.remove_members({"collection_id": d["collection_id"], "items": [d]})

    def remove_members(self, d):
        cid = int(d["collection_id"])
        with self.lock, self._c() as c:
            for x in d.get("items") or []:
                c.execute("DELETE FROM members WHERE collection_id=? AND project=? AND key=? AND page=?",
                          (cid, x["project"], x["key"], x.get("page") or ""))
                self._prune(c, x["project"], x["key"], x.get("page") or "")
        return {"ok": True}

    def move_members(self, d):
        """Move (or, with copy=true, copy) items from one collection to
        another, keeping when each was first added."""
        src = int(d["from"])
        items = d.get("items") or []
        with self.lock, self._c() as c:
            try:
                dst = self._collection_id(c, {"collection_id": d.get("to"), "name": d.get("name"),
                                              "project": d.get("project")})
            except ValueError as e:
                return {"error": str(e)}
            if dst == src:
                return {"error": "זה אותו מאגר"}
            now, moved = time.time(), 0
            for x in items:
                k = (x["project"], x["key"], x.get("page") or "")
                r = c.execute("SELECT added FROM members WHERE collection_id=? AND project=?"
                              " AND key=? AND page=?", (src, *k)).fetchone()
                if not r:
                    continue
                moved += 1
                c.execute("INSERT OR IGNORE INTO members(collection_id,project,key,page,added)"
                          " VALUES(?,?,?,?,?)", (dst, *k, r["added"] or now))
                if not d.get("copy"):
                    c.execute("DELETE FROM members WHERE collection_id=? AND project=? AND key=?"
                              " AND page=?", (src, *k))
            c.execute("UPDATE collections SET used=? WHERE id=?", (now, dst))
            name = c.execute("SELECT name FROM collections WHERE id=?", (dst,)).fetchone()["name"]
        return {"ok": True, "collection_id": dst, "name": name, "moved": moved}

    def members(self, cid, project=None):
        with self._c() as c:
            col = c.execute("SELECT id, project, name FROM collections WHERE id=?", (cid,)).fetchone()
            if not col or (project and col["project"] not in (project, None)):
                return {"error": "not found"}
            rows = c.execute(
                "SELECT m.project, m.key, m.page, m.added, i.title, i.sub, i.page_label,"
                " i.thumb, (SELECT COUNT(*) FROM notes n WHERE n.project=m.project AND"
                " n.key=m.key) notes FROM members m LEFT JOIN items i ON i.project=m.project"
                " AND i.key=m.key AND i.page=m.page WHERE m.collection_id=?"
                " ORDER BY m.added DESC", (cid,)).fetchall()
        return {"id": col["id"], "project": col["project"], "name": col["name"],
                "items": [dict(r) for r in rows]}

    # ---- per-record state, marks, search --------------------------------
    def state(self, project, key):
        """Everything the record pane shows about one record."""
        with self._c() as c:
            notes = [dict(r) for r in c.execute(
                "SELECT n.id, n.page, n.text, n.created, n.updated, i.page_label"
                " FROM notes n LEFT JOIN items i ON i.project=n.project AND i.key=n.key"
                " AND i.page=n.page WHERE n.project=? AND n.key=? ORDER BY n.page<>'', n.created",
                (project, key))]
            cols = [dict(r) for r in c.execute(
                "SELECT m.collection_id, c.name, m.page, i.page_label FROM members m"
                " JOIN collections c ON c.id=m.collection_id LEFT JOIN items i ON"
                " i.project=m.project AND i.key=m.key AND i.page=m.page"
                " WHERE m.project=? AND m.key=? ORDER BY m.page<>'', c.name", (project, key))]
        return {"notes": notes, "collections": cols}

    def marks(self, project):
        """key -> {notes: n, collections: [names]}, for tagging the list."""
        out = {}
        with self._c() as c:
            for r in c.execute("SELECT key, COUNT(*) n FROM notes WHERE project=? GROUP BY key",
                               (project,)):
                out.setdefault(r["key"], {"notes": 0, "collections": []})["notes"] = r["n"]
            for r in c.execute("SELECT DISTINCT m.key, c.name FROM members m JOIN collections c"
                               " ON c.id=m.collection_id WHERE m.project=?", (project,)):
                out.setdefault(r["key"], {"notes": 0, "collections": []})["collections"].append(r["name"])
        return out

    def search(self, project, q, limit=200):
        """Records whose notes (or collection names) match every word of q —
        the part of a search the project's own index cannot see."""
        words = (q or "").split()
        if not words:
            return []
        where, args = [], [project]
        for w in words:
            where.append("(EXISTS(SELECT 1 FROM notes n WHERE n.project=i.project AND"
                         " n.key=i.key AND n.text LIKE ?) OR EXISTS(SELECT 1 FROM members m"
                         " JOIN collections c ON c.id=m.collection_id WHERE m.project=i.project"
                         " AND m.key=i.key AND c.name LIKE ?))")
            args += [f"%{w}%", f"%{w}%"]
        sql = ("SELECT i.key, max(i.row_json) row_json, max(i.updated) u FROM items i"
               " WHERE i.project=? AND i.row_json IS NOT NULL AND " + " AND ".join(where) +
               " GROUP BY i.key ORDER BY u DESC LIMIT ?")
        args.append(limit)
        with self._c() as c:
            return [json.loads(r["row_json"]) for r in c.execute(sql, args)]

    def summary(self, project=None):
        w, a = (" WHERE project=?", [project]) if project else ("", [])
        with self._c() as c:
            return {"notes": c.execute("SELECT COUNT(*) FROM notes" + w, a).fetchone()[0],
                    "collections": c.execute("SELECT COUNT(*) FROM collections" + w, a).fetchone()[0],
                    "items": c.execute("SELECT COUNT(DISTINCT project||key) FROM items" + w, a).fetchone()[0]}


# ---- two copies: on the drive and on this computer ----------------------
LABELS = {"drive": "בכונן", "computer": "במחשב הזה"}
BACKUPS = "גיבויים"
KEEP_BACKUPS = 10


def _fingerprint(path):
    """What a copy holds, in a few numbers: equal fingerprints mean equal
    notes and collections (deletions change the counts, edits the times).
    None when the file is missing or unreadable."""
    path = pathlib.Path(path)
    if not path.is_file():
        return None
    try:
        c = sqlite3.connect(str(path), timeout=30)
        try:
            return tuple(c.execute(q).fetchone()[0] for q in (
                "SELECT COUNT(*) FROM notes", "SELECT COUNT(*) FROM collections",
                "SELECT COUNT(*) FROM members", "SELECT COUNT(*) FROM items",
                "SELECT max(updated) FROM notes", "SELECT max(coalesce(used, created)) FROM collections",
                "SELECT group_concat(name, '|') FROM collections",
                "SELECT max(added) FROM members", "SELECT max(updated) FROM items"))
        finally:
            c.close()
    except sqlite3.Error:
        return None


def _has_data(fp):
    return bool(fp and (fp[0] or fp[1]))


class UserStore:
    """Notes and collections kept in two places at once — on the drive and
    on this computer — so either survives the other being lost.

    The portal works from one copy, `source` (the drive unless the settings
    say otherwise; the choice is per computer, in settings.json), and after
    every change copies it whole over the other. Choosing the other copy in
    the settings ("import from here") makes it the source and copies it over
    the first. A copy about to be overwritten while it holds something the
    source does not is saved first in its own גיבויים folder, so a wrong
    choice never loses anything.

    A place can also be cleared ("clear the notes from the drive"): its copy
    is deleted, after being backed up beside the copy that stays, and this
    computer stops keeping a copy there (settings "user_off") until it is
    turned back on — otherwise the next change would write it all back."""

    def __init__(self, places, settings_path, default="drive"):
        self.places = {k: pathlib.Path(v) for k, v in places.items()}
        self.settings_path = pathlib.Path(settings_path)
        self.lock = threading.Lock()
        self.errors = {}
        # place -> fingerprint of what this portal last wrote there: a copy
        # still holding exactly that has nothing worth a backup.
        self.written = {}
        # Places this computer no longer keeps a copy in (cleared).
        self.off = {k for k in (self._setting("user_off") or []) if k in self.places}
        if len(self.off) >= len(self.places):
            self.off = set()
        src = self._setting("user_source")
        if src not in self.places or src in self.off:
            src = default if default in self.places and default not in self.off \
                else self._active()[0]
        # A missing copy is filled from the other one: the first run after an
        # update (notes only on this computer, or only on the drive), or a new
        # computer meeting a drive that already has notes.
        fps = {k: _fingerprint(p) for k, p in self.places.items()}
        if not _has_data(fps[src]):
            other = next((k for k in self._active() if k != src and _has_data(fps[k])), None)
            if other and fps[src] is None:
                try:
                    self._copy(other, src)
                except (OSError, sqlite3.Error) as e:
                    self.errors[src] = str(e)
        try:
            self.data = UserData(self.places[src])
        except (OSError, sqlite3.Error) as e:
            # The drive is read-only or gone: work from the other copy for
            # now, without changing the saved choice.
            other = next((k for k in self._active() if k != src), None)
            if not other:
                raise
            self.errors[src] = str(e)
            src = other
            self.data = UserData(self.places[src])
        self.source = src
        now = _fingerprint(self.places[src])
        for k in self._active():
            p = self.places[k]
            if k == src:
                continue
            if not p.exists():
                self._mirror(k)
            elif fps.get(k) == now:
                self.written[k] = now      # already equal: no backup needed

    def _active(self):
        return [k for k in self.places if k not in self.off]

    # ---- settings ---------------------------------------------------------
    def _setting(self, key):
        try:
            return json.loads(self.settings_path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError, AttributeError):
            return None

    def _save_setting(self, key, value):
        try:
            d = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                d = {}
        except (OSError, ValueError):
            d = {}
        d[key] = value
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps(d, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
        except OSError as e:
            print(f"  settings not saved: {e}")

    # ---- copying ----------------------------------------------------------
    def _copy(self, src, dst):
        """Copy place `src` over place `dst`: into a temporary file beside it,
        then renamed into place, so a drive pulled out half way leaves the old
        copy whole."""
        s, d = self.places[src], self.places[dst]
        d.parent.mkdir(parents=True, exist_ok=True)
        tmp = d.with_name(d.name + ".tmp")
        if tmp.exists():
            tmp.unlink()
        a = sqlite3.connect(str(s), timeout=30)
        try:
            b = sqlite3.connect(str(tmp))
            try:
                a.backup(b)
                b.execute("PRAGMA journal_mode = DELETE")
            finally:
                b.close()
        finally:
            a.close()
        try:
            for suffix in ("-wal", "-shm", "-journal"):
                f = d.with_name(d.name + suffix)
                if f.exists():
                    f.unlink()
            os.replace(tmp, d)
        except PermissionError:
            # Still open somewhere (Windows will not replace an open file):
            # copy into it in place instead; SQLite does that safely.
            tmp.unlink()
            a = sqlite3.connect(str(s), timeout=30)
            try:
                b = sqlite3.connect(str(d), timeout=30)
                try:
                    a.backup(b)
                finally:
                    b.close()
            finally:
                a.close()

    def _backup(self, k):
        """Keep the copy at place k before it is overwritten, if it holds
        something other than what this portal last wrote there and other
        than the source: notes made elsewhere (another computer, the copy
        not chosen) are never lost."""
        p = self.places[k]
        fp = _fingerprint(p)
        if (not _has_data(fp) or fp == self.written.get(k)
                or fp == _fingerprint(self.places[self.source])):
            return
        folder = p.parent / BACKUPS
        folder.mkdir(parents=True, exist_ok=True)
        name = time.strftime("user-%Y%m%d-%H%M%S.sqlite")
        a = sqlite3.connect(str(p), timeout=30)
        try:
            b = sqlite3.connect(str(folder / name))
            try:
                a.backup(b)
            finally:
                b.close()
        finally:
            a.close()
        old = sorted(folder.glob("user-*.sqlite"))[:-KEEP_BACKUPS]
        for f in old:
            try:
                f.unlink()
            except OSError:
                pass

    def _mirror(self, k):
        try:
            self._backup(k)
            self._copy(self.source, k)
            self.written[k] = _fingerprint(self.places[k])
            self.errors.pop(k, None)
        except (OSError, sqlite3.Error) as e:
            self.errors[k] = str(e)
            print(f"  notes not copied to {self.places[k]}: {e}")

    def changed(self):
        """After every change: the source copied over the other place(s)."""
        with self.lock:
            for k in self._active():
                if k != self.source:
                    self._mirror(k)

    # ---- the settings screen ----------------------------------------------
    def use(self, source):
        """Work from `source` from now on, and copy it over the other place
        (which is backed up first if it differs)."""
        if source not in self.places:
            return {"error": "אין מקום כזה"}
        if source in self.off:
            return {"error": f"לא נשמר עותק {LABELS.get(source, source)}"}
        if not self.places[source].is_file():
            return {"error": f"אין עותק {LABELS.get(source, source)}"}
        with self.lock:
            try:
                data = UserData(self.places[source])
            except (OSError, sqlite3.Error) as e:
                return {"error": f"לא ניתן לפתוח את העותק {LABELS.get(source, source)}: {e}"}
            self.data, self.source = data, source
            self.written.pop(source, None)
            self.errors.pop(source, None)
            self._save_setting("user_source", source)
            for k in self._active():
                if k != source:
                    self._mirror(k)
        return {"ok": True, **self.status()}

    def clear(self, k):
        """Delete the copy at place k (the drive back as it was delivered),
        keeping the notes in the other place. The copy and its backups are
        first saved in the other place's גיבויים folder; only the files this
        portal made are removed, and the folder only if nothing else is in it."""
        keep = next((x for x in self._active() if x != k), None)
        if k not in self.places or k in self.off or not keep:
            return {"error": "אין עותק אחר שבו ההערות יישארו"}
        with self.lock:
            if self.source == k:
                # The other place gets the latest first, and becomes the source.
                self._mirror(keep)
                if keep in self.errors:
                    return {"error": f"לא ניתן לשמור את ההערות {LABELS.get(keep, keep)}, "
                                     f"ולכן לא נמחק דבר: {self.errors[keep]}"}
                self.data, self.source = UserData(self.places[keep]), keep
                self._save_setting("user_source", keep)
            p = self.places[k]
            folder, safe = p.parent, self.places[keep].parent / BACKUPS
            try:
                safe.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                if _has_data(_fingerprint(p)):
                    a = sqlite3.connect(str(p), timeout=30)
                    try:
                        b = sqlite3.connect(str(safe / f"user-{stamp}-{k}.sqlite"))
                        try:
                            a.backup(b)
                        finally:
                            b.close()
                    finally:
                        a.close()
                for f in sorted((folder / BACKUPS).glob("user-*.sqlite")):
                    target = safe / f"{f.stem}-{k}.sqlite"
                    if not target.exists():
                        target.write_bytes(f.read_bytes())
            except (OSError, sqlite3.Error) as e:
                return {"error": f"לא ניתן לשמור גיבוי, ולכן לא נמחק דבר: {e}"}
            try:
                for f in [p.with_name(p.name + s) for s in ("", "-journal", "-wal", "-shm", ".tmp")]:
                    if f.exists():
                        f.unlink()
                for f in (folder / BACKUPS).glob("user-*.sqlite"):
                    f.unlink()
                for d in (folder / BACKUPS, folder):
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
            except OSError as e:
                return {"error": f"הניקוי לא הושלם: {e}"}
            self.off.add(k)
            self._save_setting("user_off", sorted(self.off))
            self.errors.pop(k, None)
            self.written.pop(k, None)
        return {"ok": True, **self.status()}

    def enable(self, k):
        """Keep a copy at place k again: written now from the source."""
        if k not in self.off:
            return {"error": "העותק הזה כבר נשמר"}
        with self.lock:
            self.off.discard(k)
            self._save_setting("user_off", sorted(self.off))
            self._mirror(k)
        if k in self.errors:
            return {"error": f"לא ניתן לכתוב {LABELS.get(k, k)}: {self.errors[k]}"}
        return {"ok": True, **self.status()}

    def status(self):
        out = []
        src_fp = _fingerprint(self.places[self.source])
        for k, p in self.places.items():
            fp = _fingerprint(p)
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = None
            out.append({"id": k, "label": LABELS.get(k, k), "path": str(p),
                        "exists": fp is not None,
                        "notes": fp[0] if fp else 0, "collections": fp[1] if fp else 0,
                        "modified": mtime, "same": fp == src_fp,
                        "backups": str(p.parent / BACKUPS),
                        "off": k in self.off,
                        "error": self.errors.get(k)})
        return {"source": self.source, "places": out}
