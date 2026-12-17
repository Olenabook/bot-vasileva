"""База бота (SQLite). Таблицы: users (люди), kv (флажки и настройки), events (что люди делали).
Дополнительные модули (например, launch.py) создают свои таблицы сами в своём setup()."""
import sqlite3
import time
from contextlib import contextmanager

import config


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, src TEXT,
            joined INTEGER, last_seen INTEGER, blocked INTEGER DEFAULT 0)""")
        c.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS events (user_id INTEGER, ev TEXT, extra TEXT, at INTEGER)")
        # Секретарь Елены (secretary.py): встречи (start = минуты от полуночи) и дела (start пустой)
        c.execute("""CREATE TABLE IF NOT EXISTS sec_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, day TEXT, start INTEGER, dur INTEGER,
            text TEXT, done INTEGER DEFAULT 0, reminded INTEGER DEFAULT 0, created INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS sec_items_day ON sec_items (owner, day)")
        # Окна для записи через календарь (booking.py): status free = свободно, booked = кто-то записался
        c.execute("""CREATE TABLE IF NOT EXISTS slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, start INTEGER, dur INTEGER, status TEXT,
            uid INTEGER, name TEXT, username TEXT, service TEXT, item_id INTEGER, zoom TEXT,
            r24 INTEGER DEFAULT 0, r30 INTEGER DEFAULT 0, booked_at INTEGER, created INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS slots_day ON slots (day, status)")


def touch_user(uid, name, username, src=""):
    """Записывает человека. Возвращает True, если он новый."""
    now = int(time.time())
    with conn() as c:
        row = c.execute("SELECT user_id FROM users WHERE user_id=?", (uid,)).fetchone()
        if row:
            c.execute("UPDATE users SET name=?, username=?, last_seen=?, blocked=0 WHERE user_id=?",
                      (name, username, now, uid))
            return False
        c.execute("INSERT INTO users (user_id, name, username, src, joined, last_seen) VALUES (?,?,?,?,?,?)",
                  (uid, name, username, src or "direct", now, now))
        return True


def user(uid):
    with conn() as c:
        r = c.execute("SELECT user_id, name, username, src, joined FROM users WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


def active_ids():
    with conn() as c:
        return [r[0] for r in c.execute("SELECT user_id FROM users WHERE COALESCE(blocked,0)=0").fetchall()]


def set_blocked(uid):
    with conn() as c:
        c.execute("UPDATE users SET blocked=1 WHERE user_id=?", (uid,))


def stats():
    week = int(time.time()) - 7 * 86400
    with conn() as c:
        total = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new = c.execute("SELECT COUNT(*) FROM users WHERE joined>=?", (week,)).fetchone()[0]
        src = [tuple(r) for r in c.execute("SELECT src, COUNT(*) FROM users GROUP BY src ORDER BY 2 DESC LIMIT 10").fetchall()]
    return total, new, src


def kv(key, value=None):
    """kv("ключ") читает, kv("ключ", "значение") записывает."""
    with conn() as c:
        if value is None:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return r[0] if r else None
        c.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, str(value)))
        return value


def log_ev(uid, ev, extra=""):
    with conn() as c:
        c.execute("INSERT INTO events (user_id, ev, extra, at) VALUES (?,?,?,?)", (uid, ev, extra, int(time.time())))


def kv_keys(prefix):
    """Все ключи kv, которые начинаются с prefix (например, «pere_mail:»)."""
    with conn() as c:
        return [r[0] for r in c.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()]


def backup_to(path):
    """Копия всей базы в файл path (безопасно, даже пока бот работает). Возвращает, сколько в ней людей."""
    src = sqlite3.connect(config.DB_PATH)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
        return dst.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        dst.close()
        src.close()


def count_users_in(path):
    """Сколько людей в файле копии. None, если это не база бота."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return None
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"users", "kv", "events"} <= names:
                return None
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return None


def restore_from(path):
    """Заменить текущую базу содержимым файла копии."""
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    dst = sqlite3.connect(config.DB_PATH)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    init()  # таблицы, которых не было в старой копии


def full_stats():
    now = int(time.time())
    with conn() as c:
        q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
        res = {"total": q("SELECT COUNT(*) FROM users"),
               "day": q("SELECT COUNT(*) FROM users WHERE joined>=?", now - 86400),
               "week": q("SELECT COUNT(*) FROM users WHERE joined>=?", now - 7 * 86400),
               "blocked": q("SELECT COUNT(*) FROM users WHERE COALESCE(blocked,0)=1")}
        res["src"] = [tuple(r) for r in c.execute(
            "SELECT COALESCE(NULLIF(src,''),'direct'), COUNT(*) FROM users GROUP BY 1 ORDER BY 2 DESC").fetchall()]
        res["last"] = [dict(r) for r in c.execute(
            "SELECT name, username, src, joined FROM users ORDER BY joined DESC LIMIT 10").fetchall()]
    return res


def set_unblocked(uid):
    with conn() as c:
        c.execute("UPDATE users SET blocked=0 WHERE user_id=?", (uid,))
