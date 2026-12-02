"""The reader's own additions: notes and collections ("מאגרים").

Kept in the portal's own database, never in a project's: the Genizah archive
is served read-only, Ktiv's database belongs to the harvest, and a note has
to survive either being rebuilt. That database sits on the drive, beside the
collection folders (hub.user_db), since the drive is the project's source.

Everything is addressed by (project, key, page): `key` is the record key the
adapter gives a row, `page` is a page id inside it, '' for the whole record.
Each item keeps a snapshot of the row (and of the page) taken when it was
first annotated, so the "my additions" screen and the search can show and
open an item without asking its backend.
"""
import json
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

    def _c(self):
        c = sqlite3.connect(str(self.path), timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        return c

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
