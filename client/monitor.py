import time
import threading
import queue
import traceback
from datetime import datetime
import win32gui
import win32con
import winsound

from .capture import Capturer
from .dates import local_str
from .hp import DeathDetector, PROFILE, Smoother, read_bar
from .ocr import best_match, create_ocr, ocr_name, target_name_crop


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
        self.ocr_engine = None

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
        try:
            self._loop(cap)
        finally:
            try:
                self._release_capture(cap)
            finally:
                if self.ocr_engine is not None:
                    self.ocr_engine.End()

    def _release_capture(self, cap):
        with self.lock:
            self.last_frame = None
            self.snap.update(debug=None, win=None)
        cap.close()

    def _loop(self, cap):
        while not self.stop_evt.is_set():
            t0 = time.monotonic()
            cfg = self.store.get()
            period = 1.0 / max(0.5, min(30.0, float(cfg["poll_hz"])))
            cap.interval_ms = round(period * 1000)
            with self.lock:
                hwnd, reset = self.hwnd, self.need_reset
                self.need_reset = False
            if reset:
                self.det.reset()
                self.sm.clear()
                self.last_ocr = 0.0
                self.ocr = dict(text="", boss=None, ratio=0.0, ts=0.0)
            try:
                self.step(cap, cfg, hwnd)
            except Exception as e:
                traceback.print_exc()
                self._snap(status="error")
                self.say(f"Ошибка захвата/анализа: {e}")
                self.det.reset()
                self.sm.clear()
            self.stop_evt.wait(max(0.01, period - (time.monotonic() - t0)))

    def step(self, cap, cfg, hwnd):
        if not hwnd:
            if cap.wgc is not None or cap.sct is not None or self.last_frame is not None:
                self._release_capture(cap)
            self._snap(status="nowin", state=None, pct=None, win=None, debug=None)
            return
        if not win32gui.IsWindow(hwnd):
            with self.lock:
                if self.hwnd != hwnd:
                    return
                self.hwnd = 0
            self._release_capture(cap)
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
            self.say("Кадр слишком мал для поиска HP." if PROFILE else
                     "Не найден bar_profile.json (python tools/build_profile.py).")
            return

        state, pct = self.sm.push(res["state"], res["pct"], cfg["smooth_n"])

        # Сохраняем последнее имя до обработки смерти, следующую цель читаем сразу.
        if not cfg["detect_name"]:
            self.ocr = dict(text="", boss=None, ratio=0.0, ts=0.0)
            self.last_ocr = 0.0
        elif res["state"] != "TARGET":
            self.last_ocr = 0.0
        elif time.monotonic() - self.last_ocr >= 1.0:
            self.last_ocr = time.monotonic()
            try:
                crop = target_name_crop(frame, cfg, res)
                if crop is None:
                    raise ValueError("Над полоской HP недостаточно места для имени.")
                if self.ocr_engine is None:
                    self.ocr_engine = create_ocr()
                text, prep = ocr_name(crop, self.ocr_engine)
                match = best_match(text, self.db.bosses(active_only=True), float(cfg["name_match_min"]))
                boss, ratio = match or (None, 0.0)
                self.ocr = dict(text=text, boss=boss, ratio=ratio, ts=time.time(), prep=prep)
            except Exception as e:
                traceback.print_exc()
                self.say(f"Ошибка распознавания имени: {e}")
                self.ocr = dict(text=f"ошибка: {e}", boss=None, ratio=0.0, ts=time.time())

        dbg = None
        if cfg["debug"]:
            dbg = dict(crop=res["crop"].copy(), edge=res["edge"], w=res["w"], raw_state=res["state"],
                       raw_pct=res["pct"], track=res["track_score"], ocr=dict(self.ocr))
        name = None
        if cfg["detect_name"] and res["state"] == "TARGET":
            name = self.ocr["text"] or "не распознано"
        self._snap(state=state, pct=pct, debug=dbg, ocr=name)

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
        if not cfg["detect_name"]:
            return
        o = self.ocr
        if o["boss"] is None or time.time() - o["ts"] > 120:
            self.say(f"Имя цели не совпало ни с одним боссом (распознано: «{o['text']}») — смерть не записана.")
            return
        boss_id = o["boss"]
        b = self.db.boss(boss_id)
        if not b or not b["is_active"]:
            return
        ok, res = self.db.add_kill(boss_id, when, cfg["window_label"], round(last_pct, 2), "auto",
                                   None, float(cfg["cooldown_min"]))
        name = b["name"] if b else f"#{boss_id}"
        if ok:
            self.say(f"СМЕРТЬ записана: {name}, {local_str(when)} (HP до смерти {last_pct:.1f}%; {why}).")
            self.events.put(("death", boss_id))
        else:
            self.say(f"{name}: смерть не записана — {res}.")
