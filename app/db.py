"""SQLite-хранилище в DATA_DIR/photocloud.db: сессии и кэш дат съёмки.
(Позже сюда же лягут хэши файлов для резервного копирования.)

Один файл, без сервера; WAL — чтение не блокирует запись. Все обращения через
один connection под замком: нагрузка маленькая, а так нет гонок между потоками."""
from __future__ import annotations

import logging
import hashlib
import os
import sqlite3
import threading
import time
from pathlib import Path

from .storage import VIDEO_EXT

log = logging.getLogger("photocloud.db")

INFO_VERSION = 1  # increase when the details extractor changes
INFO_EVERY = 90 * 86400

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS sessions (
         key TEXT PRIMARY KEY,          -- SHA-256 токена (сам токен не хранится)
         user TEXT NOT NULL, ip TEXT NOT NULL,
         created REAL NOT NULL, last_seen REAL NOT NULL,
         remember INTEGER NOT NULL DEFAULT 1)  -- 0: без «Запомнить вход» — короткий срок бездействия""",
    "CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user)",
    """CREATE TABLE IF NOT EXISTS dates (
         key TEXT PRIMARY KEY,          -- путь \\0 размер \\0 mtime
         ts REAL NOT NULL)              -- дата съёмки, 0 = в файле её нет
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS info (
         key TEXT PRIMARY KEY,          -- путь \\0 размер \\0 mtime (как у дат)
         data TEXT NOT NULL)            -- JSON: размеры, камера, координаты
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS hashes (
         key TEXT PRIMARY KEY,          -- путь \\0 размер \\0 mtime (как у дат)
         sha TEXT NOT NULL,             -- SHA-256 содержимого, hex
         checked REAL NOT NULL DEFAULT 0)   -- когда хеш последний раз сверяли с файлом
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS damaged (
         path TEXT PRIMARY KEY,         -- файл на ПК, испорченный без смены размера и даты (или не читается)
         key TEXT NOT NULL,             -- путь \\0 размер \\0 mtime на момент обнаружения
         size INTEGER NOT NULL, mtime INTEGER NOT NULL,
         sha_good TEXT NOT NULL,        -- правильный хеш (каким файл был)
         sha_bad TEXT NOT NULL,         -- каким стал ('' — не читается)
         found REAL NOT NULL, updated REAL NOT NULL,
         state TEXT NOT NULL,           -- found | nosource | restored | lost | fixed | accepted | changed | gone
         restored TEXT NOT NULL DEFAULT '',   -- путь копии внутри Restored
         note TEXT NOT NULL DEFAULT '')
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS kv (
         key TEXT PRIMARY KEY, value TEXT NOT NULL)   -- служебные отметки (даты проверок и т.п.)
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS backup_tokens (
         key TEXT PRIMARY KEY,          -- SHA-256 токена (сам токен не хранится)
         id TEXT NOT NULL UNIQUE,       -- короткий id для админки
         name TEXT NOT NULL, user TEXT NOT NULL,
         created REAL NOT NULL, last_seen REAL NOT NULL DEFAULT 0, last_ip TEXT NOT NULL DEFAULT '',
         report TEXT NOT NULL DEFAULT '{}', stale_sent INTEGER NOT NULL DEFAULT 0)""",
    # скрытые из галереи: у каждого пользователя свои (файлы на ПК остаются)
    """CREATE TABLE IF NOT EXISTS user_hidden (
        user TEXT NOT NULL, path TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (user, path))
       WITHOUT ROWID""",
    # помеченные «удалить окончательно» (со страницы скрытых). Сами файлы пока не трогаются:
    # удалять с ПК будет отдельный клиент, он же решает. key (путь+размер+mtime) и sha —
    # каким файл был при пометке: изменившийся после пометки файл удалять нельзя
    "CREATE TABLE IF NOT EXISTS sync_deleted (sha TEXT PRIMARY KEY) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS sync_deleted_versions (sha TEXT PRIMARY KEY, version INTEGER NOT NULL) WITHOUT ROWID",
    """CREATE TABLE IF NOT EXISTS delete_marks (
        path TEXT PRIMARY KEY, key TEXT NOT NULL, sha TEXT, by TEXT NOT NULL, at REAL NOT NULL)""",
    # группы (стопки): в ленте — одна обложка, по нажатию раскрывается. У каждого свои.
    """CREATE TABLE IF NOT EXISTS user_groups (
        user TEXT NOT NULL, path TEXT NOT NULL, gid TEXT NOT NULL, cover INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL,
        PRIMARY KEY (user, path)) WITHOUT ROWID""",
    # самые маленькие эскизы видео (ffmpeg долгий): ключ файла (путь+размер+mtime), формат, байты
    """CREATE TABLE IF NOT EXISTS passkeys (
         id TEXT PRIMARY KEY,           -- id ключа (base64url), его выдаёт устройство
         user TEXT NOT NULL, pubkey BLOB NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0,
         name TEXT NOT NULL DEFAULT '', created REAL NOT NULL, last_used REAL NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS passkeys_user ON passkeys(user)",
    # клиент на ПК с архивом: открытый ключ из TPM (один действующий; отвязанные — revoked=1)
    """CREATE TABLE IF NOT EXISTS pc_client (
         id TEXT PRIMARY KEY, pub TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', key_type TEXT NOT NULL DEFAULT '',
         created REAL NOT NULL, last_seen REAL NOT NULL DEFAULT 0, last_ip TEXT NOT NULL DEFAULT '',
         guid TEXT NOT NULL DEFAULT '', revoked INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS vthumbs (
        key TEXT PRIMARY KEY, fmt TEXT NOT NULL, data BLOB NOT NULL) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS thumbnail_failures (
        scope TEXT NOT NULL, key TEXT NOT NULL, kind TEXT NOT NULL,
        attempts INTEGER NOT NULL, last_at REAL NOT NULL, scan REAL NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY(scope,key,kind)) WITHOUT ROWID""",
    # Эскизы принятого файла живут отдельно от индекса до подтверждённого переноса.
    """CREATE TABLE IF NOT EXISTS upload_previews (
        id TEXT NOT NULL, sha TEXT NOT NULL, kind TEXT NOT NULL, data BLOB NOT NULL,
        PRIMARY KEY (id, sha, kind)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS upload_imports (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, destination TEXT NOT NULL,
        size INTEGER NOT NULL, mtime INTEGER NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS upload_catalogue (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, manifest TEXT NOT NULL,
        taken REAL, info TEXT)""",
    """CREATE TABLE IF NOT EXISTS upload_delete_marks (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, by TEXT NOT NULL, at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS upload_reservations (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, destination TEXT NOT NULL,
        path_key TEXT NOT NULL UNIQUE, exclude INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS upload_receipts (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, destination TEXT NOT NULL, mtime INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS upload_import_details (
        id TEXT PRIMARY KEY, sha TEXT NOT NULL, taken REAL, info TEXT)""",
    # избранное: у каждого пользователя своё
    """CREATE TABLE IF NOT EXISTS starred (
        user TEXT NOT NULL, path TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (user, path))
       WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS geo (
         key TEXT PRIMARY KEY,          -- «широта,долгота» с точностью ~10 м
         addr TEXT NOT NULL,            -- адрес по-русски; '' — не нашёлся
         ts REAL NOT NULL)
       WITHOUT ROWID""",
]


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.mu = threading.Lock()
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        for q in SCHEMA:
            self.con.execute(q)
        self._migrate()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _migrate(self) -> None:
        for table in ("vthumbs", "upload_previews"):
            if "digest" not in {r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}:
                self.con.execute(f"ALTER TABLE {table} ADD COLUMN digest TEXT NOT NULL DEFAULT ''")
        ver = self.con.execute("PRAGMA user_version").fetchone()[0]
        if ver < 1:
            # до 1.5.5 у JPEG с большими служебными блоками в начале (HONOR/Huawei)
            # подробности не читались — забываем пустые записи, их соберут заново
            n = self.con.execute("DELETE FROM info WHERE data NOT LIKE '%\"width\"%'").rowcount
            if n:
                log.info("подробности: %d пустых записей будут собраны заново", n)
            self.con.execute("PRAGMA user_version = 1")
        if ver < 2:
            cols = {r[1] for r in self.con.execute("PRAGMA table_info(hashes)")}
            if "checked" not in cols:               # таблица из 1.6.0-beta: дата проверки хеша
                self.con.execute("ALTER TABLE hashes ADD COLUMN checked REAL NOT NULL DEFAULT 0")
                self.con.execute("UPDATE hashes SET checked = ?", (__import__("time").time(),))
            self.con.execute("PRAGMA user_version = 2")
        if ver < 3:
            # 1.8.0-beta.1…6: скрытые были общими (таблица hidden) — теперь у каждого свои:
            # скрытое переходит к тому, кто скрыл
            if self.con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hidden'").fetchone():
                self.con.execute("INSERT OR IGNORE INTO user_hidden (user, path, at) SELECT by, path, at FROM hidden")
                self.con.execute("DROP TABLE hidden")
            self.con.execute("PRAGMA user_version = 3")
        if ver < 4:
            # 1.8.1: галочка «Запомнить вход»; прежние сессии считаем запомненными
            cols = {r[1] for r in self.con.execute("PRAGMA table_info(sessions)")}
            if "remember" not in cols:
                self.con.execute("ALTER TABLE sessions ADD COLUMN remember INTEGER NOT NULL DEFAULT 1")
            self.con.execute("PRAGMA user_version = 4")

        if ver < 5:
            # A partial HEIF read could cache camera data without valid GPS.
            self.con.execute("""DELETE FROM info
                WHERE lower(substr(key, 1, instr(key, char(0)) - 1)) GLOB '*.hei[cf]'
                  AND data NOT LIKE '%"lat"%'""")
            self.con.execute("""UPDATE upload_catalogue SET info=NULL
                WHERE lower(json_extract(manifest, '$.name')) GLOB '*.hei[cf]'
                  AND info NOT LIKE '%"lat"%'""")
            self.con.execute("PRAGMA user_version = 5")
        if ver < 6:
            # Old pending video details were deliberately empty. Preserve capture dates
            # and cached photo details, which may be the only copy accessible offline.
            patterns = tuple("*" + ext for ext in sorted(VIDEO_EXT))
            names = ("lower(json_extract(manifest, '$.name'))", "lower(upload_imports.destination)")
            catalogue_match, import_match = (
                " OR ".join(f"{name} GLOB ?" for _ in patterns) for name in names
            )
            self.con.execute("BEGIN")
            try:
                cols = {r[1] for r in self.con.execute("PRAGMA table_info(info)")}
                if "version" not in cols:
                    self.con.execute("ALTER TABLE info ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
                if "checked" not in cols:
                    self.con.execute("ALTER TABLE info ADD COLUMN checked REAL NOT NULL DEFAULT 0")
                self.con.execute(f"UPDATE upload_catalogue SET info=NULL WHERE {catalogue_match}", patterns)
                self.con.execute(f"""UPDATE upload_import_details SET info=NULL WHERE EXISTS (
                    SELECT 1 FROM upload_imports
                    WHERE upload_imports.id = upload_import_details.id
                      AND upload_imports.sha = upload_import_details.sha
                      AND ({import_match}))""", patterns)
                self.con.execute("PRAGMA user_version = 6")
                self.con.execute("COMMIT")
            except BaseException:
                self.con.execute("ROLLBACK")
                raise

    def run(self, sql: str, args=()):
        with self.mu:
            return self.con.execute(sql, args).fetchall()

    def many(self, sql: str, rows) -> None:
        with self.mu:
            self.con.execute("BEGIN")
            try:
                self.con.executemany(sql, rows)
                self.con.execute("COMMIT")
            except BaseException:
                self.con.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------ кэш дат

    def dates_load(self) -> dict[str, float]:
        return dict(self.run("SELECT key, ts FROM dates"))

    def dates_put(self, items: list[tuple[str, float]]) -> None:
        if items:
            self.many("INSERT OR REPLACE INTO dates(key, ts) VALUES(?, ?)", items)

    def dates_prune(self, keep: set[str]) -> int:
        """Удалить записи о файлах, которых больше нет (переименованы, удалены, изменены)."""
        have = [k for (k,) in self.run("SELECT key FROM dates")]
        gone = [(k,) for k in have if k not in keep]
        if gone:
            self.many("DELETE FROM dates WHERE key = ?", gone)
        return len(gone)

    # ------------------------------------------------------------ кэш адресов (обратное геокодирование)

    def geo_get(self, key: str) -> str | None:
        r = self.run("SELECT addr FROM geo WHERE key = ?", (key,))
        return r[0][0] if r else None

    def geo_put(self, key: str, addr: str) -> None:
        import time
        self.run("INSERT OR REPLACE INTO geo(key, addr, ts) VALUES(?, ?, ?)", (key, addr, time.time()))

    # ------------------------------------------------------------ подробности снимка (EXIF)

    def info_get(self, key: str) -> str | None:
        r = self.run("SELECT data FROM info WHERE key = ?", (key,))
        return r[0][0] if r else None

    def info_put(self, key: str, data: str) -> None:
        self.info_put_many([(key, data)])

    def info_keys(self) -> set[str]:
        return {k for (k,) in self.run("SELECT key FROM info")}

    def info_current_keys(self) -> set[str]:
        return {k for (k,) in self.run("SELECT key FROM info WHERE version=? AND checked>?",
                                       (INFO_VERSION, time.time() - INFO_EVERY))}

    def info_put_many(self, items: list[tuple[str, str]]) -> None:
        if items:
            now = time.time()
            self.many("INSERT OR REPLACE INTO info(key, data, version, checked) VALUES(?, ?, ?, ?)",
                      [(key, data, INFO_VERSION, now) for key, data in items])

    def info_prune(self, keep: set[str]) -> int:
        gone = [(k,) for k in self.info_keys() if k not in keep]
        if gone:
            self.many("DELETE FROM info WHERE key = ?", gone)
        return len(gone)

    # ------------------------------------------------------------ хеши файлов (для бэкапа)

    def hashes_load(self) -> dict[str, str]:
        return dict(self.run("SELECT key, sha FROM hashes"))

    def hash_get(self, key: str) -> str | None:
        r = self.run("SELECT sha FROM hashes WHERE key = ?", (key,))
        return r[0][0] if r else None

    def hashes_count(self) -> int:
        return self.run("SELECT count(*) FROM hashes")[0][0]

    def hashes_put_many(self, items: list[tuple[str, str]]) -> None:
        """Только что посчитанные хеши — они же и проверенные."""
        if items:
            import time
            now = time.time()
            self.many("INSERT OR REPLACE INTO hashes(key, sha, checked) VALUES(?, ?, ?)",
                      [(k, h, now) for k, h in items])

    def hashes_checked_count(self, since: float) -> tuple[int, int]:
        """(сверено с момента since, всего хешей) — ход прерванной проверки."""
        n, total = self.run("SELECT coalesce(sum(checked >= ?), 0), count(*) FROM hashes", (since,))[0]
        return int(n), int(total)

    def hashes_unchecked(self, since: float) -> dict[str, str]:
        """Хеши, которые не сверяли с файлом с момента since (начало текущей проверки)."""
        return dict(self.run("SELECT key, sha FROM hashes WHERE checked < ?", (since,)))

    def hashes_checked_many(self, rows: list[tuple[str, float, str]]) -> None:
        """rows: (sha, checked, key) — после сверки (sha мог поменяться)."""
        if rows:
            self.many("UPDATE hashes SET sha = ?, checked = ? WHERE key = ?", rows)

    # ------------------------------------------------------------ повреждённые файлы на ПК

    _DMG = "path, key, size, mtime, sha_good, sha_bad, found, updated, state, restored, note"
    ACTIVE = ("found", "nosource", "restored", "lost")

    def damaged_list(self, active_only: bool = False) -> list[dict]:
        cols = [c.strip() for c in self._DMG.split(",")]
        q = f"SELECT {self._DMG} FROM damaged"
        if active_only:
            q += " WHERE state IN ('found', 'nosource', 'restored', 'lost')"
        return [dict(zip(cols, r)) for r in self.run(q + " ORDER BY found DESC")]

    def damaged_get(self, path: str) -> dict | None:
        cols = [c.strip() for c in self._DMG.split(",")]
        r = self.run(f"SELECT {self._DMG} FROM damaged WHERE path = ?", (path,))
        return dict(zip(cols, r[0])) if r else None

    def damaged_put(self, d: dict) -> None:
        cols = [c.strip() for c in self._DMG.split(",")]
        self.run(f"INSERT OR REPLACE INTO damaged({self._DMG}) VALUES({', '.join('?' * len(cols))})",
                 tuple(d[c] for c in cols))

    def damaged_delete(self, path: str) -> None:
        self.run("DELETE FROM damaged WHERE path = ?", (path,))

    def damaged_prune(self, before: float) -> int:
        """Закрытые записи (исправлен, принят, удалён, изменён), закрытые раньше before."""
        q = ("FROM damaged WHERE state NOT IN ('found', 'nosource', 'restored', 'lost') AND updated < ?")
        n = self.run("SELECT count(*) " + q, (before,))[0][0]
        if n:
            self.run("DELETE " + q, (before,))
        return n

    # ------------------------------------------------------------ скрытые файлы

    def hidden_load(self) -> dict[str, dict[str, float]]:
        """пользователь -> {путь: когда скрыл}"""
        out: dict[str, dict[str, float]] = {}
        for u, p, at in self.run("SELECT user, path, at FROM user_hidden"):
            out.setdefault(u, {})[p] = at
        return out

    def hidden_put(self, user: str, paths: list[str]) -> None:
        now = __import__("time").time()
        self.many("INSERT OR IGNORE INTO user_hidden (user, path, at) VALUES (?, ?, ?)", [(user, p, now) for p in paths])

    def hidden_delete(self, user: str, paths: list[str]) -> None:
        self.many("DELETE FROM user_hidden WHERE user = ? AND path = ?", [(user, p) for p in paths])

    def hidden_count(self) -> int:
        return self.run("SELECT count(*) FROM user_hidden")[0][0]

    # ------------------------------------------------------------ пометки на удаление

    def marks_load(self) -> dict[str, tuple[str, float]]:
        return {p: (by, at) for p, by, at in self.run("SELECT path, by, at FROM delete_marks")}

    def marks_put(self, rows: list[tuple[str, str, str | None]], by: str) -> None:
        """rows: (путь, ключ, sha). Повторная пометка обновляет ключ, sha, кто и когда."""
        now = __import__("time").time()
        self.many("INSERT OR REPLACE INTO delete_marks (path, key, sha, by, at) VALUES (?, ?, ?, ?, ?)",
                  [(p, k, h, by, now) for p, k, h in rows])

    def clear_marks(self, paths, unhide):
        rows = [(p,) for p in paths]
        with self.mu:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                self.con.executemany("DELETE FROM delete_marks WHERE path=?", rows)
                if unhide:
                    self.con.executemany("DELETE FROM user_hidden WHERE path=?", rows)
                self.con.execute("COMMIT")
            except BaseException:
                self.con.execute("ROLLBACK")
                raise

    def marks_delete(self, paths: list[str]) -> None:
        self.many("DELETE FROM delete_marks WHERE path = ?", [(p,) for p in paths])

    # ------------------------------------------------------------ группы

    def groups_load(self) -> dict[str, dict[str, tuple[str, bool]]]:
        """пользователь -> {путь: (группа, обложка?)}"""
        out: dict[str, dict[str, tuple[str, bool]]] = {}
        for u, p, g, c in self.run("SELECT user, path, gid, cover FROM user_groups"):
            out.setdefault(u, {})[p] = (g, bool(c))
        return out

    def groups_set(self, user: str, gid: str, paths: list[str], cover: str) -> None:
        """Новая группа: файлы уходят из прежних групп; группы, где остался один файл, — распускаем."""
        now = __import__("time").time()
        with self.mu:
            self.con.execute("BEGIN")
            try:
                self.con.executemany("DELETE FROM user_groups WHERE user = ? AND path = ?", [(user, p) for p in paths])
                self.con.executemany("INSERT INTO user_groups (user, path, gid, cover, at) VALUES (?, ?, ?, ?, ?)",
                                     [(user, p, gid, int(p == cover), now) for p in paths])
                self.con.execute("DELETE FROM user_groups WHERE user = ? AND gid IN (SELECT gid FROM user_groups "
                                 "WHERE user = ? GROUP BY gid HAVING count(*) < 2)", (user, user))
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def groups_drop(self, user: str, gids: list[str]) -> None:
        self.many("DELETE FROM user_groups WHERE user = ? AND gid = ?", [(user, g) for g in gids])

    def user_forget(self, user: str) -> None:
        """Пользователя удалили: его скрытые, группы и избранное больше не нужны."""
        for t in ("user_hidden", "user_groups", "starred", "passkeys"):
            self.run(f"DELETE FROM {t} WHERE user = ?", (user,))

    # ------------------------------------------------------------ ключи входа (passkey)

    def passkey_add(self, cid: str, user: str, pubkey: bytes, sign_count: int, name: str) -> None:
        self.run("INSERT OR REPLACE INTO passkeys (id, user, pubkey, sign_count, name, created) VALUES (?,?,?,?,?,?)",
                 (cid, user, pubkey, sign_count, name, time.time()))

    def passkey_get(self, cid: str):
        r = self.run("SELECT user, pubkey, sign_count FROM passkeys WHERE id = ?", (cid,))
        return r[0] if r else None

    def passkey_used(self, cid: str, sign_count: int) -> None:
        self.run("UPDATE passkeys SET sign_count = ?, last_used = ? WHERE id = ?", (sign_count, time.time(), cid))

    def passkeys_of(self, user: str) -> list[tuple]:
        return self.run("SELECT id, name, created, last_used FROM passkeys WHERE user = ? ORDER BY created", (user,))

    def passkey_counts(self) -> dict[str, int]:
        return dict(self.run("SELECT user, count(*) FROM passkeys GROUP BY user"))

    def passkeys_delete_user(self, user: str) -> int:
        n = self.run("SELECT count(*) FROM passkeys WHERE user = ?", (user,))[0][0]
        self.run("DELETE FROM passkeys WHERE user = ?", (user,))
        return n

    # ------------------------------------------------------------ клиент на ПК

    def pc_pair(self, cid: str, pub: str, name: str, key_type: str, ip: str) -> None:
        """Новая привязка: прежний ключ отзывается."""
        self.run("UPDATE pc_client SET revoked = 1 WHERE revoked = 0")
        self.run("INSERT INTO pc_client (id, pub, name, key_type, created, last_ip) VALUES (?,?,?,?,?,?)",
                 (cid, pub, name, key_type, time.time(), ip))

    def pc_get(self) -> dict | None:
        r = self.run("SELECT id, pub, name, key_type, created, last_seen, last_ip, guid FROM pc_client "
                     "WHERE revoked = 0 ORDER BY created DESC LIMIT 1")
        if not r:
            return None
        k = ("id", "pub", "name", "key_type", "created", "last_seen", "last_ip", "guid")
        return dict(zip(k, r[0]))

    def pc_seen(self, cid: str, ip: str, guid: str) -> None:
        self.run("UPDATE pc_client SET last_seen = ?, last_ip = ?, guid = ? WHERE id = ?", (time.time(), ip, guid, cid))

    def pc_unpair(self) -> bool:
        had = bool(self.run("SELECT 1 FROM pc_client WHERE revoked = 0"))
        self.run("UPDATE pc_client SET revoked = 1 WHERE revoked = 0")
        return had

    def finish_deletions(self, items):
        """Record confirmed deletions and clear their marks atomically.

        Do not delete user_hidden: a photo recovered from the recycle bin
        must remain hidden for the users who originally hid it.
        """
        paths = []
        with self.mu:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                for it in items:
                    path = it["path"]
                    mark = self.con.execute("SELECT key, sha, at FROM delete_marks WHERE path=?", (path,)).fetchone()
                    if not mark:
                        continue
                    _, size, mtime = mark[0].split(chr(0))
                    if (it.get("size") != int(size) or it.get("sha") != mark[1]
                            or it.get("at", mark[2]) != mark[2] or it.get("mtime", int(mtime)) != int(mtime)):
                        continue
                    if mark[1]:
                        self.con.execute("INSERT OR IGNORE INTO sync_deleted VALUES(?)", (mark[1],))
                        self.con.execute("""INSERT INTO sync_deleted_versions VALUES(?,1)
                            ON CONFLICT(sha) DO UPDATE SET version=version+1""", (mark[1],))
                    self.con.execute("INSERT OR REPLACE INTO backup_deleted VALUES(?,?)", (path, time.time()))
                    self.con.execute("DELETE FROM delete_marks WHERE path=?", (path,))
                    paths.append(path)
                self.con.execute("COMMIT")
            except BaseException:
                self.con.execute("ROLLBACK")
                raise
        return paths

    def marks_rows(self) -> list[tuple]:
        """Пометки целиком: (путь, ключ файла, sha, кто, когда)."""
        return self.run("SELECT path, key, sha, by, at FROM delete_marks ORDER BY at")

    # ------------------------------------------------------------ эскизы видео

    def thumbnail_failures(self, scope: str, kind: str) -> dict:
        return {key: (last_at, scan) for key,last_at,scan in self.run(
            "SELECT key,last_at,scan FROM thumbnail_failures WHERE scope=? AND kind=?", (scope,kind))}

    def thumbnail_failed(self, scope, key, kind, scan, reason):
        self.run("""INSERT INTO thumbnail_failures VALUES(?,?,?,1,?,?,?)
            ON CONFLICT(scope,key,kind) DO UPDATE SET attempts=attempts+1,
            last_at=excluded.last_at, scan=excluded.scan, reason=excluded.reason""",
            (scope,key,kind,time.time(),scan,reason[:600]))

    def thumbnail_diagnostics(self, scope):
        """Archive paths are the first field in the NUL-separated cache key."""
        if scope == "audio":
            rows = self.run("""SELECT key, 'Нет видеодорожки', 0, NULL FROM vthumbs
                               WHERE fmt='audio' ORDER BY key""")
        elif scope in ("photo", "video"):
            rows = self.run("""SELECT key, reason, attempts, last_at FROM thumbnail_failures
                               WHERE scope=? ORDER BY last_at DESC, key""", (scope,))
        else:
            raise ValueError("unknown thumbnail scope")
        items = []
        for key, reason, attempts, last_at in rows:
            path, _, rest = key.partition("\0")
            size = rest.partition("\0")[0]
            items.append({"path": path, "size": int(size) if size.isdecimal() else None,
                          "reason": reason, "attempts": attempts, "t": last_at})
        return items

    def thumbnail_recovered(self, scope, key, kind):
        self.run("DELETE FROM thumbnail_failures WHERE scope=? AND key=? AND kind=?", (scope,key,kind))

    def thumbnail_failures_prune(self, scope, keep, kind):
        gone = [(scope,key,old) for key,old in self.run(
            "SELECT key,kind FROM thumbnail_failures WHERE scope=?", (scope,))
            if key not in keep or old != kind]
        if gone:
            self.many("DELETE FROM thumbnail_failures WHERE scope=? AND key=? AND kind=?",gone)

    def vthumb_get(self, key: str, fmt: str) -> bytes | None:
        r = self.run("SELECT data FROM vthumbs WHERE key = ? AND fmt = ?", (key, fmt))
        return r[0][0] if r else None

    def vthumb_put(self, key: str, fmt: str, data: bytes) -> None:
        self.run("INSERT OR REPLACE INTO vthumbs (key, fmt, data, digest) VALUES (?, ?, ?, ?)",
                 (key, fmt, data, hashlib.sha256(data).hexdigest()))

    def upload_preview_put(self, ident, sha, kind, data):
        self.run("INSERT OR REPLACE INTO upload_previews(id,sha,kind,data,digest) VALUES(?,?,?,?,?)",
                 (ident,sha,kind,data,hashlib.sha256(data).hexdigest()))

    def audit_thumbnails(self, validate, checkpoint=None):
        return (_audit_thumbnails(self.run, "vthumbs", ("key","fmt"), validate, skip_audio=True, checkpoint=checkpoint)
                + _audit_thumbnails(self.run, "upload_previews", ("id","sha","kind"), validate, checkpoint=checkpoint))

    def vthumb_keys(self, fmt: str) -> set[str]:
        return {k for (k,) in self.run("SELECT key FROM vthumbs WHERE fmt = ?", (fmt,))}

    def vthumb_stats(self) -> tuple[int, int]:
        n, b = self.run("SELECT count(*), coalesce(sum(length(data)), 0) FROM vthumbs WHERE fmt != 'audio'")[0]
        return int(n), int(b)

    def vthumbs_prune(self, keep: set[str]) -> int:
        """Эскизы файлов, которых больше нет (переименованы, удалены, изменены)."""
        gone = [(k,) for (k,) in self.run("SELECT key FROM vthumbs") if k not in keep]
        if gone:
            self.many("DELETE FROM vthumbs WHERE key = ?", gone)
        return len(gone)

    # ------------------------------------------------------------ избранное

    def starred_load(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for u, p in self.run("SELECT user, path FROM starred"):
            out.setdefault(u, set()).add(p)
        return out

    def starred_put(self, user: str, paths: list[str]) -> None:
        now = __import__("time").time()
        self.many("INSERT OR IGNORE INTO starred (user, path, at) VALUES (?, ?, ?)", [(user, p, now) for p in paths])

    def starred_delete(self, user: str, paths: list[str]) -> None:
        self.many("DELETE FROM starred WHERE user = ? AND path = ?", [(user, p) for p in paths])

    # ------------------------------------------------------------ служебные отметки

    def kv_get(self, key: str) -> str | None:
        r = self.run("SELECT value FROM kv WHERE key = ?", (key,))
        return r[0][0] if r else None

    def kv_set(self, key: str, value) -> None:
        if value is None:
            self.run("DELETE FROM kv WHERE key = ?", (key,))
        else:
            self.run("INSERT OR REPLACE INTO kv(key, value) VALUES(?, ?)", (key, str(value)))

    def hashes_prune(self, keep: set[str]) -> int:
        gone = [(k,) for (k,) in self.run("SELECT key FROM hashes") if k not in keep]
        if gone:
            self.many("DELETE FROM hashes WHERE key = ?", gone)
        return len(gone)

    # ------------------------------------------------------------ токены клиентов бэкапа

    _TOKEN_COLS = "key, id, name, user, created, last_seen, last_ip, report, stale_sent"

    def tokens_load(self) -> list[tuple]:
        return self.run(f"SELECT {self._TOKEN_COLS} FROM backup_tokens ORDER BY created")

    def token_add(self, key: str, tid: str, name: str, user: str, created: float) -> None:
        self.run("INSERT INTO backup_tokens(key, id, name, user, created) VALUES(?, ?, ?, ?, ?)",
                 (key, tid, name, user, created))

    def token_delete(self, tid: str) -> None:
        self.run("DELETE FROM backup_tokens WHERE id = ?", (tid,))

    def token_delete_user(self, user: str) -> None:
        self.run("DELETE FROM backup_tokens WHERE user = ?", (user,))

    def token_save(self, rows: list[tuple]) -> None:
        """rows: (last_seen, last_ip, report, stale_sent, id)"""
        if rows:
            self.many("UPDATE backup_tokens SET last_seen = ?, last_ip = ?, report = ?, stale_sent = ? WHERE id = ?",
                      rows)


class ThumbStore:
    """Эскизы фото (240 и 400 px) — отдельный файл thumbs.db рядом с основной базой: он большой
    (объём зависит от архива), запись эскизов не держит замок основной базы, а «Очистить эскизы фото»
    просто удаляет файл — место освобождается сразу. Ключ — путь+размер+mtime файла (файл
    изменился — эскиз считается заново), вид — формат:размер:качество (сменили настройки —
    старые не подходят). Неудачные эскизы сюда не попадают."""

    def __init__(self, path: Path):
        self.path = path
        self.mu = threading.Lock()
        self.con: sqlite3.Connection | None = None
        self._stats: tuple[float, tuple] = (0.0, ())
        self._open()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("""CREATE TABLE IF NOT EXISTS thumbs (
            key TEXT NOT NULL, kind TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY (key, kind))""")
        if "digest" not in {r[1] for r in con.execute("PRAGMA table_info(thumbs)")}:
            con.execute("ALTER TABLE thumbs ADD COLUMN digest TEXT NOT NULL DEFAULT ''")
        self.con = con
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _q(self, sql: str, args=()):
        with self.mu:
            return self.con.execute(sql, args).fetchall()

    def get(self, key: str, kind: str) -> bytes | None:
        r = self._q("SELECT data FROM thumbs WHERE key = ? AND kind = ?", (key, kind))
        return r[0][0] if r else None

    def put(self, key: str, kind: str, data: bytes) -> None:
        self._q("INSERT OR REPLACE INTO thumbs (key, kind, data, digest) VALUES (?, ?, ?, ?)",
                (key, kind, data, hashlib.sha256(data).hexdigest()))

    def audit_thumbnails(self, validate, checkpoint=None):
        removed = _audit_thumbnails(self._q, "thumbs", ("key","kind"), validate, checkpoint=checkpoint)
        if removed:
            self.fresh()
        return removed

    def keys(self, kind: str) -> set[str]:
        return {k for (k,) in self._q("SELECT key FROM thumbs WHERE kind = ?", (kind,))}

    def stats(self, kinds: tuple[str, ...]) -> tuple[int, int]:
        """-> (фото, у которых есть все эскизы kinds; байт на диске). Считается не чаще раза в 15 с."""
        t, v = self._stats
        if v and v[0] == kinds and time.time() - t < 15:
            return v[1], v[2]
        marks = ",".join("?" * len(kinds))
        n = self._q(f"SELECT count(*) FROM (SELECT key FROM thumbs WHERE kind IN ({marks}) GROUP BY key "
                    f"HAVING count(*) = ?)", (*kinds, len(kinds)))[0][0]
        size = 0
        for suffix in ("", "-wal"):
            try:
                size += os.path.getsize(str(self.path) + suffix)
            except OSError:
                pass
        self._stats = (time.time(), (kinds, int(n), size))
        return int(n), size

    def fresh(self) -> None:
        """Следующий stats() — посчитать заново."""
        self._stats = (0.0, ())

    def prune(self, keep: set[str]) -> int:
        """Эскизы файлов, которых больше нет (переименованы, удалены, изменены)."""
        gone = [(k,) for (k,) in self._q("SELECT DISTINCT key FROM thumbs") if k not in keep]
        if gone:
            with self.mu:
                self.con.execute("BEGIN")
                try:
                    self.con.executemany("DELETE FROM thumbs WHERE key = ?", gone)
                    self.con.execute("COMMIT")
                except BaseException:
                    self.con.execute("ROLLBACK")
                    raise
            self._stats = (0.0, ())
        return len(gone)

    def clear(self) -> None:
        """Удалить все эскизы фото вместе с файлом базы."""
        with self.mu:
            self.con.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(str(self.path) + suffix)
                except FileNotFoundError:
                    pass
            self._open()
            self._stats = (0.0, ())


def _audit_thumbnails(query, table, columns, validate, skip_audio=False, checkpoint=None):
    """Check bounded batches and never overwrite a concurrent new entry."""
    names = ",".join(columns)
    marks = ",".join("?" for _ in columns)
    match = " AND ".join(c+"=?" for c in columns)
    cursor = tuple("" for _ in columns)
    removed = 0
    while True:
        if checkpoint is not None:
            checkpoint()
        rows = query(f"SELECT {names},data,digest FROM {table} "
                     f"WHERE ({names})>({marks}) ORDER BY {names} LIMIT 64", cursor)
        if not rows:
            return removed
        for row in rows:
            pk, data, previous = tuple(row[:-2]), row[-2], row[-1]
            cursor = pk
            kind = pk[-1]
            if skip_audio and kind == "audio":
                continue
            actual = hashlib.sha256(data).hexdigest()
            good = previous == actual if previous else validate(data, kind.split(":")[0])
            if not good:
                query(f"DELETE FROM {table} WHERE {match} AND data=? AND digest=?",
                      (*pk,data,previous))
                removed += 1
            elif not previous:
                query(f"UPDATE {table} SET digest=? WHERE {match} AND data=? AND digest=''",
                      (actual,*pk,data))
