"""Server-side catalogue of confirmed uploads, never part of the backup index."""
import json
import time


def state_path(ident, sha):
    # Colon cannot occur in a valid Windows gallery path.
    return 'upload:' + ident + ':' + sha


def _clear_state(con, path):
    for table in ('starred', 'user_hidden', 'user_groups'):
        con.execute(f'DELETE FROM {table} WHERE path=?', (path,))


class PendingCatalogue:
    def __init__(self, db):
        self.db = db

    def remember(self, items, complete=False):
        items = [i for i in items if i["state"] == "ready"]
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                for i in items:
                    ident, sha = i["id"], i["sha"]
                    if con.execute("SELECT 1 FROM upload_receipts WHERE id=?", (ident,)).fetchone():
                        continue
                    previous = con.execute("SELECT sha FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
                    if previous and previous[0] != sha:
                        _clear_state(con, state_path(ident, previous[0]))
                    if previous and previous[0] != sha:
                        con.execute("DELETE FROM thumbnail_failures WHERE scope='upload' AND key=?", (ident+":"+previous[0],))
                    con.execute("DELETE FROM upload_delete_marks WHERE id=? AND sha<>?", (ident, sha))
                    con.execute("DELETE FROM upload_previews WHERE id=? AND sha<>?", (ident, sha))
                    con.execute("""INSERT INTO upload_catalogue(id,sha,manifest) VALUES(?,?,?)
                        ON CONFLICT(id) DO UPDATE SET
                        info=CASE WHEN sha=excluded.sha THEN info ELSE NULL END,
                        taken=CASE WHEN sha=excluded.sha THEN taken ELSE NULL END,
                        sha=excluded.sha, manifest=excluded.manifest""",
                        (ident, sha, json.dumps(i, ensure_ascii=False)))
                if complete:
                    found = {i["id"] for i in items}
                    for (ident,) in con.execute("SELECT id FROM upload_catalogue").fetchall():
                        if ident not in found:
                            self._drop(con, ident)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    @staticmethod
    def _drop(con, ident):
        row = con.execute("SELECT sha FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
        con.execute("DELETE FROM upload_delete_marks WHERE id=?", (ident,))
        con.execute("DELETE FROM upload_catalogue WHERE id=?", (ident,))
        if row:
            con.execute("DELETE FROM thumbnail_failures WHERE scope='upload' AND key=?", (ident+":"+row[0],))
        if not con.execute("SELECT 1 FROM upload_imports WHERE id=?", (ident,)).fetchone():
            if row:
                _clear_state(con, state_path(ident, row[0]))
            con.execute("DELETE FROM upload_previews WHERE id=?", (ident,))

    def drop(self, ident):
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                row = con.execute("SELECT sha FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
                if row:
                    con.execute("INSERT OR IGNORE INTO sync_deleted VALUES(?)", row)
                    con.execute("""INSERT INTO sync_deleted_versions VALUES(?,1)
                        ON CONFLICT(sha) DO UPDATE SET version=version+1""", row)
                self._drop(con, ident)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    def get(self, ident):
        rows = self.db.run("SELECT manifest,taken,info FROM upload_catalogue WHERE id=?", (ident,))
        return self._item(rows[0]) if rows else None

    @staticmethod
    def _item(row):
        item = json.loads(row[0])
        item["taken"] = row[1]
        item["info_ready"] = row[2] is not None
        return item

    def items(self):
        return sorted((self._item(row) for row in self.db.run(
            "SELECT manifest,taken,info FROM upload_catalogue")), key=lambda i: i["created"], reverse=True)

    def details(self, ident, sha):
        rows = self.db.run("SELECT taken,info FROM upload_catalogue WHERE id=? AND sha=?", (ident,sha))
        return rows[0] if rows else (None,None)

    def save_details(self, ident, sha, taken, info):
        self.db.run("""UPDATE upload_catalogue SET taken=?,info=?
            WHERE id=? AND sha=?""", (taken,json.dumps(info,ensure_ascii=False),ident,sha))

    def reservation(self, ident):
        rows = self.db.run("SELECT sha,destination,exclude FROM upload_reservations WHERE id=?", (ident,))
        return rows[0] if rows else None

    def reserved_paths(self):
        return {key: bool(confirmed) for key, confirmed in self.db.run("""
            SELECT q.path_key, r.id IS NOT NULL FROM upload_reservations q
            LEFT JOIN upload_receipts r ON r.id=q.id AND r.sha=q.sha AND r.destination=q.destination
            WHERE q.exclude=1""")}

    def reserve(self, ident, sha, destination, exclude=True):
        """Durable exclusion is committed before the client creates a gallery filename."""
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                receipt = con.execute("SELECT sha,destination FROM upload_receipts WHERE id=?", (ident,)).fetchone()
                if receipt:
                    if receipt != (sha,destination):
                        raise ValueError("загрузка уже перенесена")
                else:
                    current = con.execute("SELECT sha FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
                    if current != (sha,):
                        raise ValueError("загрузка отсутствует или изменилась")
                    if con.execute("SELECT 1 FROM upload_delete_marks WHERE id=? AND sha=?", (ident,sha)).fetchone():
                        raise ValueError("снимите пометку на удаление перед переносом")
                    previous = con.execute("SELECT sha,destination FROM upload_reservations WHERE id=?", (ident,)).fetchone()
                    if previous and previous != (sha,destination):
                        raise ValueError("для загрузки уже зарегистрирован другой путь")
                    key = destination.casefold()
                    conflict = con.execute("SELECT id FROM upload_reservations WHERE path_key=?", (key,)).fetchone()
                    if conflict and conflict[0] != ident:
                        raise ValueError("путь занят другой загрузкой")
                    if not previous:
                        con.execute("INSERT INTO upload_reservations VALUES(?,?,?,?,?)",
                                    (ident,sha,destination,key,int(exclude)))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    def receipt(self, ident):
        rows = self.db.run("SELECT destination FROM upload_receipts WHERE id=?", (ident,))
        return rows[0][0] if rows else None

    def confirm(self, ident, sha, destination, size, mtime):
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute("INSERT OR REPLACE INTO upload_receipts VALUES(?,?,?,?)",
                            (ident,sha,destination,mtime))
                self._drop(con, ident)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    def commit_verified(self, ident, sha, destination, size, mtime):
        """One durable transaction BEFORE changing anything on the PC."""
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                receipt = con.execute("SELECT sha,destination FROM upload_receipts WHERE id=?", (ident,)).fetchone()
                if receipt:
                    if receipt != (sha,destination):
                        raise ValueError("загрузка уже перенесена в другое место")
                    con.execute("COMMIT")
                    return
                current = con.execute("SELECT sha,taken,info FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
                older = con.execute("SELECT sha,destination,size FROM upload_imports WHERE id=?", (ident,)).fetchone()
                if current and current[0] != sha:
                    raise ValueError("загрузка изменилась")
                if con.execute("SELECT 1 FROM upload_delete_marks WHERE id=? AND sha=?", (ident,sha)).fetchone():
                    raise ValueError("снимите пометку на удаление перед переносом")
                if not current and older != (sha,destination,size):
                    raise ValueError("загрузка отсутствует")
                if current:
                    con.execute("""INSERT INTO upload_import_details VALUES(?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET sha=excluded.sha,taken=excluded.taken,info=excluded.info""",
                        (ident,sha,current[1],current[2]))
                now = time.time()
                con.execute("INSERT OR REPLACE INTO upload_imports VALUES(?,?,?,?,?,?)",
                            (ident,sha,destination,size,mtime,now))
                con.execute("INSERT INTO upload_receipts VALUES(?,?,?,?)",(ident,sha,destination,mtime))
                self._drop(con,ident)
                con.execute("INSERT OR IGNORE INTO archive_events VALUES(?,?,?,?,?,?)",
                            (ident,now,"created","",destination,now))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    def finish_import(self, ident, sha, destination, valid):
        """Move user metadata only after the destination has been verified."""
        source = state_path(ident, sha)
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                if valid:
                    for table in ("starred", "user_hidden"):
                        con.execute(f"""INSERT OR IGNORE INTO {table}(user,path,at)
                            SELECT user,?,at FROM {table} WHERE path=?""", (destination,source))
                    con.execute("""INSERT OR IGNORE INTO user_groups(user,path,gid,cover,at)
                        SELECT user,?,gid,cover,at FROM user_groups WHERE path=?""", (destination,source))
                _clear_state(con, source)
                con.execute("DELETE FROM upload_previews WHERE id=? AND sha=?", (ident,sha))
                con.execute("DELETE FROM upload_import_details WHERE id=? AND sha=?", (ident,sha))
                con.execute("DELETE FROM upload_imports WHERE id=? AND sha=?", (ident,sha))
                con.execute("DELETE FROM upload_reservations WHERE id=? AND sha=? AND destination=?", (ident,sha,destination))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise


    def marks(self):
        return {ident: {"delete_by": by, "delete_at": at}
                for ident, by, at in self.db.run(
                    "SELECT m.id,m.by,m.at FROM upload_delete_marks m "
                    "JOIN upload_catalogue c ON c.id=m.id AND c.sha=m.sha")}

    def mark(self, ids, user, on):
        """Only queue deletion of the current upload version, never touch a file."""
        with self.db.mu:
            con = self.db.con
            con.execute("BEGIN IMMEDIATE")
            try:
                for ident in ids:
                    row = con.execute("SELECT sha FROM upload_catalogue WHERE id=?", (ident,)).fetchone()
                    if not row:
                        raise ValueError("загрузка отсутствует")
                    if on:
                        con.execute("INSERT OR REPLACE INTO upload_delete_marks VALUES(?,?,?,?)",
                                    (ident,row[0],user,time.time()))
                    else:
                        con.execute("DELETE FROM upload_delete_marks WHERE id=?", (ident,))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
