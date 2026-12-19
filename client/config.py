import os
import json
import threading
import traceback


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
    "detect_name": False,
    "name_match_min": 0.75,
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
                self.data.pop("name_rect", None)
                self.data.pop("tesseract_cmd", None)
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
