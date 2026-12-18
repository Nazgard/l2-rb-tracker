# -*- coding: utf-8 -*-
"""
RB Tracker — фиксирует время смерти рейд-босса в Lineage 2 по полоске HP в окне цели.

Программа ТОЛЬКО смотрит на картинку окна (как скриншот). Память клиента не читает,
пакеты не шлёт, клавиши и мышь не нажимает.

Запуск:  python rb_tracker.py [путь_к_config.json]
"""
import sys
import os
import json
import time
import ctypes
import ctypes.wintypes
import threading
import queue
import sqlite3
import csv
import re
import difflib
import traceback
import io
import urllib.request
import urllib.parse
import urllib.error
import uuid
from collections import deque, Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


# --- DPI awareness: ДО создания любых окон, иначе при масштабе 125–150% координаты поплывут ---
def _enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

import numpy as np
from PIL import Image, ImageTk, ImageOps, ImageDraw
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import win32gui
import win32ui
import win32con
import mss
import winsound

try:
    from windows_capture import WindowsCapture   # Windows Graphics Capture: снимает окно даже под другими окнами
except Exception:
    WindowsCapture = None

try:
    import pytesseract
except Exception:  # pytesseract опционален
    pytesseract = None

if getattr(sys, "frozen", False):   # exe: данные пользователя (конфиг, база, образцы) — рядом с exe
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)   # ресурсы, вшитые в exe
else:
    APP_DIR = RES_DIR = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "RB Tracker"

# ============================================================================
# Конфиг
# ============================================================================
DEFAULTS = {
    "window_label": "",          # метка окна (пишется в kills.window_label)
    "hwnd": 0,                   # последний выбранный HWND (для авто-восстановления)
    "window_title": "",
    "capture_mode": "auto",      # auto | wgc | printwindow | mss
    "restore_minimized": True,   # свёрнутое окно разворачивать без активации и отправлять под остальные окна
    "poll_hz": 4.0,
    "hp_rect": None,             # [x0, y0, x1, y1] в долях клиентской области
    "rgb_tol": 35,               # допуск по цвету (на канал) при сравнении строк полоски
    "smooth_n": 5,
    "low_hp_pct": 3.0,
    "hold_sec": 2.0,
    "fast_kill_pct": 15.0,       # быстрое убийство: смерть засчитывается и при HP ниже этого, если он быстро падал
    "fast_drop_pct": 5.0,        # ...упав не меньше чем на столько п.п. за последние 4 с
    "cooldown_min": 10.0,
    "boss_id": None,
    "detect_name": False,
    "name_rect": None,
    "name_match_min": 0.75,
    "tesseract_cmd": "",
    "debug": False,
    "sound": True,
    "db_path": "rb_tracker.db",
    "sync_enabled": False,       # отправлять боссов и смерти на сервер (VDS)
    "sync_url": "",              # https://rb.example.com
    "sync_key": "",              # токен из RB_INGEST_KEYS на сервере
    "sync_interval": 60,         # сек между проверками (новая смерть уходит сразу)
    "l2c_game": "main",          # раздел l2central.info: main | essence | classic
}


class ConfigStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = dict(DEFAULTS)
        self.load_error = None
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.data.update(json.load(f))
            except Exception as e:
                self.load_error = str(e)
        if not self.data.get("window_label"):
            self.data["window_label"] = os.path.splitext(os.path.basename(path))[0]

    def get(self):
        with self.lock:
            return dict(self.data)

    def set(self, **kw):
        with self.lock:
            self.data.update(kw)
            self._save_locked()

    def _save_locked(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            traceback.print_exc()


# ============================================================================
# Время
# ============================================================================
def utc_iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    return datetime.fromisoformat(s)


def local_str(dt, fmt="%d.%m.%Y %H:%M:%S"):
    return dt.astimezone().strftime(fmt)


def fmt_td(seconds):
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}д " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


def parse_manual_time(text):
    """'' -> сейчас; 'ЧЧ:ММ'; 'ДД.ММ ЧЧ:ММ'; 'ДД.ММ.ГГГГ ЧЧ:ММ'. Возвращает aware-datetime (локальный)."""
    now = datetime.now().astimezone()
    text = text.strip()
    if not text:
        return now
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", text)
    if m:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if dt > now + timedelta(minutes=1):
            dt -= timedelta(days=1)
        return dt
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(\d{1,2}):(\d{2})", text)
    if m:
        day, mon, year, hh, mm = m.groups()
        y = int(year) if year else now.year
        dt = now.replace(year=y, month=int(mon), day=int(day), hour=int(hh), minute=int(mm),
                         second=0, microsecond=0)
        if not year and dt > now + timedelta(minutes=1):
            dt = dt.replace(year=y - 1)
        return dt
    raise ValueError("Формат: ЧЧ:ММ или ДД.ММ ЧЧ:ММ (пусто — сейчас)")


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

    def kills(self, boss_id):
        with self.conn() as c:
            return c.execute("SELECT * FROM kills WHERE boss_id=? ORDER BY killed_at DESC, id DESC", (boss_id,)).fetchall()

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


# ============================================================================
# Захват окна
# ============================================================================
def is_black(frame):
    s = frame[::8, ::8]
    return s.size == 0 or int(s.max()) <= 10


_borderless = {"done": False, "status": None}


def ensure_borderless():
    """Без этого запроса Windows рисует жёлтую рамку вокруг снимаемого окна и игнорирует draw_border=False.
    Для обычных (не UWP) программ доступ выдаётся без вопросов. Вызывать до создания сессии."""
    if _borderless["done"]:
        return _borderless["status"]
    _borderless["done"] = True
    try:
        import asyncio
        from winrt.windows.graphics.capture import GraphicsCaptureAccess, GraphicsCaptureAccessKind

        async def req():
            return await GraphicsCaptureAccess.request_access_async(GraphicsCaptureAccessKind.BORDERLESS)
        _borderless["status"] = int(asyncio.run(req()))   # 4 = Allowed
    except Exception:
        _borderless["status"] = None
    return _borderless["status"]


class WgcSession:
    created = 0   # сколько сессий создано за запуск (каждая на миг показывает рамку, если её не отключить)
    """Windows Graphics Capture одного окна: кадры приходят из системы, перекрытие другими окнами не мешает."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.lock = threading.Lock()
        self.frame = None
        self.closed = False
        self.started = time.monotonic()
        ensure_borderless()
        # draw_border=False убирает рамку Graphics Capture (Windows 11 / Win10 2004+ без запроса прав для desktop-приложений)
        cap = WindowsCapture(cursor_capture=False, draw_border=False, minimum_update_interval=100, window_hwnd=hwnd)
        WgcSession.created += 1

        @cap.event
        def on_frame_arrived(frame, control):
            buf = frame.frame_buffer.copy()
            with self.lock:
                self.frame = buf

        @cap.event
        def on_closed():
            self.closed = True

        self.control = cap.start_free_threaded()

    def get(self, wait=0.0):
        end = time.monotonic() + wait
        while True:
            with self.lock:
                f = self.frame
            if f is not None or time.monotonic() >= end or self.closed:
                return f
            time.sleep(0.02)

    def stop(self):
        try:
            self.control.stop()
        except Exception:
            pass


def frame_bounds(hwnd):
    """Видимая рамка окна (без невидимых теней) — как её снимает Graphics Capture."""
    r = ctypes.wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        return None
    return r.left, r.top, r.right, r.bottom


class Capturer:
    """Живёт в потоке захвата (mss привязан к потоку).
    Порядок в режиме auto: Graphics Capture (работает при перекрытом окне) -> PrintWindow -> экран (mss)."""

    def __init__(self):
        self.sct = None
        self.pw_ok = True
        self.counter = 0
        self.wgc = None

    def close(self):
        if self.wgc:
            self.wgc.stop()
            self.wgc = None

    @staticmethod
    def geometry(hwnd):
        wrect = win32gui.GetWindowRect(hwnd)
        _, _, cw, ch = win32gui.GetClientRect(hwnd)
        cx, cy = win32gui.ClientToScreen(hwnd, (0, 0))
        return wrect, (cx, cy, cw, ch)

    def _wgc(self, hwnd, wrect, client):
        if WindowsCapture is None:
            return None
        if self.wgc is None or self.wgc.hwnd != hwnd or self.wgc.closed:
            self.close()
            self.wgc = WgcSession(hwnd)
        f = self.wgc.get(wait=0.8 if time.monotonic() - self.wgc.started < 1.0 else 0.0)
        if f is None:
            return None
        fh, fw = f.shape[:2]
        cx, cy, cw, ch = client
        fb = frame_bounds(hwnd) or wrect
        if abs((fb[2] - fb[0]) - fw) <= 2 and abs((fb[3] - fb[1]) - fh) <= 2:
            ox, oy = cx - fb[0], cy - fb[1]
        else:  # размеры не сошлись — считаем рамку симметричной по бокам и снизу
            ox = (fw - cw) // 2
            oy = fh - ch - ox
        if ox < 0 or oy < 0 or oy + ch > fh or ox + cw > fw:
            return None
        return np.ascontiguousarray(f[oy:oy + ch, ox:ox + cw, 2::-1])

    @staticmethod
    def _printwindow(hwnd, wrect, client):
        l, t, r, b = wrect
        W, H = r - l, b - t
        cx, cy, cw, ch = client
        if W <= 0 or H <= 0 or cw <= 0 or ch <= 0:
            return None
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc = win32ui.CreateDCFromHandle(hwnd_dc)
        save = mfc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        try:
            bmp.CreateCompatibleBitmap(mfc, W, H)
            save.SelectObject(bmp)
            ok = ctypes.windll.user32.PrintWindow(hwnd, save.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
            if not ok:
                return None
            bits = bmp.GetBitmapBits(True)
            arr = np.frombuffer(bits, dtype=np.uint8).reshape(H, W, 4)
            ox, oy = cx - l, cy - t
            if ox < 0 or oy < 0 or oy + ch > H or ox + cw > W:
                return None
            return np.ascontiguousarray(arr[oy:oy + ch, ox:ox + cw, 2::-1])  # BGRA -> RGB
        finally:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            save.DeleteDC()
            mfc.DeleteDC()
            win32gui.ReleaseDC(hwnd, hwnd_dc)

    def _mss(self, client):
        if self.sct is None:
            self.sct = mss.mss()
        cx, cy, cw, ch = client
        shot = self.sct.grab({"left": cx, "top": cy, "width": cw, "height": ch})
        arr = np.array(shot)  # BGRA
        return np.ascontiguousarray(arr[:, :, 2::-1])

    def grab(self, hwnd, mode="auto"):
        """-> (frame RGB, method, wrect, client). Исключение — при ошибке."""
        self.counter += 1
        wrect, client = self.geometry(hwnd)
        if client[2] <= 0 or client[3] <= 0:
            raise RuntimeError("нулевой размер клиентской области")
        names = {"wgc": "Graphics Capture (работает при перекрытии)", "printwindow": "PrintWindow (работает при перекрытии)",
                 "mss": "mss (с экрана; окно не должно быть перекрыто)"}
        if mode in ("printwindow", "mss"):
            self.close()   # в режиме auto/wgc сессию держим открытой: каждый новый запуск рисует рамку
        if mode in names:
            fn = {"wgc": lambda: self._wgc(hwnd, wrect, client), "printwindow": lambda: self._printwindow(hwnd, wrect, client),
                  "mss": lambda: self._mss(client)}[mode]
            f = fn()
            if f is None:
                raise RuntimeError(f"{mode}: нет картинки")
            return f, names[mode] + (" — чёрная картинка!" if is_black(f) else ""), wrect, client
        # auto
        f = None
        try:
            f = self._wgc(hwnd, wrect, client)
        except Exception:
            f = None
        if f is not None and not is_black(f):
            return f, names["wgc"], wrect, client
        if self.pw_ok or self.counter % 100 == 0:
            try:
                f = self._printwindow(hwnd, wrect, client)
            except Exception:
                f = None
            self.pw_ok = f is not None and not is_black(f)
            if self.pw_ok:
                return f, names["printwindow"], wrect, client
        return self._mss(client), names["mss"], wrect, client


# ============================================================================
# Анализ полоски HP
# ============================================================================
MIN_BAR_W = 32


def load_profile():
    """Эталон полоски HP, выученный по скриншотам из dataset/ (tools/build_profile.py): цвета строк
    заливки и пустой части. Отдельная калибровка не нужна."""
    for d in (APP_DIR, RES_DIR):   # файл рядом с exe имеет приоритет над вшитым
        try:
            with open(os.path.join(d, "bar_profile.json"), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return None


PROFILE = load_profile()


def rect_to_px(rect, W, H):
    x0 = int(round(rect[0] * W)); y0 = int(round(rect[1] * H))
    x1 = int(round(rect[2] * W)); y1 = int(round(rect[3] * H))
    x0 = min(max(x0, 0), W - 1); y0 = min(max(y0, 0), H - 1)
    x1 = min(max(x1, x0 + 1), W); y1 = min(max(y1, y0 + 1), H)
    return x0, y0, x1, y1


def match_rows(rows, prof, tol):
    """rows: (K, w, 3) — K подряд идущих строк кадра; prof: (K, 3) — эталон. -> (w,) доля совпавших строк в столбце.
    Полоска в L2 — 5 строк разного цвета (градиент), пустая часть тоже красноватая и полупрозрачная,
    поэтому сравниваем построчно с эталоном, а не ищем «красный»."""
    return (np.abs(rows.astype(np.int16) - prof[:, None, :]).max(axis=2) <= tol).mean(axis=0)


def run_edge(col, gap=3):
    """Длина заливки: непрерывная от левого края (допуск на разрывы gap px). Самый правый пиксель этой заливки."""
    idx = np.flatnonzero(col)
    if idx.size == 0 or idx[0] > max(4, int(0.03 * len(col))):
        return 0
    edge = int(idx[0])
    for x in idx[1:]:
        if x - edge - 1 > gap:
            break
        edge = int(x)
    return edge + 1 if edge + 1 >= 2 else 0


def read_bar(frame, cfg, profile=None):
    """Читает полоску. Выбранная область может быть с запасом по высоте — строки полоски ищутся внутри неё.
    -> dict(state, pct, edge, w, crop, track_score, offset)."""
    out = dict(state=None, pct=None, edge=0, w=0, crop=None, track_score=None, offset=0)
    prof = profile or PROFILE
    rect = cfg.get("hp_rect")
    if not rect or not prof:
        return out
    fill = np.array(prof["fill"], dtype=np.int16)
    track = np.array(prof["track"], dtype=np.int16)
    K = len(fill)
    H, W = frame.shape[:2]
    x0, y0, x1, y1 = rect_to_px(rect, W, H)
    crop = frame[y0:y1, x0:x1]
    h, w = crop.shape[:2]
    if h < K:
        return out
    tol = int(cfg.get("rgb_tol", 35))
    best_edge, best_o = 0, 0
    for o in range(h - K + 1):
        e = run_edge(match_rows(crop[o:o + K], fill, tol) >= 0.6)
        if e > best_edge:
            best_edge, best_o = e, o
    ts = None
    if best_edge > 0:
        out.update(state="TARGET", pct=100.0 * best_edge / w)
    else:
        ts = max(float(match_rows(crop[o:o + K], track, tol).mean()) for o in range(h - K + 1))
        if ts >= 0.6:  # пустая часть узнаётся по собственному цвету (окно полупрозрачное, рамка не годится)
            out.update(state="EMPTY", pct=0.0)
        else:
            out.update(state="NO_TARGET", pct=None)
    out.update(edge=best_edge, w=w, crop=crop, track_score=ts, offset=best_o)
    return out


class Smoother:
    def __init__(self):
        self.buf = deque(maxlen=5)

    def clear(self):
        self.buf.clear()

    def push(self, state, pct, n):
        n = max(1, int(n))
        if self.buf.maxlen != n:
            self.buf = deque(self.buf, maxlen=n)
        self.buf.append((state, pct if pct is not None else 0.0))
        states = [s for s, _ in self.buf]
        cnt = Counter(states)
        top = max(cnt.values())
        cands = [s for s in cnt if cnt[s] == top]
        st = states[-1] if states[-1] in cands else cands[0]
        if st == "NO_TARGET":
            return st, None
        if st == "EMPTY":
            return st, 0.0
        vals = sorted(p for s, p in self.buf if s == "TARGET")
        return st, float(vals[len(vals) // 2]) if len(vals) % 2 else float((vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2)


class DeathDetector:
    """Смерть засчитывается, когда полоска пропала/опустела и это держится hold секунд, И выполнено одно из:
      1) последний надёжный HP был ниже порога thr;
      2) полоска стала EMPTY (рамка на месте, заливки нет) — HP дошло до нуля, даже если RB убили за пару кадров;
      3) HP быстро падал (не меньше fast_drop п.п. за последние 4 с) и был ниже fast_thr — RB убили быстрее,
         чем успели увидеть HP ниже порога.
    Если таргет пропал (NO_TARGET) при высоком или медленно падавшем HP — это потеря таргета, не смерть."""

    HIST_SEC = 4.0

    def __init__(self):
        self.reset()

    def reset(self):
        self.last_pct = None
        self.low_wall = None       # когда HP впервые стало ниже порога
        self.gone_since = None     # монотонное время начала пропажи (сглаженное состояние)
        self.raw_gone_wall = None  # когда впервые пропала полоска (сырые кадры)
        self._raw_gone = False
        self.raw_empty = 0         # подряд идущих сырых кадров EMPTY
        self.hist = deque()        # (время, HP%) последних кадров с целью

    def update(self, now, state, pct, raw_state, thr, hold, fast_thr=15.0, fast_drop=5.0):
        wall = datetime.now(timezone.utc)
        if raw_state == "TARGET":
            self._raw_gone = False
            self.raw_gone_wall = None
            self.raw_empty = 0
        else:
            if not self._raw_gone:
                self._raw_gone = True
                self.raw_gone_wall = wall
            if raw_state == "EMPTY" and self.last_pct is not None:
                self.raw_empty += 1   # копится, пока снова не появится заливка
        if state == "TARGET":
            self.gone_since = None
            self.last_pct = pct
            self.hist.append((now, pct))
            while self.hist and now - self.hist[0][0] > self.HIST_SEC:
                self.hist.popleft()
            if pct < thr:
                if self.low_wall is None:
                    self.low_wall = wall
            else:
                self.low_wall = None
            return None
        if self.last_pct is None:
            return None
        if self.gone_since is None:
            self.gone_since = now
        if now - self.gone_since < hold:
            return None
        lp = self.last_pct
        drop = max((p for _, p in self.hist), default=lp) - lp
        when = self.low_wall or self.raw_gone_wall or wall
        if lp < thr:
            ev = ("death", when, lp, f"HP был ниже {thr:g}%")
        elif self.raw_empty >= 2:
            ev = ("death", when, lp, "полоска опустела (HP дошло до нуля)")
        elif lp < fast_thr and drop >= fast_drop:
            ev = ("death", when, lp, f"HP быстро упал (−{drop:.0f}% за {self.HIST_SEC:g} с)")
        else:
            ev = ("lost", None, lp, "")
        self.last_pct = None
        self.low_wall = None
        self.gone_since = None
        self.hist.clear()
        self.raw_empty = 0
        return ev


# ============================================================================
# Распознавание имени (Tesseract, опционально)
# ============================================================================
def norm_name(s):
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]|_", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def best_match(text, bosses, min_ratio):
    """-> (boss_id, ratio) или None. Сравнение с name и aliases без учёта регистра, ё=е, с допуском на ошибки OCR."""
    lines = [norm_name(x) for x in re.split(r"[\r\n]+", text or "")]
    joined = norm_name(text)
    texts = [t for t in lines + [joined] if t]
    best = None
    for b in bosses:
        cands = [norm_name(b["name"])] + [norm_name(a) for a in (b["aliases"] or "").split(";")]
        for cand in filter(None, cands):
            for t in texts:
                if t == cand:
                    r = 1.0
                elif len(cand) >= 4 and len(t) >= 4 and (cand in t or t in cand):
                    r = max(0.9, difflib.SequenceMatcher(None, t, cand).ratio())
                else:
                    r = difflib.SequenceMatcher(None, t, cand).ratio()
                if r >= min_ratio and (best is None or r > best[1]):
                    best = (b["id"], r)
    return best


def setup_tesseract(cmd):
    if pytesseract is None:
        return False
    candidates = [cmd] if cmd else []
    candidates += [r"C:\Program Files\Tesseract-OCR\tesseract.exe", r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"]
    for c in candidates:
        if c and os.path.exists(c):
            pytesseract.pytesseract.tesseract_cmd = c
            break
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def prep_name_image(crop):
    """Текст -> чёрный на белом. Цвет текста заранее не известен: текст = пиксели, сильнее всего
    отличающиеся от фона (медианный цвет области), поэтому работает и для синего, и для белого, и для красного."""
    a = crop.astype(np.float32)
    med = np.median(a.reshape(-1, 3), axis=0)
    d = np.sqrt(((a - med) ** 2).sum(axis=2))
    top = max(float(np.percentile(d, 99)), 1.0)
    d = np.clip((d - 0.25 * top) / (0.5 * top), 0, 1)
    d[(d > 0.5).mean(axis=1) > 0.6, :] = 0   # длинные горизонтальные линии (рамка окна) — не текст
    d[:, (d > 0.5).mean(axis=0) > 0.8] = 0
    img = Image.fromarray((255 - d * 255).astype(np.uint8))
    img = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
    return ImageOps.expand(img, border=16, fill=255)


def ocr_name(frame, rect, tess_cmd=""):
    """-> (текст, подготовленная картинка)."""
    H, W = frame.shape[:2]
    x0, y0, x1, y1 = rect_to_px(rect, W, H)
    img = prep_name_image(frame[y0:y1, x0:x1])
    try:
        text = pytesseract.image_to_string(img, lang="rus+eng", config="--psm 7")
    except pytesseract.TesseractError:
        text = pytesseract.image_to_string(img, lang="eng", config="--psm 7")
    return text.strip(), img


# --- Распознавание имени по образцам (без Tesseract): шрифт и размер имени в клиенте всегда одинаковые ---
def text_map(crop):
    """Карта «текст/не текст» 0..1 без привязки к цвету текста и фона; обрезана по границам текста.
    None, если текста нет."""
    a = crop.astype(np.float32)
    med = np.median(a.reshape(-1, 3), axis=0)
    d = np.sqrt(((a - med) ** 2).sum(axis=2))
    top = max(float(np.percentile(d, 99)), 80.0)
    d = np.clip((d - 0.25 * top) / (0.5 * top), 0, 1)
    d[(d > 0.5).mean(axis=1) > 0.6, :] = 0
    d[:, (d > 0.5).mean(axis=0) > 0.8] = 0
    m = d > 0.5
    cnt = m.sum(axis=1)
    # строки текста: самая «плотная» группа строк (отсекает случайные блики и обрезки рамки окна)
    bands, cur = [], None
    for y in range(len(cnt)):
        if cnt[y] >= 3:
            if cur and y - cur[1] <= 3:
                cur[1] = y
            else:
                cur = [y, y]
                bands.append(cur)
    if not bands:
        return None
    y0, y1 = max(bands, key=lambda b: int(cnt[b[0]:b[1] + 1].sum()))
    while y0 > 0 and cnt[y0 - 1] >= 1:
        y0 -= 1
    while y1 < len(cnt) - 1 and cnt[y1 + 1] >= 1:
        y1 += 1
    band = m[y0:y1 + 1]
    if band.sum() < 15:
        return None
    xs = np.flatnonzero(band.any(axis=0))
    return d[y0:y1 + 1, xs[0]:xs[-1] + 1]


def map_similarity(a, b):
    if abs(a.shape[1] - b.shape[1]) > max(3, 0.15 * max(a.shape[1], b.shape[1])) or abs(a.shape[0] - b.shape[0]) > 3:
        return 0.0
    if a.shape != b.shape:
        b = np.asarray(Image.fromarray(b, mode="F").resize((a.shape[1], a.shape[0]), Image.BILINEAR))
    if a.std() < 1e-6 or b.std() < 1e-6:
        return 0.0
    c = float(np.corrcoef(a.ravel(), b.ravel())[0, 1])
    return 0.0 if c != c else c


class NameTemplates:
    """Образцы имён боссов: names/<id босса>_<метка>.png — вырезка области имени из кадра."""

    def __init__(self, folder):
        self.folder = folder
        self._sig = None
        self._maps = {}   # boss_id -> [map, ...]

    def _reload(self):
        try:
            files = sorted(f for f in os.listdir(self.folder) if f.lower().endswith(".png"))
        except OSError:
            files = []
        sig = tuple((f, os.path.getmtime(os.path.join(self.folder, f))) for f in files)
        if sig == self._sig:
            return
        self._sig, self._maps = sig, {}
        for f in files:
            try:
                bid = int(f.split("_", 1)[0])
                m = text_map(np.array(Image.open(os.path.join(self.folder, f)).convert("RGB")))
            except Exception:
                continue
            if m is not None:
                self._maps.setdefault(bid, []).append(m)

    def count(self, boss_id=None):
        self._reload()
        return sum(len(v) for v in self._maps.values()) if boss_id is None else len(self._maps.get(boss_id, []))

    def add(self, boss_id, crop):
        if text_map(crop) is None:
            return False
        os.makedirs(self.folder, exist_ok=True)
        Image.fromarray(crop).save(os.path.join(self.folder, f"{boss_id}_{datetime.now():%Y%m%d_%H%M%S}.png"))
        return True

    def match(self, crop, boss_ids, min_score=0.8):
        """-> (boss_id, score) лучшего образца среди активных боссов или None; второй результат — карта текста."""
        self._reload()
        m = text_map(crop)
        if m is None:
            return None, m
        best = None
        for bid, maps in self._maps.items():
            if bid not in boss_ids:
                continue
            for t in maps:
                sc = map_similarity(m, t)
                if sc >= min_score and (best is None or sc > best[1]):
                    best = (bid, sc)
        return best, m


# ============================================================================
# Звук
# ============================================================================
def play(kind):
    seqs = {"death": [(880, 150), (660, 150), (440, 350)],
            "respawn": [(660, 150), (880, 150), (1100, 400)]}

    def run():
        try:
            for f, d in seqs[kind]:
                winsound.Beep(f, d)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


# ============================================================================
# Поток слежения
# ============================================================================
class Monitor(threading.Thread):
    def __init__(self, store, db):
        super().__init__(daemon=True)
        self.store, self.db = store, db
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.hwnd = 0
        self.need_reset = False
        self.events = queue.Queue()
        self.last_frame = None
        self.msg = ""
        self.snap = dict(status="nowin", state=None, pct=None, method="—", win=None, debug=None, ocr=None)
        self.det = DeathDetector()
        self.sm = Smoother()
        self.ocr = dict(text="", boss=None, ratio=0.0, ts=0.0)
        self.last_ocr = 0.0
        self.last_restore = 0.0
        self.templates = NameTemplates(os.path.join(APP_DIR, "names"))
        self.tess_ok = None

    # --- API для UI ---
    def set_hwnd(self, hwnd):
        with self.lock:
            self.hwnd = hwnd
            self.need_reset = True
            self.last_frame = None

    def get_frame(self):
        with self.lock:
            return None if self.last_frame is None else self.last_frame.copy()

    def get_snapshot(self):
        with self.lock:
            s = dict(self.snap)
            s["message"] = self.msg
            return s

    def stop(self):
        self.stop_evt.set()

    # --- внутреннее ---
    def say(self, text):
        with self.lock:
            self.msg = f"[{datetime.now().strftime('%H:%M:%S')}] {text}"

    def _snap(self, **kw):
        with self.lock:
            self.snap.update(kw)

    def run(self):
        cap = Capturer()
        while not self.stop_evt.is_set():
            t0 = time.monotonic()
            cfg = self.store.get()
            period = 1.0 / max(0.5, min(30.0, float(cfg["poll_hz"])))
            with self.lock:
                hwnd, reset = self.hwnd, self.need_reset
                self.need_reset = False
            if reset:
                self.det.reset()
                self.sm.clear()
            try:
                self.step(cap, cfg, hwnd)
            except Exception as e:
                traceback.print_exc()
                self._snap(status="error")
                self.say(f"Ошибка захвата/анализа: {e}")
                self.det.reset()
                self.sm.clear()
            self.stop_evt.wait(max(0.01, period - (time.monotonic() - t0)))
        cap.close()

    def step(self, cap, cfg, hwnd):
        if not hwnd:
            self._snap(status="nowin", state=None, pct=None, win=None, debug=None)
            return
        if not win32gui.IsWindow(hwnd):
            with self.lock:
                self.hwnd = 0
            self.det.reset()
            self.sm.clear()
            self._snap(status="closed", state=None, pct=None, win=None, debug=None)
            self.events.put(("closed",))
            return
        if win32gui.IsIconic(hwnd):
            self.det.reset()
            self.sm.clear()
            if cfg["restore_minimized"] and time.monotonic() - self.last_restore > 2.0:
                # Свёрнутое окно не рисуется и не снимается. Разворачиваем БЕЗ активации и уводим под остальные окна.
                self.last_restore = time.monotonic()
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
                win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, 0, 0, 0, 0,
                                      win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
                self.say("Окно было свёрнуто — развёрнуто без активации и отправлено под остальные окна.")
                return
            self._snap(status="minimized", state=None, pct=None, debug=None)
            return
        frame, method, wrect, client = cap.grab(hwnd, cfg["capture_mode"])
        win = dict(title=win32gui.GetWindowText(hwnd), hwnd=hwnd, wrect=wrect, client=client)
        with self.lock:
            self.last_frame = frame
        self._snap(status="running", method=method, win=win)

        res = read_bar(frame, cfg)
        if res["state"] is None:
            self._snap(state=None, pct=None, debug=None)
            self.say("Выберите полоску HP кнопкой «Выбрать полоску HP»." if PROFILE else
                     "Не найден bar_profile.json (python tools/build_profile.py).")
            return

        state, pct = self.sm.push(res["state"], res["pct"], cfg["smooth_n"])

        # имя цели (по желанию): сначала по образцам (names/), затем, если не нашли, — Tesseract
        if cfg["detect_name"] and cfg["name_rect"] and state == "TARGET" and time.time() - self.last_ocr > 1.0:
            self.last_ocr = time.time()
            try:
                H, W = frame.shape[:2]
                x0, y0, x1, y1 = rect_to_px(cfg["name_rect"], W, H)
                crop = frame[y0:y1, x0:x1]
                active = {b["id"]: b for b in self.db.bosses(active_only=True)}
                m, tmap = self.templates.match(crop, set(active))
                prep = None if tmap is None else Image.fromarray((255 - tmap * 255).astype(np.uint8)).resize(
                    (tmap.shape[1] * 4, tmap.shape[0] * 4), Image.NEAREST)
                if m:
                    self.ocr = dict(text=f"образец «{active[m[0]]['name']}»", boss=m[0], ratio=m[1], ts=time.time(), prep=prep)
                else:
                    text, ratio, boss = "", 0.0, None
                    if self.tess_ok is None:
                        self.tess_ok = setup_tesseract(cfg["tesseract_cmd"])
                    if self.tess_ok:
                        text, prep2 = ocr_name(frame, cfg["name_rect"], cfg["tesseract_cmd"])
                        prep = prep2 if prep is None else prep
                        mm = best_match(text, list(active.values()), float(cfg["name_match_min"]))
                        boss, ratio = (mm[0], mm[1]) if mm else (None, 0.0)
                    else:
                        text = "(нет совпадения с образцами; Tesseract не установлен)"
                    self.ocr = dict(text=text, boss=boss, ratio=ratio, ts=time.time(), prep=prep)
            except Exception as e:
                traceback.print_exc()
                self.ocr = dict(text=f"ошибка: {e}", boss=None, ratio=0.0, ts=time.time())

        if cfg["detect_name"] and not cfg["name_rect"]:
            self.say("Включено определение по имени, но область имени не выбрана — смерть записана не будет.")
        dbg = None
        if cfg["debug"]:
            dbg = dict(crop=res["crop"].copy(), edge=res["edge"], w=res["w"], raw_state=res["state"],
                       raw_pct=res["pct"], track=res["track_score"], ocr=dict(self.ocr))
        self._snap(state=state, pct=pct, debug=dbg)

        ev = self.det.update(time.monotonic(), state, pct if pct is not None else 0.0, res["state"],
                             float(cfg["low_hp_pct"]), float(cfg["hold_sec"]),
                             float(cfg["fast_kill_pct"]), float(cfg["fast_drop_pct"]))
        if ev:
            kind, when, lp, why = ev
            if kind == "lost":
                self.say(f"Таргет потерян при {lp:.1f}% — смерть НЕ засчитана.")
            else:
                self.handle_death(cfg, when, lp, why)

    def handle_death(self, cfg, when, last_pct, why=""):
        boss_id = cfg["boss_id"]
        if cfg["detect_name"]:
            o = self.ocr
            if o["boss"] is None or time.time() - o["ts"] > 120:
                self.say(f"Имя цели не совпало ни с одним боссом (распознано: «{o['text']}») — смерть не записана.")
                return
            boss_id = o["boss"]
        if boss_id is None:
            self.say("Похоже на смерть, но босс не выбран («Слежу за») — не записано.")
            return
        ok, res = self.db.add_kill(boss_id, when, cfg["window_label"], round(last_pct, 2), "auto",
                                   None, float(cfg["cooldown_min"]))
        b = self.db.boss(boss_id)
        name = b["name"] if b else f"#{boss_id}"
        if ok:
            self.say(f"СМЕРТЬ записана: {name}, {local_str(when)} (HP до смерти {last_pct:.1f}%; {why}).")
            self.events.put(("death", boss_id))
        else:
            self.say(f"{name}: смерть не записана — {res}.")


# ============================================================================
# Синхронизация с сервером
# ============================================================================
SYNC_BATCH = 500


class SyncError(Exception):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code   # HTTP-код ответа сервера, если он был


def sync_post(url, key, payload, timeout=15, path="/api/v1/ingest"):
    """POST на сервер. Возвращает ответ (dict) или бросает SyncError с понятным текстом."""
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SyncError("сервер отклонил ключ (401)", 401)
        raise SyncError(f"сервер ответил {e.code}", e.code)
    except urllib.error.URLError as e:
        raise SyncError(f"нет связи: {e.reason}")
    except (OSError, ValueError) as e:
        raise SyncError(f"ошибка связи: {e}")


def sync_upload_image(url, key, boss_name, data, timeout=20):
    """Портрет босса на сервер: тело — байты картинки. -> True, если сервер сохранил новую версию."""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/v1/boss-image?boss=" + urllib.parse.quote(boss_name, safe=""),
        data=data, headers={"Content-Type": "application/octet-stream", "Authorization": f"Bearer {key}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return bool(json.load(r).get("changed"))
    except urllib.error.HTTPError as e:
        raise SyncError("сервер отклонил ключ (401)" if e.code == 401 else f"сервер ответил {e.code}", e.code)
    except urllib.error.URLError as e:
        raise SyncError(f"нет связи: {e.reason}")
    except (OSError, ValueError) as e:
        raise SyncError(f"ошибка связи: {e}")


class Syncer(threading.Thread):
    """Фоновая отправка боссов и смертей на сервер. Идемпотентна: сервер отсекает повторы,
    поэтому при обрыве связи просто повторяем в следующем цикле."""

    def __init__(self, store, db):
        super().__init__(daemon=True)
        self.store, self.db = store, db
        self.stop_evt = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.status = ("off", "Синхронизация выключена")
        self.sent_bosses = None   # последний успешно отправленный список боссов
        self.full_evt = threading.Event()
        self.sent_images = {}     # имя босса -> (файл, mtime, размер) последней отправленной картинки

    def kick(self):
        self.wake.set()

    def request_full(self):
        """Полная синхронизация: сервер становится точной копией трекера (выполняется в фоновом потоке)."""
        self.full_evt.set()
        self.wake.set()

    def stop(self):
        self.stop_evt.set()
        self.wake.set()

    def get_status(self):
        with self.lock:
            return self.status

    def _set(self, kind, text):
        with self.lock:
            self.status = (kind, f"[{datetime.now().strftime('%H:%M:%S')}] {text}")

    def run(self):
        while not self.stop_evt.is_set():
            self.wake.clear()   # kick во время отправки не потеряется: следующий wait сразу вернётся
            cfg = self.store.get()
            if cfg["sync_enabled"] and cfg["sync_url"].strip() and cfg["sync_key"].strip():
                try:
                    if self.full_evt.is_set():
                        self.full_evt.clear()
                        self.full_sync(cfg)
                    else:
                        self.sync_once(cfg)
                except SyncError as e:
                    self._set("err", f"Сервер: {e}. Повторю позже.")
                except Exception as e:
                    traceback.print_exc()
                    self._set("err", f"Сервер: внутренняя ошибка ({e})")
            else:
                self.full_evt.clear()
                self._set("off", "Синхронизация выключена")
                self.sent_bosses = None
                self.sent_images = {}
            try:
                interval = float(cfg["sync_interval"])
            except (TypeError, ValueError):
                interval = 60.0
            self.wake.wait(max(10.0, min(3600.0, interval)))

    def _bosses_payload(self, game="main"):
        return [{
            "name": b["name"],
            "aliases": [a.strip() for a in (b["aliases"] or "").split(";") if a.strip()],
            "respawn_min_hours": b["respawn_min_hours"],
            "respawn_max_hours": b["respawn_max_hours"],
            "is_active": bool(b["is_active"]),
            "l2c_id": b["l2c_id"],      # id NPC на l2central.info: страница строит по нему ссылку
            "l2c_game": game,           # раздел сайта: main | essence | classic
        } for b in self.db.bosses()]

    def sync_once(self, cfg):
        url, key = cfg["sync_url"].strip(), cfg["sync_key"].strip()
        sent = rejected = deleted = 0
        first_reason = ""
        while True:
            rows = self.db.sync_pending(SYNC_BATCH)
            dels = self.db.pending_deletes(SYNC_BATCH)
            bosses = self._bosses_payload(cfg.get("l2c_game") or "main")
            if not rows and not dels and bosses == self.sent_bosses:
                break
            kills = [{
                "boss": r["boss_name"],
                "killed_at": r["killed_at"],
                # стабильный ключ записи: не меняется при правке, сервер по нему обновляет, а не дублирует
                "external_id": r["uid"],
                "window_label": r["window_label"] or "",
                "last_hp_pct": r["last_hp_pct"],
                "source": r["source"] or "",
                "note": r["note"] or "",
                "respawn_from": r["respawn_from"],
                "respawn_to": r["respawn_to"],
            } for r in rows]
            res = sync_post(url, key, {"bosses": bosses, "kills": kills, "deleted": dels})
            self.sent_bosses = bosses
            self.db.clear_deletes(dels)   # сервер удалил (или такой записи у него уже нет)
            deleted += len(dels)
            bad = {x["index"] for x in res.get("rejected", []) if x.get("kind") == "kill"}
            if not first_reason and res.get("rejected"):
                first_reason = res["rejected"][0].get("reason", "")
            self.db.mark_synced([r["id"] for i, r in enumerate(rows) if i not in bad])
            sent += len(rows) - len(bad)
            rejected += len(bad)
            if (len(rows) < SYNC_BATCH and len(dels) < SYNC_BATCH) or (len(bad) == len(rows) and not dels):
                break   # всё отправлено либо нет прогресса (остальное сервер отклоняет)
        self._push_images(url, key, cfg.get("l2c_game") or "main")
        if rejected:
            self._set("err", f"Сервер отклонил смертей: {rejected} ({first_reason})")
        elif sent or deleted:
            parts = ([f"отправлено смертей: {sent}"] if sent else []) + ([f"удалено: {deleted}"] if deleted else [])
            self._set("ok", "Сервер: " + ", ".join(parts))
        elif self.status[0] != "ok":
            self._set("ok", "Связь с сервером есть, всё отправлено")

    def boss_names_with_images(self, game):
        """Имена боссов, у которых в кэше l2central есть картинка."""
        names = []
        for b in self.db.bosses():
            cached = l2c_cached(game, b["l2c_id"]) if b["l2c_id"] else None
            if cached and cached[1]:
                names.append(b["name"])
        return names

    def _push_images(self, url, key, game):
        """Портреты боссов из кэша l2central (их скачивает сам трекер) -> сервер. Только новые и изменённые."""
        for b in self.db.bosses():
            if not b["l2c_id"]:
                continue
            cached = l2c_cached(game, b["l2c_id"])
            path = cached[1] if cached else None
            if not path:
                continue          # картинка ещё не скачана — попробуем в следующем цикле
            try:
                st = os.stat(path)
                sig = (path, st.st_mtime_ns, st.st_size)
                if self.sent_images.get(b["name"]) == sig:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            try:
                sync_upload_image(url, key, b["name"], data)
            except SyncError as e:
                if e.code in (400, 413):
                    self.sent_images[b["name"]] = sig     # сервер не принимает эту картинку — не долбим повторно
                    continue
                if e.code in (404, 405):
                    continue      # босса ещё нет на сервере либо сервер старый (без картинок)
                raise
            self.sent_images[b["name"]] = sig

    def full_sync(self, cfg):
        """Трекер — главная система: выгружает ВСЁ и удаляет на сервере то, чего нет в трекере.
        Удаление идёт только после успешной выгрузки: при любой ошибке сети на сервере ничего не пропадёт."""
        url, key = cfg["sync_url"].strip(), cfg["sync_key"].strip()
        self._set("run", "Полная синхронизация: выгружаю всё…")
        self.db.reset_sync()
        self.db.clear_all_deletes()     # итоговая чистка ниже покрывает и удалённые ранее записи
        self.sent_bosses = None
        self.sent_images = {}
        self.sync_once(cfg)
        unsent = len(self.db.sync_pending(1))
        try:
            res = sync_post(url, key, {"kills": self.db.all_uids(), "bosses": [b["name"] for b in self.db.bosses()],
                                       "images": self.boss_names_with_images(cfg.get("l2c_game") or "main")},
                            timeout=60, path="/api/v1/reconcile")
        except SyncError as e:
            if e.code in (404, 405):   # старый сервер: такого адреса нет
                raise SyncError("сервер не поддерживает полную синхронизацию — обновите сервер (данные выгружены, "
                                "ничего не удалено)")
            raise
        text = (f"Полная синхронизация завершена. Удалено на сервере: смертей {res.get('kills_deleted', 0)}, "
                f"боссов {res.get('bosses_deleted', 0)}, картинок {res.get('images_deleted', 0)}.")
        if unsent:
            self._set("err", text + " Часть смертей сервер отклонил (на сервере они не появились).")
        else:
            self._set("ok", text)


# ============================================================================
# l2central.info: имя и картинка босса по id NPC
# ============================================================================
L2C_HOST = "https://l2central.info"
L2C_GAMES = ("main", "essence", "classic")
L2C_DIR = os.path.join(APP_DIR, "l2c_cache")
_L2C_NAME_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
_L2C_IMG_RE = re.compile(r'<div class="preview">\s*<img[^>]*?src="([^"]+)"', re.S)


def _l2c_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def l2c_cached(game, npc_id):
    """-> (имя, путь к картинке или None) из кэша либо None."""
    meta = os.path.join(L2C_DIR, f"{game}_{npc_id}.json")
    try:
        with open(meta, "r", encoding="utf-8") as f:
            name = json.load(f)["name"]
    except Exception:
        return None
    img = os.path.join(L2C_DIR, f"{game}_{npc_id}.img")
    return name, (img if os.path.exists(img) else None)


_L2C_JS = """(() => {
  const h = document.querySelector('h1'); const im = document.querySelector('.preview img');
  return h ? JSON.stringify({name: h.textContent.trim(), img: im ? im.src : ''}) : '';
})()"""


def l2c_browser_main(game, npc_id, out_path):
    """Режим «--l2c-browser»: встроенный браузер (WebView2) открывает страницу и отдаёт имя и адрес картинки в out_path."""
    import webview
    url = f"{L2C_HOST}/{game}/npcs/{int(npc_id)}.html"
    win = webview.create_window("l2central", url, width=900, height=650, hidden=True)

    def work():
        deadline, seen = time.time() + 25, None
        try:
            while time.time() < deadline:
                time.sleep(0.5)
                try:
                    r = win.evaluate_js(_L2C_JS)
                except Exception:
                    continue
                if r:
                    seen = json.loads(r)
                    if seen["img"] or time.time() > deadline - 20:   # картинка подгрузилась (или ждали достаточно)
                        break
            if seen:
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(seen, f, ensure_ascii=False)
        finally:
            win.destroy()
    webview.start(work)


def _l2c_via_browser(game, npc_id, timeout=40):
    """Запасной путь: страницу открывает встроенный браузер в отдельном процессе -> (имя, url картинки)."""
    import subprocess
    import tempfile
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.remove(out)
    cmd = ([sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]) +           ["--l2c-browser", game, str(int(npc_id)), out]
    try:
        subprocess.run(cmd, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(out, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        raise ValueError("встроенный браузер не смог открыть страницу (нет сети, неверный id или не установлен pywebview/WebView2)")
    finally:
        if os.path.exists(out):
            os.remove(out)
    return d["name"], d.get("img") or ""


def l2c_fetch(game, npc_id, timeout=10):
    """Получает имя и картинку NPC, кэширует -> (имя, путь к картинке или None). Бросает исключение при ошибке.
    Сначала обычный запрос; если сайт отдал пустую страницу — открывает её во встроенном браузере."""
    if game not in L2C_GAMES:
        game = "main"
    name, img_url = "", ""
    try:
        html = _l2c_get(f"{L2C_HOST}/{game}/npcs/{int(npc_id)}.html", timeout).decode("utf-8", "replace")
    except Exception:
        html = ""
    m = _L2C_NAME_RE.search(html)
    if m:
        name = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        mi = _L2C_IMG_RE.search(html)
        img_url = mi.group(1) if mi else ""
    if not name and not html.strip():
        name, img_url = _l2c_via_browser(game, npc_id)
    if not name:
        raise ValueError("не удалось найти имя на странице (неверный id?)")
    name = name.replace("&amp;", "&").replace("&#039;", "'").replace("&quot;", '"')
    os.makedirs(L2C_DIR, exist_ok=True)
    img_path = os.path.join(L2C_DIR, f"{game}_{npc_id}.img")
    if img_url:
        try:
            data = _l2c_get(urllib.parse.urljoin(L2C_HOST + "/", img_url), timeout)
            Image.open(io.BytesIO(data)).verify()
            with open(img_path, "wb") as f:
                f.write(data)
        except Exception:
            pass   # без картинки обойдёмся
    with open(os.path.join(L2C_DIR, f"{game}_{npc_id}.json"), "w", encoding="utf-8") as f:
        json.dump({"name": name}, f, ensure_ascii=False)
    return name, (img_path if os.path.exists(img_path) else None)


def l2c_thumb(path, size):
    """Картинка из кэша, вписанная в size x size -> PhotoImage или None."""
    try:
        im = Image.open(path).convert("RGBA")
        im.thumbnail((size, size))
        return ImageTk.PhotoImage(im)
    except Exception:
        return None


# ============================================================================
# Выбор области / точки на картинке
# ============================================================================
class ImagePicker(tk.Toplevel):
    ZOOMS = [25, 33, 50, 67, 100, 150, 200, 300, 400, 600, 800, 1200]
    MAX_PIXELS = 25_000_000

    def __init__(self, parent, arr, mode, title, hint):
        super().__init__(parent)
        self.title(title)
        self.mode = mode
        self.img = Image.fromarray(arr)
        self.iw, self.ih = self.img.size
        self.result = None
        self.sel = None
        self._start = None
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()

        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text=hint, wraplength=int(sw * 0.55), justify="left").pack(side="left", padx=6, pady=4)
        ttk.Button(top, text="Отмена", command=self.destroy).pack(side="right", padx=4)
        self.btn_ok = ttk.Button(top, text="OK", command=self.ok, state="disabled")
        self.btn_ok.pack(side="right", padx=4)
        self.zoom_var = tk.StringVar()
        cb = ttk.Combobox(top, textvariable=self.zoom_var, values=[f"{z}%" for z in self.ZOOMS], width=7, state="readonly")
        cb.pack(side="right", padx=4)
        ttk.Label(top, text="Масштаб:").pack(side="right")
        cb.bind("<<ComboboxSelected>>", lambda e: self.set_zoom(int(self.zoom_var.get().rstrip("%")) / 100))

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, bg="#202020", highlightthickness=0, cursor="crosshair")
        xs = ttk.Scrollbar(body, orient="horizontal", command=self.canvas.xview)
        ys = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        xs.pack(side="bottom", fill="x")
        ys.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        if mode == "rect":
            z = min(1.0, sw * 0.9 / self.iw, sh * 0.75 / self.ih)
        else:
            z = min(12.0, sw * 0.8 / self.iw)
        self.zoom = 1.0
        self.set_zoom(z)
        self.geometry(f"{int(min(self.iw * self.zoom + 30, sw * 0.95))}x{int(min(self.ih * self.zoom + 90, sh * 0.9))}+20+20")

        c = self.canvas
        c.bind("<ButtonPress-1>", self.on_press)
        c.bind("<B1-Motion>", self.on_drag)
        c.bind("<ButtonRelease-1>", self.on_release)
        c.bind("<MouseWheel>", lambda e: c.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        c.bind("<Shift-MouseWheel>", lambda e: c.xview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.bind("<Escape>", lambda e: self.destroy())
        self.transient(parent)
        self.wait_visibility()
        self.grab_set()
        self.focus_set()

    def set_zoom(self, z):
        z = min(z, (self.MAX_PIXELS / (self.iw * self.ih)) ** 0.5)
        self.zoom = z
        self.zoom_var.set(f"{round(z * 100)}%")
        w, h = max(1, int(self.iw * z)), max(1, int(self.ih * z))
        im = self.img.resize((w, h), Image.NEAREST if z >= 1 else Image.BILINEAR)
        self.photo = ImageTk.PhotoImage(im)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.configure(scrollregion=(0, 0, w, h))
        self.draw_sel()

    def _pt(self, e):
        x = min(max(self.canvas.canvasx(e.x) / self.zoom, 0), self.iw - 1)
        y = min(max(self.canvas.canvasy(e.y) / self.zoom, 0), self.ih - 1)
        return x, y

    def draw_sel(self):
        self.canvas.delete("sel")
        z = self.zoom
        if self.sel is None:
            return
        if self.mode == "rect":
            x0, y0, x1, y1 = self.sel
            self.canvas.create_rectangle(x0 * z, y0 * z, (x1 + 1) * z, (y1 + 1) * z, outline="red", width=2, tags="sel")
        else:
            x, y = self.sel
            r = 10
            self.canvas.create_line((x + .5) * z - r, (y + .5) * z, (x + .5) * z + r, (y + .5) * z, fill="red", width=2, tags="sel")
            self.canvas.create_line((x + .5) * z, (y + .5) * z - r, (x + .5) * z, (y + .5) * z + r, fill="red", width=2, tags="sel")

    def on_press(self, e):
        x, y = self._pt(e)
        if self.mode == "rect":
            self._start = (x, y)
            self.sel = (int(x), int(y), int(x), int(y))
        else:
            self.sel = (int(x), int(y))
            self.btn_ok.config(state="normal")
        self.draw_sel()

    def on_drag(self, e):
        if self.mode == "rect" and self._start:
            x, y = self._pt(e)
            sx, sy = self._start
            self.sel = (int(min(sx, x)), int(min(sy, y)), int(max(sx, x)), int(max(sy, y)))
            self.draw_sel()

    def on_release(self, e):
        if self.mode == "rect" and self.sel and (self.sel[2] - self.sel[0] >= 2):
            self.btn_ok.config(state="normal")

    def ok(self):
        self.result = self.sel
        self.destroy()


# ============================================================================
# Диалог босса
# ============================================================================
class BossDialog(tk.Toplevel):
    def __init__(self, parent, boss=None, game="main"):
        super().__init__(parent)
        self.title("Босс")
        self.result = None
        self.game = game
        self._photo = None
        self._pulled = None
        self.resizable(False, False)
        f = ttk.Frame(self, padding=10)
        f.pack()
        self.v_l2c = tk.StringVar(value="" if not boss or not boss["l2c_id"] else str(boss["l2c_id"]))
        self.v_name = tk.StringVar(value=boss["name"] if boss else "")
        self.v_alias = tk.StringVar(value=(boss["aliases"] or "") if boss else "")
        self.v_min = tk.StringVar(value="" if not boss or boss["respawn_min_hours"] is None else str(boss["respawn_min_hours"]))
        self.v_max = tk.StringVar(value="" if not boss or boss["respawn_max_hours"] is None else str(boss["respawn_max_hours"]))
        self.v_act = tk.IntVar(value=1 if not boss else int(boss["is_active"]))
        rows = [("Название:", self.v_name), ("Варианты написания (через «;»):", self.v_alias),
                ("Респ от, часов:", self.v_min), ("Респ до, часов:", self.v_max)]
        for i, (lbl, var) in enumerate(rows):
            ttk.Label(f, text=lbl).grid(row=i, column=0, sticky="e", pady=3, padx=4)
            ttk.Entry(f, textvariable=var, width=40).grid(row=i, column=1, pady=3)
        ttk.Checkbutton(f, text="Активен", variable=self.v_act).grid(row=4, column=1, sticky="w")
        ttk.Label(f, text="ID на l2central:").grid(row=5, column=0, sticky="e", pady=3, padx=4)
        lf = ttk.Frame(f)
        lf.grid(row=5, column=1, sticky="w", pady=3)
        ttk.Entry(lf, textvariable=self.v_l2c, width=12).pack(side="left")
        ttk.Button(lf, text="Подтянуть имя и картинку", command=self.pull).pack(side="left", padx=6)
        self.lbl_img = ttk.Label(f, text="", foreground="#666666", compound="left")
        self.lbl_img.grid(row=6, column=1, sticky="w", pady=(0, 3))
        bf = ttk.Frame(f)
        bf.grid(row=7, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(bf, text="Сохранить", command=self.ok).pack(side="left", padx=4)
        ttk.Button(bf, text="Отмена", command=self.destroy).pack(side="left", padx=4)
        self.transient(parent)
        self.wait_visibility()
        self.grab_set()
        c = l2c_cached(game, boss["l2c_id"]) if boss and boss["l2c_id"] else None
        if c:
            self.show(*c)

    def l2c_id(self):
        """-> int | None; ValueError при мусоре в поле."""
        s = self.v_l2c.get().strip()
        if not s:
            return None
        if not s.isdigit() or int(s) <= 0:
            raise ValueError
        return int(s)

    def show(self, name, img):
        self._photo = l2c_thumb(img, 96) if img else None
        self.lbl_img.configure(text=name, image=self._photo or "")

    def pull(self, quiet=False):
        """Подтягивает имя и картинку с l2central, подставляет имя в поле. -> True при успехе."""
        try:
            npc = self.l2c_id()
        except ValueError:
            messagebox.showerror("Босс", "ID на l2central — целое положительное число.", parent=self)
            return False
        if npc is None:
            return False
        self.config(cursor="watch")
        self.update_idletasks()
        try:
            name, img = l2c_fetch(self.game, npc)
        except Exception as e:
            c = l2c_cached(self.game, npc)
            if c:
                name, img = c
            else:
                if not quiet:
                    messagebox.showerror("Босс", f"Не удалось получить данные с l2central:\n{e}", parent=self)
                return False
        finally:
            self.config(cursor="")
        self._pulled = npc
        self.v_name.set(name)
        self.show(name, img)
        return True

    def ok(self):
        try:
            self.l2c_id()
        except ValueError:
            messagebox.showerror("Босс", "ID на l2central — целое положительное число.", parent=self)
            return
        if self.l2c_id() is not None and self.l2c_id() != self._pulled and not self.pull(quiet=True):
            if not self.v_name.get().strip():
                messagebox.showerror("Босс", "Не удалось получить имя с l2central — введите название вручную.", parent=self)
                return
            if not messagebox.askyesno("Босс", "Не удалось получить данные с l2central.\n"
                                       "Сохранить с введённым названием (имя и картинка подтянутся позже)?", parent=self):
                return
        name = self.v_name.get().strip()
        if not name:
            messagebox.showerror("Босс", "Введите название.", parent=self)
            return

        def num(s):
            s = s.strip().replace(",", ".")
            return float(s) if s else None
        try:
            rmin, rmax = num(self.v_min.get()), num(self.v_max.get())
        except ValueError:
            messagebox.showerror("Босс", "Время респауна — число (часы).", parent=self)
            return
        if rmin is not None and rmax is not None and rmax < rmin:
            messagebox.showerror("Босс", "«Респ до» не может быть меньше «Респ от».", parent=self)
            return
        self.result = (name, self.v_alias.get().strip(), rmin, rmax, self.v_act.get(), self.l2c_id())
        self.destroy()


def parse_full_time(text):
    """ДД.ММ.ГГГГ ЧЧ:ММ[:СС] (как показывает история) либо короткие форматы parse_manual_time."""
    m = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*", text)
    if not m:
        return parse_manual_time(text)
    d, mo, y, hh, mm, ss = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0)).astimezone()
    except ValueError:
        raise ValueError("Некорректная дата или время.")


class KillDialog(tk.Toplevel):
    """Правка записи смерти: босс, время, заметка."""

    def __init__(self, parent, kill, bosses):
        super().__init__(parent)
        self.title("Запись смерти")
        self.result = None
        self.resizable(False, False)
        self.bosses = {b["name"]: b["id"] for b in bosses}
        cur = next((b["name"] for b in bosses if b["id"] == kill["boss_id"]), "")
        f = ttk.Frame(self, padding=10)
        f.pack()
        self.v_boss = tk.StringVar(value=cur)
        self.v_time = tk.StringVar(value=local_str(parse_iso(kill["killed_at"])))
        self.v_note = tk.StringVar(value=kill["note"] or "")
        ttk.Label(f, text="Босс:").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        ttk.Combobox(f, textvariable=self.v_boss, values=list(self.bosses), state="readonly", width=37).grid(
            row=0, column=1, sticky="w")
        rows = [("Время смерти:", self.v_time), ("Заметка:", self.v_note)]
        for i, (lbl, var) in enumerate(rows, start=1):
            ttk.Label(f, text=lbl).grid(row=i, column=0, sticky="e", padx=4, pady=3)
            ttk.Entry(f, textvariable=var, width=40).grid(row=i, column=1, sticky="w")
        ttk.Label(f, text="Время: ДД.ММ.ГГГГ ЧЧ:ММ:СС (секунды можно не указывать). Изменения уйдут на сервер.",
                  foreground="#666666", wraplength=380, justify="left").grid(row=4, column=0, columnspan=2, sticky="w",
                                                                              padx=4, pady=(4, 0))
        bf = ttk.Frame(f)
        bf.grid(row=5, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(bf, text="Сохранить", command=self.ok).pack(side="left", padx=4)
        ttk.Button(bf, text="Отмена", command=self.destroy).pack(side="left", padx=4)
        self.transient(parent)
        self.wait_visibility()
        self.grab_set()

    def ok(self):
        boss_id = self.bosses.get(self.v_boss.get())
        if boss_id is None:
            messagebox.showerror("Запись смерти", "Выберите босса.", parent=self)
            return
        try:
            when = parse_full_time(self.v_time.get())
        except ValueError as e:
            messagebox.showerror("Запись смерти", str(e), parent=self)
            return
        if when > datetime.now().astimezone() + timedelta(minutes=5):
            messagebox.showerror("Запись смерти", "Время смерти не может быть в будущем.", parent=self)
            return
        self.result = (boss_id, when, self.v_note.get().strip() or None)
        self.destroy()


class SyncDialog(tk.Toplevel):
    """Настройки отправки данных на сервер."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.title("Синхронизация с сервером")
        self.resizable(False, False)
        cfg = app.cfg()
        f = ttk.Frame(self, padding=10)
        f.pack()
        self.v_on = tk.IntVar(value=int(cfg["sync_enabled"]))
        self.v_url = tk.StringVar(value=cfg["sync_url"])
        self.v_key = tk.StringVar(value=cfg["sync_key"])
        self.v_int = tk.StringVar(value=str(cfg["sync_interval"]))
        self.v_show = tk.IntVar(value=0)
        ttk.Checkbutton(f, text="Отправлять боссов и смерти на сервер", variable=self.v_on).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(f, text="Адрес сервера:").grid(row=1, column=0, sticky="e", padx=4, pady=3)
        ttk.Entry(f, textvariable=self.v_url, width=44).grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="Ключ (токен):").grid(row=2, column=0, sticky="e", padx=4, pady=3)
        self.e_key = ttk.Entry(f, textvariable=self.v_key, width=44, show="•")
        self.e_key.grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(f, text="показать ключ", variable=self.v_show,
                        command=lambda: self.e_key.config(show="" if self.v_show.get() else "•")).grid(
            row=3, column=1, sticky="w")
        ttk.Label(f, text="Проверять, сек:").grid(row=4, column=0, sticky="e", padx=4, pady=3)
        ttk.Spinbox(f, from_=10, to=3600, increment=10, textvariable=self.v_int, width=8).grid(
            row=4, column=1, sticky="w")
        ttk.Label(f, text="Новая смерть уходит сразу; интервал нужен для повторов при обрыве связи.",
                  foreground="#666666").grid(row=5, column=0, columnspan=2, sticky="w", padx=4)
        self.lbl = ttk.Label(f, text="", wraplength=420, justify="left")
        self.lbl.grid(row=6, column=0, columnspan=2, sticky="w", padx=4, pady=(8, 0))
        bf = ttk.Frame(f)
        bf.grid(row=7, column=0, columnspan=2, pady=(10, 0))
        self.btn_test = ttk.Button(bf, text="Проверить связь", command=self.test)
        self.btn_test.pack(side="left", padx=4)
        ttk.Button(bf, text="Отправить всё заново", command=self.resend).pack(side="left", padx=4)
        ttk.Button(bf, text="Сохранить", command=self.save).pack(side="left", padx=4)
        ttk.Button(bf, text="Отмена", command=self.destroy).pack(side="left", padx=4)
        ff = ttk.Frame(f)
        ff.grid(row=8, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(ff, text="Полная синхронизация (трекер — главный)…", command=self.full_sync).pack()
        ttk.Label(ff, text="Выгрузит всё и удалит на сервере то, чего нет в трекере.", foreground="#666666").pack()
        self.transient(parent)
        self.wait_visibility()
        self.grab_set()

    def _values(self, check=True):
        url, key = self.v_url.get().strip().rstrip("/"), self.v_key.get().strip()
        try:
            interval = int(float(self.v_int.get().replace(",", ".")))
        except ValueError:
            interval = 60
        interval = min(max(interval, 10), 3600)
        if check:
            if not re.match(r"^https?://[^/\s]+", url, re.I):
                self.lbl.config(text="Адрес должен начинаться с http:// или https://", foreground="#b00000")
                return None
            if not key:
                self.lbl.config(text="Введите ключ (токен из RB_INGEST_KEYS на сервере).", foreground="#b00000")
                return None
        return url, key, interval

    def test(self):
        v = self._values()
        if v is None:
            return
        url, key, _ = v
        self.lbl.config(text="Проверяю…", foreground="#444444")
        self.btn_test.state(["disabled"])
        out = []

        def work():
            try:
                sync_post(url, key, {}, timeout=10)   # пустая пачка: проверяет адрес и ключ, ничего не меняя
                out.append(("ok", "Связь есть, ключ принят."))
            except SyncError as e:
                out.append(("err", f"Не вышло: {e}"))

        threading.Thread(target=work, daemon=True).start()

        def check():
            if not self.winfo_exists():
                return
            if not out:
                self.after(150, check)
                return
            kind, text = out[0]
            self.lbl.config(text=text, foreground="#1a7a1a" if kind == "ok" else "#b00000")
            self.btn_test.state(["!disabled"])
        check()

    def resend(self):
        if not messagebox.askyesno(APP_NAME, "Отправить на сервер всю историю заново?\n"
                                   "Повторы сервер отсеет сам, это безопасно.", parent=self):
            return
        self.app.db.reset_sync()
        self.app.syncer.kick()
        self.lbl.config(text="Вся история поставлена в очередь на отправку.", foreground="#1a7a1a")

    def full_sync(self):
        if not self.v_on.get():
            messagebox.showinfo(APP_NAME, "Сначала включите отправку на сервер.", parent=self)
            return
        v = self._values()
        if v is None:
            return
        nb, nk = self.app.db.counts()
        warn = ("В трекере НЕТ ни одной смерти — на сервере будут удалены ВСЕ смерти этого ключа!\n\n"
                if nk == 0 else "")
        if not messagebox.askyesno(
                APP_NAME, f"{warn}Сервер станет точной копией трекера.\n\nВ трекере: боссов {nb}, смертей {nk}.\n"
                "Всё, чего нет в трекере (смерти этого ключа, боссы без смертей и картинки боссов, которых нет в кэше трекера), будет безвозвратно удалено на сервере.\n\n"
                "Продолжить?", icon="warning", default="no", parent=self):
            return
        if not self.save(close=False):
            return
        self.app.syncer.request_full()
        self.lbl.config(text="Полная синхронизация запущена — ход и итог видны в главном окне.", foreground="#1a7a1a")

    def save(self, close=True):
        v = self._values(check=bool(self.v_on.get()))
        if v is None:
            return False
        url, key, interval = v
        host = re.sub(r"^https?://([^/:]+).*$", r"\1", url, flags=re.I)
        if self.v_on.get() and url.lower().startswith("http://") and host not in ("localhost", "127.0.0.1", "::1"):
            if not messagebox.askyesno(APP_NAME, "Адрес без https: ключ будет передаваться по сети открытым текстом.\n"
                                       "Всё равно сохранить?", parent=self):
                return False
        self.app.store.set(sync_enabled=bool(self.v_on.get()), sync_url=url, sync_key=key, sync_interval=interval)
        self.app.syncer.kick()
        if close:
            self.destroy()
        return True


# ============================================================================
# Главное окно
# ============================================================================
def install_clipboard_hotkeys(root):
    """Ctrl+V/C/X/A при любой раскладке. Tk привязывает их к латинским keysym, поэтому с русской
    раскладкой (keysym «м», «с»…) они молчат. Определяем клавишу по аппаратному коду (V=86, C=67, X=88, A=65)."""
    actions = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"}

    def on_key(e):
        if e.keycode not in actions or e.state & 0x20000:    # 0x20000 — Alt (AltGr = Ctrl+Alt): не трогаем
            return None
        if e.keysym.lower() in ("v", "c", "x", "a"):          # латиница: Tk уже обработал сам, иначе вставит дважды
            return None
        try:
            e.widget.event_generate(actions[e.keycode])
        except tk.TclError:
            pass
        return "break"

    root.bind_all("<Control-KeyPress>", on_key)
    return on_key


STATE_COLORS = {"TARGET": "#1a9a1a", "EMPTY": "#d98200", "NO_TARGET": "#888888"}


class App:
    def __init__(self, cfg_path):
        self.store = ConfigStore(cfg_path)
        cfg = self.store.get()
        dbp = cfg["db_path"]
        if not os.path.isabs(dbp):
            dbp = os.path.join(APP_DIR, dbp)
        self.db = Db(dbp)
        self.monitor = Monitor(self.store, self.db)
        self.syncer = Syncer(self.store, self.db)

        self.root = tk.Tk()
        install_clipboard_hotkeys(self.root)
        self.root.title(f"{APP_NAME} — {cfg['window_label']}")
        self.root.geometry("1080x860")
        self.vars = {}
        self.was_open = {}
        self.first_refresh = True
        self.debug_win = None
        self.pick_left = 0
        self.tick_n = 0
        self.closed_warned = False

        self.build_ui()
        if self.store.load_error:
            messagebox.showwarning(APP_NAME, f"Не удалось прочитать конфиг, взяты значения по умолчанию:\n{self.store.load_error}")

        # восстановить окно, если оно ещё живо и заголовок совпадает
        h = cfg.get("hwnd") or 0
        try:
            if h and win32gui.IsWindow(h) and win32gui.GetWindowText(h) == cfg.get("window_title"):
                self.monitor.set_hwnd(h)
        except Exception:
            pass

        self.monitor.start()
        self.syncer.start()
        self.refresh_bosses()
        if not self.db.bosses():
            self.say("Список боссов пуст — добавьте босса кнопкой «Добавить».")
        self.poll()
        self.tick()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- построение интерфейса ----------
    def build_ui(self):
        cfg = self.store.get()
        r = self.root
        pad = dict(padx=8, pady=4)

        st = ttk.LabelFrame(r, text="Состояние")
        st.pack(fill="x", **pad)
        row = ttk.Frame(st)
        row.pack(fill="x")
        self.lbl_hp = ttk.Label(row, text="—", font=("Segoe UI", 44, "bold"), width=8)
        self.lbl_hp.pack(side="left", padx=10)
        self.lbl_state = ttk.Label(row, text="—", font=("Segoe UI", 24, "bold"))
        self.lbl_state.pack(side="left", padx=10)
        self.lbl_window = ttk.Label(st, text="Окно не выбрано", wraplength=1000, justify="left")
        self.lbl_window.pack(anchor="w", padx=10)
        self.lbl_capture = ttk.Label(st, text="Захват: —")
        self.lbl_capture.pack(anchor="w", padx=10)
        self.lbl_sync = ttk.Label(st, text="Синхронизация выключена", foreground="#888888")
        self.lbl_sync.pack(anchor="w", padx=10)
        self.lbl_msg = ttk.Label(st, text="", wraplength=1000, justify="left", foreground="#0050a0")
        self.lbl_msg.pack(anchor="w", padx=10, pady=(2, 6))

        bt = ttk.LabelFrame(r, text="Настройка")
        bt.pack(fill="x", **pad)
        b1 = ttk.Frame(bt)
        b1.pack(fill="x", pady=3)
        ttk.Button(b1, text="Выбрать окно", command=self.pick_window).pack(side="left", padx=4)
        ttk.Button(b1, text="Выбрать полоску HP", command=self.pick_hp_rect).pack(side="left", padx=4)
        ttk.Button(b1, text="Выбрать область имени", command=self.pick_name_rect).pack(side="left", padx=4)
        ttk.Button(b1, text="Запомнить имя как образец", command=self.enroll_name).pack(side="left", padx=4)
        ttk.Button(b1, text="Сервер…", command=self.open_sync).pack(side="left", padx=(16, 4))

        b2 = ttk.Frame(bt)
        b2.pack(fill="x", pady=3)
        ttk.Label(b2, text="Слежу за:").pack(side="left", padx=(4, 2))
        self.v_boss = tk.StringVar()
        self.cb_boss = ttk.Combobox(b2, textvariable=self.v_boss, state="readonly", width=32)
        self.cb_boss.pack(side="left", padx=4)
        self.cb_boss.bind("<<ComboboxSelected>>", self.on_boss_selected)
        self.v_detect = tk.IntVar(value=int(cfg["detect_name"]))
        ttk.Checkbutton(b2, text="Определять босса по имени", variable=self.v_detect, command=self.on_detect_toggle).pack(side="left", padx=10)
        self.v_restore = tk.IntVar(value=int(cfg["restore_minimized"]))
        ttk.Checkbutton(b2, text="Разворачивать свёрнутое окно", variable=self.v_restore, command=self.apply_settings).pack(side="left", padx=6)
        self.v_sound = tk.IntVar(value=int(cfg["sound"]))
        ttk.Checkbutton(b2, text="Звук", variable=self.v_sound, command=self.apply_settings).pack(side="left", padx=6)
        self.v_debug = tk.IntVar(value=int(cfg["debug"]))
        ttk.Checkbutton(b2, text="Режим отладки", variable=self.v_debug, command=self.on_debug_toggle).pack(side="left", padx=6)

        b3 = ttk.Frame(bt)
        b3.pack(fill="x", pady=3)
        ttk.Label(b3, text="Метка окна:").pack(side="left", padx=(4, 2))
        self.v_label = tk.StringVar(value=cfg["window_label"])
        e = ttk.Entry(b3, textvariable=self.v_label, width=14)
        e.pack(side="left")
        e.bind("<FocusOut>", lambda ev: self.apply_settings())
        e.bind("<Return>", lambda ev: self.apply_settings())
        ttk.Label(b3, text="Захват:").pack(side="left", padx=(10, 2))
        self.v_cap = tk.StringVar(value=cfg["capture_mode"])
        cb = ttk.Combobox(b3, textvariable=self.v_cap, values=["auto", "wgc", "printwindow", "mss"], width=11, state="readonly")
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda ev: self.apply_settings())

        b4 = ttk.Frame(bt)
        b4.pack(fill="x", pady=3)
        specs = [("Допуск цвета", "rgb_tol", 5, 120, 1, int), ("Порог HP, %", "low_hp_pct", 0.5, 50, 0.5, float),
                 ("Держать, сек", "hold_sec", 0.2, 30, 0.5, float), ("Опрос, Гц", "poll_hz", 1, 15, 1, float),
                 ("Сглаживание, кадров", "smooth_n", 1, 9, 1, int), ("Кулдаун, мин", "cooldown_min", 0, 600, 1, float),
                 ("Быстрое убийство, % HP", "fast_kill_pct", 0, 50, 1, float)]
        for label, key, lo, hi, inc, typ in specs:
            ttk.Label(b4, text=label).pack(side="left", padx=(6, 2))
            var = tk.StringVar(value=str(cfg[key]))
            sp = ttk.Spinbox(b4, from_=lo, to=hi, increment=inc, textvariable=var, width=6, command=self.apply_settings)
            sp.pack(side="left")
            sp.bind("<Return>", lambda ev: self.apply_settings())
            sp.bind("<FocusOut>", lambda ev: self.apply_settings())
            self.vars[key] = (var, typ, lo, hi)

        pw = ttk.PanedWindow(r, orient="vertical")
        pw.pack(fill="both", expand=True, **pad)

        # таблица боссов
        fb = ttk.LabelFrame(pw, text="Боссы")
        pw.add(fb, weight=3)
        cols = ("name", "l2c", "last", "from", "to", "status")
        ttk.Style().configure("Boss.Treeview", rowheight=36)   # место под иконку босса
        self.tv_boss = ttk.Treeview(fb, columns=cols, show="tree headings", height=8, selectmode="browse",
                                    style="Boss.Treeview")
        self.tv_boss.heading("#0", text="")
        self.tv_boss.column("#0", width=48, stretch=False, anchor="center")
        for c, t, w in zip(cols, ["Босс", "ID L2Central", "Последняя смерть", "Респ с", "Респ по", "Статус"],
                           [200, 90, 150, 110, 110, 300]):
            self.tv_boss.heading(c, text=t)
            self.tv_boss.column(c, width=w, anchor="w")
        self.boss_icons = {}     # iid -> PhotoImage (ссылки нужны, иначе tkinter их выбросит)
        self.l2c_pending = set()   # (game, id), которые уже качаются или не удались в этом сеансе
        self.l2c_pending_rename_fail = set()
        self.tv_boss.tag_configure("open", background="#bff0bf")
        self.tv_boss.tag_configure("passed", background="#ffd9a8")
        self.tv_boss.tag_configure("inactive", foreground="#888888")
        self.tv_boss.configure(height=5)
        self.tv_boss.bind("<<TreeviewSelect>>", lambda ev: self.refresh_history())
        bb = ttk.Frame(fb)
        bb.pack(side="bottom", fill="x", pady=(0, 4))   # кнопки первыми: таблица уступает им место
        self.tv_boss.pack(side="top", fill="both", expand=True, padx=4, pady=4)
        ttk.Button(bb, text="Добавить", command=self.add_boss).pack(side="left", padx=4)
        ttk.Button(bb, text="Изменить", command=self.edit_boss).pack(side="left", padx=4)
        ttk.Button(bb, text="Удалить", command=self.del_boss).pack(side="left", padx=4)
        ttk.Separator(bb, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Label(bb, text="Время (ЧЧ:ММ или ДД.ММ ЧЧ:ММ; пусто — сейчас):").pack(side="left")
        self.v_manual = tk.StringVar()
        ttk.Entry(bb, textvariable=self.v_manual, width=16).pack(side="left", padx=4)
        ttk.Button(bb, text="Отметить смерть вручную", command=self.manual_kill).pack(side="left", padx=4)

        # история
        fh = ttk.LabelFrame(pw, text="История смертей выбранного босса")
        pw.add(fh, weight=2)
        hc = ("time", "window", "source", "note")
        self.tv_hist = ttk.Treeview(fh, columns=hc, show="headings", height=6, selectmode="browse")
        for c, t, w in zip(hc, ["Время", "Окно", "Источник", "Заметка"], [170, 120, 90, 380]):
            self.tv_hist.heading(c, text=t)
            self.tv_hist.column(c, width=w, anchor="w")
        self.tv_hist.bind("<Double-1>", lambda ev: self.edit_kill())
        hb = ttk.Frame(fh)
        hb.pack(side="bottom", fill="x", pady=(0, 4))
        self.tv_hist.pack(side="top", fill="both", expand=True, padx=4, pady=4)
        ttk.Button(hb, text="Изменить запись", command=self.edit_kill).pack(side="left", padx=4)
        ttk.Button(hb, text="Удалить запись", command=self.del_kill).pack(side="left", padx=4)
        ttk.Button(hb, text="Экспорт в CSV", command=self.export_csv).pack(side="left", padx=4)

    # ---------- утилиты ----------
    def cfg(self):
        return self.store.get()

    def say(self, text):
        self.monitor.say(text)

    def apply_settings(self):
        vals = {}
        for key, (var, typ, lo, hi) in self.vars.items():
            try:
                v = typ(str(var.get()).replace(",", "."))
                vals[key] = min(max(v, lo), hi)
            except ValueError:
                pass
        vals["window_label"] = self.v_label.get().strip() or "window"
        vals["capture_mode"] = self.v_cap.get()
        vals["sound"] = bool(self.v_sound.get())
        vals["restore_minimized"] = bool(self.v_restore.get())
        self.store.set(**vals)
        self.root.title(f"{APP_NAME} — {vals['window_label']}")

    def on_close(self):
        self.apply_settings()
        self.monitor.stop()
        self.syncer.stop()
        self.root.destroy()

    def open_sync(self):
        SyncDialog(self.root, self)

    # ---------- выбор окна ----------
    def pick_window(self):
        self.pick_left = 3
        self._pick_tick()

    def _pick_tick(self):
        if self.pick_left > 0:
            self.say(f"Кликните в нужное окно игры. Запоминаю через {self.pick_left}…")
            self.pick_left -= 1
            self.root.after(1000, self._pick_tick)
            return
        h = win32gui.GetForegroundWindow()
        try:
            own = int(self.root.frame(), 16)
        except Exception:
            own = 0
        title = win32gui.GetWindowText(h) if h else ""
        if not h or h == own or title.startswith(APP_NAME):
            self.say("Активным оказалось окно самой программы — повторите и кликните в окно игры.")
            return
        self.store.set(hwnd=h, window_title=title)
        self.monitor.set_hwnd(h)
        self.closed_warned = False
        self.say(f"Выбрано окно «{title}», HWND={h}.")

    # ---------- настройка полоски ----------
    def _need_frame(self):
        f = self.monitor.get_frame()
        if f is None:
            messagebox.showinfo(APP_NAME, "Нет картинки окна. Сначала выберите окно (и не сворачивайте его).")
        return f

    def pick_hp_rect(self):
        if not PROFILE:
            messagebox.showerror(APP_NAME, "Не найден bar_profile.json. Выполните: python tools/build_profile.py")
            return
        frame = self._need_frame()
        if frame is None:
            return
        H, W = frame.shape[:2]
        pk = ImagePicker(self.root, frame, "rect", "Выбор полоски HP",
                         "Обведите полоску HP в окне цели: по горизонтали — от левого до правого края полоски, "
                         "по высоте можно с небольшим запасом (строки полоски программа найдёт сама). "
                         "Цель может быть в таргете с любым HP. Затем OK.")
        self.root.wait_window(pk)
        if not pk.result:
            return
        x0, y0, x1, y1 = pk.result
        K = len(PROFILE["fill"])
        if x1 - x0 + 1 < MIN_BAR_W or y1 - y0 + 1 < K:
            messagebox.showerror(APP_NAME, f"Область слишком мала (нужно не меньше {MIN_BAR_W}×{K} px). Выберите ещё раз.")
            return
        rect = [x0 / W, y0 / H, (x1 + 1) / W, (y1 + 1) / H]
        self.store.set(hp_rect=rect)
        r = read_bar(frame, self.cfg())
        pct = "—" if r["pct"] is None else f"{r['pct']:.1f}%"
        self.say(f"Полоска выбрана (калибровка не нужна). Сейчас: {r['state']} {pct}.")

    def pick_name_rect(self):
        frame = self._need_frame()
        if frame is None:
            return
        H, W = frame.shape[:2]
        pk = ImagePicker(self.root, frame, "rect", "Область имени цели",
                         "Обведите имя цели (текст над/рядом с полоской HP), затем OK.")
        self.root.wait_window(pk)
        if not pk.result:
            return
        x0, y0, x1, y1 = pk.result
        self.store.set(name_rect=[x0 / W, y0 / H, (x1 + 1) / W, (y1 + 1) / H])
        self.say("Область имени сохранена.")

    # ---------- флажки ----------
    def on_detect_toggle(self):
        if self.v_detect.get():
            cfg = self.cfg()
            if not cfg["name_rect"]:
                messagebox.showinfo(APP_NAME, "Нажмите «Выбрать область имени» (обведите имя цели), затем возьмите босса "
                                    "в таргет и нажмите «Запомнить имя как образец».")
            elif self.monitor.templates.count() == 0 and not setup_tesseract(cfg["tesseract_cmd"]):
                messagebox.showinfo(APP_NAME, "Образцов имён пока нет. Возьмите босса в таргет, выберите его в таблице "
                                    "и нажмите «Запомнить имя как образец».")
        self.store.set(detect_name=bool(self.v_detect.get()))

    def enroll_name(self):
        cfg = self.cfg()
        if not cfg["name_rect"]:
            messagebox.showinfo(APP_NAME, "Сначала выберите область имени.")
            return
        bid = self.selected_boss_id()
        b = self.db.boss(bid) if bid is not None else None
        if not b:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице (или в списке «Слежу за»), чьё имя сейчас в таргете.")
            return
        frame = self._need_frame()
        if frame is None:
            return
        H, W = frame.shape[:2]
        x0, y0, x1, y1 = rect_to_px(cfg["name_rect"], W, H)
        if self.monitor.templates.add(b["id"], frame[y0:y1, x0:x1].copy()):
            n = self.monitor.templates.count(b["id"])
            self.say(f"Образец имени сохранён для «{b['name']}» (образцов: {n}). Папка names/.")
        else:
            messagebox.showerror(APP_NAME, "В области имени не найден текст. Возьмите цель в таргет и проверьте область.")

    def on_debug_toggle(self):
        on = bool(self.v_debug.get())
        self.store.set(debug=on)
        if on and self.debug_win is None:
            w = tk.Toplevel(self.root)
            w.title("Отладка")
            w.protocol("WM_DELETE_WINDOW", lambda: (self.v_debug.set(0), self.on_debug_toggle()))
            self.dbg_canvas = tk.Label(w)
            self.dbg_canvas.pack(padx=6, pady=6)
            self.dbg_prep = tk.Label(w)
            self.dbg_prep.pack(padx=6, pady=2)
            self.dbg_text = ttk.Label(w, justify="left", font=("Consolas", 10))
            self.dbg_text.pack(anchor="w", padx=6, pady=(0, 6))
            self.debug_win = w
        elif not on and self.debug_win is not None:
            self.debug_win.destroy()
            self.debug_win = None

    def on_boss_selected(self, ev=None):
        name = self.v_boss.get()
        for b in self.db.bosses(active_only=True):
            if b["name"] == name:
                self.store.set(boss_id=b["id"])
                return

    # ---------- опрос потока слежения ----------
    def poll(self):
        s = self.monitor.get_snapshot()
        status = s["status"]
        if status == "running" and s["state"]:
            self.lbl_state.config(text=s["state"], foreground=STATE_COLORS.get(s["state"], "black"))
            self.lbl_hp.config(text="—" if s["pct"] is None else f"{s['pct']:.1f}%")
        else:
            txt = {"nowin": "ОКНО НЕ ВЫБРАНО", "closed": "ОКНО ЗАКРЫТО", "minimized": "ОКНО СВЁРНУТО (жду)",
                   "error": "ОШИБКА"}.get(status, "—")
            self.lbl_state.config(text=txt, foreground="#888888")
            self.lbl_hp.config(text="—")
        w = s["win"]
        if w and status in ("running", "minimized"):
            l, t, r, b = w["wrect"]
            cx, cy, cw, ch = w["client"]
            self.lbl_window.config(text=f"Окно: «{w['title']}»  HWND={w['hwnd']}  позиция {l},{t}  "
                                        f"клиентская область {cw}×{ch} @ {cx},{cy}")
        elif status == "closed":
            self.lbl_window.config(text="Окно закрыто — выберите окно заново.")
        elif status == "nowin":
            self.lbl_window.config(text="Окно не выбрано")
        self.lbl_capture.config(text=f"Захват: {s['method']}")
        self.lbl_msg.config(text=s["message"])
        kind, text = self.syncer.get_status()
        self.lbl_sync.config(text=text, foreground={"ok": "#1a7a1a", "err": "#b00000"}.get(kind, "#888888"))

        try:
            while True:
                ev = self.monitor.events.get_nowait()
                if ev[0] == "death":
                    if self.cfg()["sound"]:
                        play("death")
                    self.refresh_bosses()
                    self.refresh_history()
                    self.syncer.kick()
                elif ev[0] == "closed" and not self.closed_warned:
                    self.closed_warned = True
                    self.say("Окно закрыто. Слежение остановлено — выберите окно заново.")
                    messagebox.showwarning(APP_NAME, "Окно клиента закрыто. Слежение остановлено.\n"
                                           "Нажмите «Выбрать окно» и выберите окно заново.")
        except queue.Empty:
            pass

        if self.debug_win is not None and s.get("debug"):
            self.update_debug(s["debug"])
        self.root.after(200, self.poll)

    def update_debug(self, d):
        crop = d["crop"]
        im = Image.fromarray(crop)
        scale = max(1, min(8, 700 // max(1, im.width)))
        im = im.resize((im.width * scale, max(im.height * scale, 24)), Image.NEAREST)
        dr = ImageDraw.Draw(im)
        x = d["edge"] * scale
        dr.line([(x, 0), (x, im.height)], fill=(255, 0, 0), width=2)
        self._dbg_photo = ImageTk.PhotoImage(im)
        self.dbg_canvas.config(image=self._dbg_photo)
        o = d["ocr"]
        if o.get("prep") is not None:
            self._dbg_prep = ImageTk.PhotoImage(o["prep"])
            self.dbg_prep.config(image=self._dbg_prep)
        f = lambda v: "—" if v is None else f"{v:.2f}"
        self.dbg_text.config(text=(
            f"сырой кадр : {d['raw_state']}  {('—' if d['raw_pct'] is None else '%.1f%%' % d['raw_pct'])}\n"
            f"край HP    : {d['edge']} / {d['w']} px (красная линия)\n"
            f"пустая часть: совпадение с эталоном {f(d['track'])}\n"
            f"имя        : «{o['text']}»  -> "
            f"{self.boss_name(o['boss']) if o['boss'] else 'нет совпадения'} ({o['ratio']:.2f})"))

    def boss_name(self, bid):
        b = self.db.boss(bid)
        return b["name"] if b else f"#{bid}"

    # ---------- таблица боссов ----------
    def tick(self):
        self.tick_n += 1
        try:
            self.refresh_bosses()
            if self.tick_n % 5 == 0:
                self.refresh_history()
        except Exception:
            traceback.print_exc()
        self.root.after(1000, self.tick)

    def l2c_sync(self, b, game):
        """Для босса с id l2central: имя и иконка из кэша; если кэша нет — качает в фоне.
        -> (имя, PhotoImage | None)."""
        name, icon = b["name"], None
        key = (game, b["l2c_id"])
        c = l2c_cached(*key)
        if c is None:
            if key not in self.l2c_pending:
                self.l2c_pending.add(key)

                def work():
                    try:
                        l2c_fetch(*key)
                    except Exception as e:
                        print(f"l2central {key}: {e}", file=sys.stderr)
                threading.Thread(target=work, daemon=True).start()
            return name, None
        if c[0] != name and key not in self.l2c_pending_rename_fail:
            if self.db.rename_boss(b["id"], c[0]):
                name = c[0]
            else:
                self.l2c_pending_rename_fail.add(key)   # такое имя уже занято другим боссом
        if c[1]:
            ic = self.boss_icons.get(str(b["id"]))
            if ic is None or ic[0] != c[1]:
                ph = l2c_thumb(c[1], 32)
                ic = self.boss_icons[str(b["id"])] = (c[1], ph)
            icon = ic[1]
        return name, icon

    def refresh_bosses(self):
        bosses = self.db.bosses()
        last = self.db.last_kills()
        now = datetime.now(timezone.utc)
        cfg = self.cfg()

        # выпадающий список
        active = [b for b in bosses if b["is_active"]]
        names = [b["name"] for b in active]
        if tuple(self.cb_boss["values"]) != tuple(names):
            self.cb_boss["values"] = names
        cur = next((b for b in bosses if b["id"] == cfg["boss_id"]), None)
        self.v_boss.set(cur["name"] if cur else "")

        present = set()
        for b in bosses:
            iid = str(b["id"])
            present.add(iid)
            k = last.get(b["id"])
            tags = []
            if not b["is_active"]:
                tags.append("inactive")
            last_s, from_s, to_s, status = "—", "—", "—", "нет данных"
            is_open = False
            if k:
                killed = parse_iso(k["killed_at"])
                last_s = local_str(killed)
                rmin, rmax = b["respawn_min_hours"], b["respawn_max_hours"]
                if rmin is None and rmax is None and k["respawn_from"]:
                    t_from, t_to = parse_iso(k["respawn_from"]), parse_iso(k["respawn_to"] or k["respawn_from"])
                elif rmin is None and rmax is None:
                    t_from = t_to = None
                else:
                    rmin = rmin if rmin is not None else rmax
                    rmax = rmax if rmax is not None else rmin
                    t_from, t_to = killed + timedelta(hours=rmin), killed + timedelta(hours=rmax)
                if t_from is None:
                    status = "респаун не задан"
                else:
                    from_s, to_s = local_str(t_from, "%d.%m %H:%M"), local_str(t_to, "%d.%m %H:%M")
                    if now < t_from:
                        status = f"откроется через {fmt_td((t_from - now).total_seconds())}"
                    elif now <= t_to:
                        status = f"ОКНО ОТКРЫТО, закроется через {fmt_td((t_to - now).total_seconds())}"
                        tags.append("open")
                        is_open = True
                    else:
                        status = f"окно прошло {fmt_td((now - t_to).total_seconds())} назад"
                        tags.append("passed")
            bname, icon = (self.l2c_sync(b, cfg["l2c_game"]) if b["l2c_id"] else (b["name"], None))
            vals = (bname + ("" if b["is_active"] else " (неактивен)"), b["l2c_id"] or "", last_s, from_s, to_s, status)
            kw = dict(values=vals, tags=tags, image=icon or "")
            if self.tv_boss.exists(iid):
                self.tv_boss.item(iid, **kw)
            else:
                self.tv_boss.insert("", "end", iid=iid, **kw)
            if is_open and not self.was_open.get(b["id"], False) and not self.first_refresh and cfg["sound"]:
                play("respawn")
            self.was_open[b["id"]] = is_open
        for iid in self.tv_boss.get_children():
            if iid not in present:
                self.tv_boss.delete(iid)
        self.first_refresh = False

    def selected_boss_id(self):
        sel = self.tv_boss.selection()
        if sel:
            return int(sel[0])
        return self.cfg()["boss_id"]

    def refresh_history(self):
        bid = self.selected_boss_id()
        keep = self.tv_hist.selection()
        for i in self.tv_hist.get_children():
            self.tv_hist.delete(i)
        if bid is None:
            return
        for k in self.db.kills(bid):
            self.tv_hist.insert("", "end", iid=str(k["id"]), values=(
                local_str(parse_iso(k["killed_at"])), k["window_label"] or "",
                "авто" if k["source"] == "auto" else "вручную", k["note"] or ""))
        for i in keep:
            if self.tv_hist.exists(i):
                self.tv_hist.selection_set(i)

    # ---------- действия с боссами / смертями ----------
    def add_boss(self):
        dlg = BossDialog(self.root, game=self.cfg()["l2c_game"])
        self.root.wait_window(dlg)
        if dlg.result:
            try:
                self.db.save_boss(None, *dlg.result)
            except sqlite3.IntegrityError:
                messagebox.showerror(APP_NAME, "Босс с таким названием уже есть.")
                return
            self.refresh_bosses()

    def edit_boss(self):
        sel = self.tv_boss.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице.")
            return
        bid = int(sel[0])
        dlg = BossDialog(self.root, self.db.boss(bid), game=self.cfg()["l2c_game"])
        self.root.wait_window(dlg)
        if dlg.result:
            try:
                self.db.save_boss(bid, *dlg.result)
            except sqlite3.IntegrityError:
                messagebox.showerror(APP_NAME, "Босс с таким названием уже есть.")
                return
            self.refresh_bosses()

    def del_boss(self):
        sel = self.tv_boss.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице.")
            return
        bid = int(sel[0])
        b = self.db.boss(bid)
        n = self.db.kill_count(bid)
        if not messagebox.askyesno(APP_NAME, f"Удалить босса «{b['name']}»"
                                   + (f" и всю его историю ({n} записей)" if n else "") + "?\nЭто необратимо."):
            return
        self.db.delete_boss(bid)
        self.syncer.kick()
        if self.cfg()["boss_id"] == bid:
            self.store.set(boss_id=None)
        self.refresh_bosses()
        self.refresh_history()

    def manual_kill(self):
        bid = self.selected_boss_id()
        if bid is None:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице (или в списке «Слежу за»).")
            return
        try:
            when = parse_manual_time(self.v_manual.get())
        except ValueError as e:
            messagebox.showerror(APP_NAME, str(e))
            return
        b = self.db.boss(bid)
        near = self.db.near_kill(bid, when, float(self.cfg()["cooldown_min"]))
        if near and not messagebox.askyesno(APP_NAME, f"У «{b['name']}» уже есть смерть в {local_str(near)} "
                                            "(в пределах кулдауна). Всё равно добавить?"):
            return
        ok, res = self.db.add_kill(bid, when, self.cfg()["window_label"], None, "manual", None, 0)
        if ok:
            self.say(f"Смерть вручную: {b['name']}, {local_str(when)}.")
            if self.cfg()["sound"]:
                play("death")
            self.v_manual.set("")
            self.syncer.kick()
        else:
            messagebox.showerror(APP_NAME, str(res))
        self.refresh_bosses()
        self.refresh_history()

    def edit_kill(self):
        sel = self.tv_hist.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Выберите запись в истории.")
            return
        kill = self.db.kill(int(sel[0]))
        if kill is None:
            messagebox.showerror(APP_NAME, "Запись уже удалена.")
            self.refresh_history()
            return
        dlg = KillDialog(self.root, kill, self.db.bosses())
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        ok, res = self.db.update_kill(kill["id"], *dlg.result)
        if not ok:
            messagebox.showerror(APP_NAME, res)
        else:
            self.say(f"Запись изменена: {local_str(dlg.result[1])}.")
            self.syncer.kick()
        self.refresh_bosses()
        self.refresh_history()

    def del_kill(self):
        sel = self.tv_hist.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Выберите запись в истории.")
            return
        vals = self.tv_hist.item(sel[0], "values")
        if messagebox.askyesno(APP_NAME, f"Удалить запись от {vals[0]}?"):
            self.db.delete_kill(int(sel[0]))
            self.syncer.kick()
            self.refresh_bosses()
            self.refresh_history()

    def export_csv(self):
        bid = self.selected_boss_id()
        if bid is None:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице.")
            return
        b = self.db.boss(bid)
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=f"history_{b['name']}.csv".replace(" ", "_"))
        if not path:
            return
        try:
            # utf-8-sig = UTF-8 с BOM; разделитель «;» — чтобы Excel (RU) разбил на столбцы
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["id", "boss", "killed_at_local", "killed_at_iso", "window_label", "last_hp_pct",
                            "source", "respawn_from", "respawn_to", "note"])
                for k in self.db.kills(bid):
                    w.writerow([k["id"], b["name"], local_str(parse_iso(k["killed_at"])), k["killed_at"],
                                k["window_label"], k["last_hp_pct"], k["source"], k["respawn_from"],
                                k["respawn_to"], k["note"]])
            self.say(f"История экспортирована: {path}")
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Не удалось сохранить файл:\n{e}")

    def run(self):
        self.root.mainloop()


def selftest():
    """python rb_tracker.py --selftest  /  RBTracker.exe --selftest: проверка захвата без игры -> selftest.txt рядом."""
    out = []
    try:
        root = tk.Tk()
        root.geometry("300x200+50+50")
        root.configure(bg="#c80000")
        for _ in range(20):
            root.update()
            time.sleep(0.02)
        hwnd = win32gui.GetParent(root.winfo_id()) or root.winfo_id()
        res = {}

        def work():
            try:
                cap = Capturer()
                f, method, _, _ = cap.grab(hwnd, "auto")
                res["r"] = (method, f.shape, f.mean(axis=(0, 1)).round().tolist())
                cap.close()
            except Exception as e:
                res["r"] = f"ошибка: {e}"
        th = threading.Thread(target=work)
        th.start()
        while th.is_alive():
            root.update()
            time.sleep(0.02)
        out.append(f"capture: {res.get('r')}")
        out.append(f"borderless access: {_borderless['status']} (4 = разрешено)")
        out.append(f"bar_profile: {'загружен' if PROFILE else 'НЕ НАЙДЕН'}")
        out.append(f"WindowsCapture: {'есть' if WindowsCapture else 'НЕТ'}; pytesseract: {'есть' if pytesseract else 'нет'}")
        root.destroy()
    except Exception:
        out.append(traceback.format_exc())
    with open(os.path.join(APP_DIR, "selftest.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def main():
    if len(sys.argv) >= 5 and sys.argv[1] == "--l2c-browser":
        return l2c_browser_main(sys.argv[2], sys.argv[3], sys.argv[4])
    if "--selftest" in sys.argv:
        return selftest()
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(APP_DIR, "config.json")
    App(os.path.abspath(cfg_path)).run()


if __name__ == "__main__":
    main()
