import sqlite3
import uuid
from contextlib import contextmanager
from datetime import timedelta

from .dates import local_str, parse_iso, utc_iso


# ============================================================================
# SQLite
# ============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS bosses (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    aliases TEXT,
    respawn_min_hours REAL,
    respawn_max_hours REAL,
    is_active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS kills (
    id INTEGER PRIMARY KEY,
    boss_id INTEGER NOT NULL REFERENCES bosses(id),
    killed_at TEXT NOT NULL,
    window_label TEXT,
    last_hp_pct REAL,
    source TEXT,
    respawn_from TEXT,
    respawn_to TEXT,
    note TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_kills_boss_time ON kills(boss_id, killed_at);
-- удалённые смерти, о которых ещё не сообщили серверу
CREATE TABLE IF NOT EXISTS kill_tombstones (uid TEXT PRIMARY KEY);
"""

# uid записи; у старых (до появления kills.uid) это «босс|время»
UID_SQL = "COALESCE(k.uid, b.name || '|' || k.killed_at)"


def respawn_window(boss, when):
    """Окно респауна босса после смерти в момент when -> (с, по) в ISO или (None, None)."""
    rmin, rmax = boss["respawn_min_hours"], boss["respawn_max_hours"]
    if rmin is None and rmax is None:
        return None, None
    rmin = rmin if rmin is not None else rmax
    rmax = rmax if rmax is not None else rmin
    return utc_iso(when + timedelta(hours=rmin)), utc_iso(when + timedelta(hours=rmax))


class Db:
    def __init__(self, path):
        self.path = path
        c = self._connect()
        try:
            c.executescript(SCHEMA)
            self._migrate(c)
        finally:
            c.close()

    @staticmethod
    def _migrate(c):
        # kills.synced: 0 — ещё не отправлено на сервер (старые записи уйдут при первой синхронизации)
        cols = {r[1] for r in c.execute("PRAGMA table_info(kills)")}
        if "synced" not in cols:
            try:
                c.execute("ALTER TABLE kills ADD COLUMN synced INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:   # другой экземпляр успел раньше
                pass
        # kills.uid: стабильный идентификатор записи для сервера (переживает правку времени).
        # Старым записям ставим прежний ключ «босс|время», чтобы уже отправленные не задвоились.
        if "uid" not in cols:
            try:
                c.execute("ALTER TABLE kills ADD COLUMN uid TEXT")
            except sqlite3.OperationalError:
                pass
        c.execute("UPDATE kills SET uid = (SELECT name FROM bosses WHERE id = kills.boss_id) || '|' || killed_at "
                  "WHERE uid IS NULL")
        # bosses.l2c_id: id NPC на l2central.info (имя и картинка подтягиваются оттуда)
        if "l2c_id" not in {r[1] for r in c.execute("PRAGMA table_info(bosses)")}:
            try:
                c.execute("ALTER TABLE bosses ADD COLUMN l2c_id INTEGER")
            except sqlite3.OperationalError:
                pass

    def _connect(self):
        c = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout = 5000")
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("PRAGMA foreign_keys = ON")
        return c

    @contextmanager
    def conn(self):
        c = self._connect()
        try:
            yield c
        finally:
            c.close()

    # --- bosses ---
    def bosses(self, active_only=False):
        with self.conn() as c:
            q = "SELECT * FROM bosses" + (" WHERE is_active=1" if active_only else "") + " ORDER BY name COLLATE NOCASE"
            return c.execute(q).fetchall()

    def boss(self, boss_id):
        with self.conn() as c:
            return c.execute("SELECT * FROM bosses WHERE id=?", (boss_id,)).fetchone()

    def save_boss(self, boss_id, name, aliases, rmin, rmax, active, l2c_id=None):
        with self.conn() as c:
            if boss_id is None:
                c.execute("INSERT INTO bosses(name,aliases,respawn_min_hours,respawn_max_hours,is_active,l2c_id) "
                          "VALUES(?,?,?,?,?,?)", (name, aliases, rmin, rmax, int(active), l2c_id))
            else:
                c.execute("UPDATE bosses SET name=?,aliases=?,respawn_min_hours=?,respawn_max_hours=?,is_active=?,l2c_id=? "
                          "WHERE id=?", (name, aliases, rmin, rmax, int(active), l2c_id, boss_id))

    def rename_boss(self, boss_id, name):
        """Имя из l2central; при конфликте с другим боссом оставляет прежнее."""
        try:
            with self.conn() as c:
                c.execute("UPDATE bosses SET name=? WHERE id=?", (name, boss_id))
            return True
        except sqlite3.IntegrityError:
            return False

    def kill_count(self, boss_id):
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM kills WHERE boss_id=?", (boss_id,)).fetchone()[0]

    def delete_boss(self, boss_id):
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(f"INSERT OR IGNORE INTO kill_tombstones(uid) SELECT {UID_SQL} FROM kills k "
                      "JOIN bosses b ON b.id = k.boss_id WHERE k.boss_id=?", (boss_id,))
            c.execute("DELETE FROM kills WHERE boss_id=?", (boss_id,))
            c.execute("DELETE FROM bosses WHERE id=?", (boss_id,))
            c.execute("COMMIT")

    # --- kills ---
    def last_kills(self):
        """boss_id -> строка последней смерти."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT k.* FROM kills k WHERE k.id = "
                "(SELECT id FROM kills WHERE boss_id=k.boss_id ORDER BY killed_at DESC, id DESC LIMIT 1)").fetchall()
        return {r["boss_id"]: r for r in rows}

    def kills_for_bosses(self, boss_ids):
        placeholders = ",".join("?" for _ in boss_ids)
        with self.conn() as c:
            return c.execute("SELECT k.*, b.name AS boss_name FROM kills k JOIN bosses b ON b.id=k.boss_id "
                             f"WHERE k.boss_id IN ({placeholders}) ORDER BY k.killed_at DESC, k.id DESC",
                             boss_ids).fetchall()

    def kill(self, kill_id):
        with self.conn() as c:
            return c.execute("SELECT * FROM kills WHERE id=?", (kill_id,)).fetchone()

    def update_kill(self, kill_id, boss_id, when, note):
        """Правка записи: босс, время, заметка. Окно респауна пересчитывается, запись уходит на сервер заново.
        -> (ok, текст)."""
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            k = c.execute("SELECT k.*, b.name AS boss_name FROM kills k JOIN bosses b ON b.id=k.boss_id "
                          "WHERE k.id=?", (kill_id,)).fetchone()
            boss = c.execute("SELECT * FROM bosses WHERE id=?", (boss_id,)).fetchone()
            if k is None or boss is None:
                c.execute("ROLLBACK")
                return False, "запись или босс не найдены (возможно, удалены в другом окне)"
            rf, rt = respawn_window(boss, when)
            uid = k["uid"] or f'{k["boss_name"]}|{k["killed_at"]}'
            c.execute("UPDATE kills SET boss_id=?, killed_at=?, note=?, respawn_from=?, respawn_to=?, "
                      "uid=?, synced=0 WHERE id=?",
                      (boss_id, utc_iso(when), note, rf, rt, uid, kill_id))
            c.execute("COMMIT")
            return True, ""
        except Exception:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            c.close()

    # --- синхронизация с сервером ---
    def sync_pending(self, limit=500):
        with self.conn() as c:
            return c.execute(
                f"SELECT k.id, {UID_SQL} AS uid, "
                "k.killed_at, k.window_label, k.last_hp_pct, k.source, k.note, "
                "k.respawn_from, k.respawn_to, b.name AS boss_name "
                "FROM kills k JOIN bosses b ON b.id = k.boss_id WHERE k.synced = 0 "
                "ORDER BY k.killed_at LIMIT ?", (limit,)).fetchall()

    def mark_synced(self, ids):
        ids = list(ids)
        with self.conn() as c:
            for i in range(0, len(ids), 400):
                part = ids[i:i + 400]
                c.execute(f"UPDATE kills SET synced=1 WHERE id IN ({','.join('?' * len(part))})", part)

    def reset_sync(self):
        with self.conn() as c:
            c.execute("UPDATE kills SET synced=0")

    def clear_all_deletes(self):
        with self.conn() as c:
            c.execute("DELETE FROM kill_tombstones")

    def counts(self):
        """(боссов, смертей) в локальной базе."""
        with self.conn() as c:
            return (c.execute("SELECT COUNT(*) FROM bosses").fetchone()[0],
                    c.execute("SELECT COUNT(*) FROM kills").fetchone()[0])

    def all_uids(self):
        with self.conn() as c:
            return [r[0] for r in c.execute(
                f"SELECT {UID_SQL} FROM kills k JOIN bosses b ON b.id = k.boss_id")]

    def delete_kill(self, kill_id):
        """Удаляет запись и помнит её uid, чтобы сообщить серверу об удалении."""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(f"INSERT OR IGNORE INTO kill_tombstones(uid) SELECT {UID_SQL} FROM kills k "
                      "JOIN bosses b ON b.id = k.boss_id WHERE k.id=?", (kill_id,))
            c.execute("DELETE FROM kills WHERE id=?", (kill_id,))
            c.execute("COMMIT")

    def pending_deletes(self, limit=500):
        with self.conn() as c:
            return [r[0] for r in c.execute("SELECT uid FROM kill_tombstones LIMIT ?", (limit,))]

    def clear_deletes(self, uids):
        uids = list(uids)
        with self.conn() as c:
            for i in range(0, len(uids), 400):
                part = uids[i:i + 400]
                c.execute(f"DELETE FROM kill_tombstones WHERE uid IN ({','.join('?' * len(part))})", part)

    def near_kill(self, boss_id, when, minutes):
        """Есть ли у босса смерть ближе чем minutes минут к моменту when."""
        with self.conn() as c:
            rows = c.execute("SELECT killed_at FROM kills WHERE boss_id=? ORDER BY killed_at DESC LIMIT 20",
                             (boss_id,)).fetchall()
        for r in rows:
            if abs((parse_iso(r["killed_at"]) - when).total_seconds()) < minutes * 60:
                return parse_iso(r["killed_at"])
        return None

    def add_kill(self, boss_id, when, window_label, last_hp, source, note=None, cooldown_min=0.0):
        """Атомарно (между экземплярами программы): проверка кулдауна + вставка. -> (ok, текст/id)."""
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            boss = c.execute("SELECT * FROM bosses WHERE id=?", (boss_id,)).fetchone()
            if boss is None:
                c.execute("ROLLBACK")
                return False, "босс не найден в базе"
            if cooldown_min and cooldown_min > 0:
                rows = c.execute("SELECT killed_at FROM kills WHERE boss_id=? ORDER BY killed_at DESC LIMIT 20",
                                 (boss_id,)).fetchall()
                for r in rows:
                    prev = parse_iso(r["killed_at"])
                    if abs((prev - when).total_seconds()) < cooldown_min * 60:
                        c.execute("ROLLBACK")
                        return False, f"кулдаун: смерть уже записана в {local_str(prev)}"
            rf, rt = respawn_window(boss, when)
            cur = c.execute(
                "INSERT INTO kills(boss_id,killed_at,window_label,last_hp_pct,source,respawn_from,respawn_to,note,uid) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (boss_id, utc_iso(when), window_label, last_hp, source, rf, rt, note, uuid.uuid4().hex))
            kid = cur.lastrowid
            c.execute("COMMIT")
            return True, kid
        except Exception:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            c.close()
