import sys
import os
import time
import threading
import queue
import sqlite3
import csv
import traceback
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageTk, ImageDraw
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import win32gui

from .capture import Capturer, WindowsCapture, _borderless
from .catalog import l2c_browser_main, l2c_cached, l2c_fetch, l2c_thumb
from .config import ConfigStore
from .database import Db
from .dates import fmt_td, local_str, parse_iso, parse_manual_time
from .dialogs import BossDialog, ImagePicker, KillDialog, SyncDialog
from .hp import DeathDetector, MIN_BAR_W, PROFILE, read_bar
from .monitor import Monitor, play
from .ocr import create_ocr
from .paths import APP_DIR, APP_NAME
from .sync import Syncer
from .theme import ERROR_COLOR, MUTED, SUCCESS, TEXT_COLOR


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


def apply_dark_theme(root):
    bg, field, panel = "#191f29", "#111720", "#293445"
    border, hover, selection = "#455269", "#384961", "#285b91"
    root.configure(background=bg)
    root.option_add("*Toplevel.background", bg)
    for option, color in (("background", field), ("foreground", TEXT_COLOR),
                          ("selectBackground", selection), ("selectForeground", "white")):
        root.option_add("*TCombobox*Listbox." + option, color)

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=bg, foreground=TEXT_COLOR, fieldbackground=field,
                    bordercolor=border, lightcolor=bg, darkcolor=bg, troughcolor=field,
                    arrowcolor=TEXT_COLOR, insertcolor=TEXT_COLOR, focuscolor="#87caff",
                    selectbackground=selection, selectforeground="white")
    style.map(".", foreground=[("disabled", MUTED)], background=[("active", hover)])
    for name in ("TButton", "Treeview.Heading", "TScrollbar"):
        style.configure(name, background=panel, lightcolor=panel, darkcolor=panel)
        style.map(name, background=[("disabled", bg), ("pressed", selection), ("active", hover)])
    for name in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(name, background=panel, lightcolor=field, darkcolor=field)
        style.map(name, fieldbackground=[("disabled", bg), ("readonly", field)],
                  foreground=[("disabled", MUTED), ("readonly", TEXT_COLOR)],
                  background=[("active", hover), ("readonly", panel)],
                  bordercolor=[("focus", "#87caff")])
    style.configure("TCheckbutton", indicatorbackground=field, indicatorforeground=TEXT_COLOR)
    style.map("TCheckbutton", indicatorbackground=[("selected", selection), ("active", hover)])
    style.configure("Treeview", background=field, fieldbackground=field)
    style.map("Treeview", background=[("selected", selection)], foreground=[("selected", "white")])


STATE_COLORS = {"TARGET": SUCCESS, "EMPTY": "#ffbd68", "NO_TARGET": MUTED}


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
        apply_dark_theme(self.root)
        install_clipboard_hotkeys(self.root)
        self.root.title(f"{APP_NAME} — {cfg['window_label']}")
        self.root.geometry("1080x860")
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
        self.lbl_name = ttk.Label(row, text="", font=("Segoe UI", 14), wraplength=350)
        self.lbl_name.pack(side="left", padx=10)
        self.lbl_window = ttk.Label(st, text="Окно не выбрано", wraplength=1000, justify="left")
        self.lbl_window.pack(anchor="w", padx=10)
        self.lbl_capture = ttk.Label(st, text="Захват: —")
        self.lbl_capture.pack(anchor="w", padx=10)
        self.lbl_sync = ttk.Label(st, text="Синхронизация выключена", foreground=MUTED)
        self.lbl_sync.pack(anchor="w", padx=10)
        self.lbl_msg = ttk.Label(st, text="", wraplength=1000, justify="left", foreground="#87caff")
        self.lbl_msg.pack(anchor="w", padx=10, pady=(2, 6))

        bt = ttk.LabelFrame(r, text="Настройка")
        bt.pack(fill="x", **pad)
        b1 = ttk.Frame(bt)
        b1.pack(fill="x", pady=3)
        ttk.Button(b1, text="Выбрать окно", command=self.pick_window).pack(side="left", padx=4)
        ttk.Button(b1, text="Автопоиск HP", command=self.auto_hp).pack(side="left", padx=4)
        ttk.Button(b1, text="HP вручную", command=self.pick_hp_rect).pack(side="left", padx=4)
        ttk.Button(b1, text="Настройки…", command=self.open_settings).pack(side="left", padx=4)

        ttk.Button(b1, text="Сервер…", command=self.open_sync).pack(side="left", padx=(16, 4))

        b2 = ttk.Frame(bt)
        b2.pack(fill="x", pady=3)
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

        pw = ttk.PanedWindow(r, orient="vertical")
        pw.pack(fill="both", expand=True, **pad)

        # таблица боссов
        fb = ttk.LabelFrame(pw, text="Боссы")
        pw.add(fb, weight=3)
        cols = ("name", "l2c", "last", "from", "to", "status")
        ttk.Style().configure("Boss.Treeview", rowheight=36)   # место под иконку босса
        self.tv_boss = ttk.Treeview(fb, columns=cols, show="tree headings", height=8, selectmode="extended",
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
        self.tv_boss.tag_configure("open", background="#184635")
        self.tv_boss.tag_configure("passed", background="#51371e")
        self.tv_boss.tag_configure("inactive", foreground=MUTED)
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
        fh = ttk.LabelFrame(pw, text="История смертей выбранных боссов")
        pw.add(fh, weight=2)
        hc = ("time", "boss", "window", "source", "note")
        self.tv_hist = ttk.Treeview(fh, columns=hc, show="headings", height=6, selectmode="extended")
        for table in (self.tv_boss, self.tv_hist):
            table.bind("<Control-KeyPress>", self.on_table_ctrl_key)
        for c, t, w in zip(hc, ["Время", "Босс", "Окно", "Источник", "Заметка"], [170, 180, 120, 90, 200]):
            self.tv_hist.heading(c, text=t)
            self.tv_hist.column(c, width=w, anchor="w")
        self.tv_hist.bind("<Double-1>", lambda ev: self.edit_kill())
        hb = ttk.Frame(fh)
        hb.pack(side="bottom", fill="x", pady=(0, 4))
        self.tv_hist.pack(side="top", fill="both", expand=True, padx=4, pady=4)
        ttk.Button(hb, text="Изменить запись", command=self.edit_kill).pack(side="left", padx=4)
        ttk.Button(hb, text="Удалить выбранные", command=self.del_kill).pack(side="left", padx=4)
        ttk.Button(hb, text="Экспорт в CSV", command=self.export_csv).pack(side="left", padx=4)

    # ---------- утилиты ----------
    def cfg(self):
        return self.store.get()

    def say(self, text):
        self.monitor.say(text)

    def open_settings(self):
        cfg = self.cfg()
        dialog = tk.Toplevel(self.root)
        dialog.title("Настройки отслеживания HP")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        ttk.Label(dialog, text="Наведите курсор на название или число, чтобы увидеть подсказку.").pack(
            padx=16, pady=(14, 6))
        scan = ttk.LabelFrame(dialog, text="Распознавание полоски HP", padding=8)
        death = ttk.LabelFrame(dialog, text="Определение смерти босса", padding=8)
        for group in (scan, death):
            group.pack(fill="x", padx=16, pady=5)
            group.columnconfigure(0, weight=1)

        specs = [
            (scan, "Допуск цвета", "rgb_tol", 5, 120, 1, int,
             "Насколько цвет полоски может отличаться от образца. Увеличьте, если трекер теряет полоску. Уменьшите, если он путает её с фоном."),
            (scan, "Проверок в секунду", "poll_hz", 1, 15, 1, float,
             "Как часто трекер считывает HP. При значении 4 он проверяет полоску каждые 0,25 секунды. Частые проверки повышают нагрузку."),
            (scan, "Сглаживание, кадров", "smooth_n", 1, 9, 1, int,
             "Сколько последних кадров учитывать при оценке HP. Больше кадров сглаживают случайные скачки, но замедляют реакцию. 1 отключает сглаживание."),
            (death, "Порог HP, %", "low_hp_pct", 0.5, 50, 0.5, float,
             "Если перед исчезновением полоски HP был ниже порога, трекер засчитает смерть после ожидания. Например, при пороге 3% достаточно увидеть 2%."),
            (death, "Ожидание, с", "hold_sec", 0, 30, 0.5, float,
             "Сколько секунд полоска должна оставаться пустой или отсутствовать до подтверждения смерти. Если HP снова виден, отсчёт начинается заново при следующей пропаже."),
            (death, "При быстром падении HP, %", "fast_kill_pct", 0, 50, 1, float,
             f"Если за {DeathDetector.HIST_SEC:g} с HP упал хотя бы на {cfg['fast_drop_pct']:g} процентных пунктов, при исчезновении полоски достаточно HP ниже этого порога. 0 отключает это правило."),
            (death, "Защита от дублей, мин", "cooldown_min", 0, 600, 1, float,
             "Сколько минут после записи смерти игнорировать повторные автоматические срабатывания для того же босса. 0 отключает защиту."),
        ]

        popup = tk.Toplevel(dialog)
        popup.withdraw()
        popup.overrideredirect(True)
        bubble = tk.Label(popup, wraplength=340, justify="left", background="#344153",
                          foreground=TEXT_COLOR, relief="solid", borderwidth=1, padx=10, pady=7)
        bubble.pack()
        pending = None

        def hide_tip(event=None):
            nonlocal pending
            if pending is not None:
                dialog.after_cancel(pending)
                pending = None
            popup.withdraw()

        def show_tip(widget, text):
            nonlocal pending
            pending = None
            bubble.configure(text=text)
            popup.update_idletasks()
            w, h = popup.winfo_reqwidth(), popup.winfo_reqheight()
            x = min(widget.winfo_pointerx() + 12, widget.winfo_screenwidth() - w - 8)
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            if y + h > widget.winfo_screenheight():
                y = widget.winfo_rooty() - h - 4
            popup.geometry(f"+{max(0, x)}+{max(0, y)}")
            popup.deiconify()
            popup.lift()

        def queue_tip(event, text):
            nonlocal pending
            hide_tip()
            pending = dialog.after(400, show_tip, event.widget, text)

        fields = {}
        for group, label, key, lo, hi, inc, typ, tip in specs:
            row = group.grid_size()[1]
            caption = ttk.Label(group, text=label)
            caption.grid(row=row, column=0, sticky="w", padx=4, pady=4)
            var = tk.StringVar(dialog, value=str(cfg[key]))
            sp = ttk.Spinbox(group, from_=lo, to=hi, increment=inc, textvariable=var, width=9)
            sp.grid(row=row, column=1, padx=4, pady=4)
            fields[key] = (label, var, typ, lo, hi, sp)
            for widget in (caption, sp):
                widget.bind("<Enter>", lambda ev, text=tip: queue_tip(ev, text))
                widget.bind("<Leave>", hide_tip)
                widget.bind("<ButtonPress>", hide_tip)
                widget.bind("<KeyPress>", hide_tip)

        def save(event=None):
            hide_tip()
            values = {}
            for key, (label, var, typ, lo, hi, sp) in fields.items():
                try:
                    value = typ(var.get().replace(",", "."))
                    if not lo <= value <= hi:
                        raise ValueError
                except ValueError:
                    kind = "целое число" if typ is int else "число"
                    messagebox.showwarning("Проверьте значение",
                                           f"«{label}» — введите {kind} от {lo} до {hi}.", parent=dialog)
                    sp.focus_set()
                    sp.selection_range(0, "end")
                    return
                values[key] = value
            self.store.set(**values)
            dialog.destroy()

        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=16, pady=(6, 14))
        ttk.Button(buttons, text="Сохранить", command=save).pack(side="right")
        ttk.Button(buttons, text="Отмена", command=dialog.destroy).pack(side="right", padx=8)
        dialog.bind("<Escape>", lambda ev: dialog.destroy())
        dialog.bind("<Return>", save)
        dialog.grab_set()
        dialog.focus_set()

    def apply_settings(self):
        vals = {}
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
        self.monitor.join(timeout=1.0)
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

    def auto_hp(self):
        self.store.set(hp_rect=None)
        self.say("Автопоиск HP включён. Возьмите цель в таргет.")

    def pick_hp_rect(self):
        if not PROFILE:
            messagebox.showerror(APP_NAME, "Не найден bar_profile.json. Выполните: python tools/build_profile.py")
            return
        frame = self._need_frame()
        if frame is None:
            return
        H, W = frame.shape[:2]
        pk = ImagePicker(self.root, frame, "rect", "Выбор полоски HP",
                         "Обведите полоску HP целиком. Можно оставить запас со всех сторон — "
                         "границы полоски программа найдёт сама. "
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

    # ---------- флажки ----------
    def on_detect_toggle(self):
        self.store.set(detect_name=bool(self.v_detect.get()))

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

    # ---------- опрос потока слежения ----------
    def poll(self):
        s = self.monitor.get_snapshot()
        status = s["status"]
        name = ""
        if status == "running" and s["state"] == "TARGET":
            name = (s["ocr"] or "…") if self.v_detect.get() else "Распознавание имени выключено"
        self.lbl_name.config(text=name)
        if status == "running" and s["state"]:
            self.lbl_state.config(text=s["state"], foreground=STATE_COLORS.get(s["state"], TEXT_COLOR))
            self.lbl_hp.config(text="—" if s["pct"] is None else f"{s['pct']:.1f}%")
        else:
            txt = {"nowin": "ОКНО НЕ ВЫБРАНО", "closed": "ОКНО ЗАКРЫТО", "minimized": "ОКНО СВЁРНУТО (жду)",
                   "error": "ОШИБКА"}.get(status, "—")
            self.lbl_state.config(text=txt, foreground=MUTED)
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
        self.lbl_sync.config(text=text, foreground={"ok": SUCCESS, "err": ERROR_COLOR}.get(kind, MUTED))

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

    @staticmethod
    def on_table_ctrl_key(event):
        # Windows VK_A — клавиша A/Ф в обеих раскладках. Пропускаем Ctrl+Alt.
        if event.keycode != 65 or event.state & 0x20000:
            return None
        event.widget.selection_set(event.widget.get_children())
        return "break"

    def refresh_history(self):
        bosses = self.tv_boss.selection()
        keep = self.tv_hist.selection()
        focus = self.tv_hist.focus()
        self.tv_hist.delete(*self.tv_hist.get_children())
        for k in self.db.kills_for_bosses(bosses) if bosses else ():
            self.tv_hist.insert("", "end", iid=str(k["id"]), values=(
                local_str(parse_iso(k["killed_at"])), k["boss_name"], k["window_label"] or "",
                "авто" if k["source"] == "auto" else "вручную", k["note"] or ""))
        self.tv_hist.selection_set([i for i in keep if self.tv_hist.exists(i)])
        if focus and self.tv_hist.exists(focus):
            self.tv_hist.focus(focus)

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
        if len(sel) != 1:
            messagebox.showinfo(APP_NAME, "Для изменения выберите одного босса.")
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
        target = f"босса «{self.db.boss(int(sel[0]))['name']}»" if len(sel) == 1 else f"выбранных боссов ({len(sel)})"
        n = sum(self.db.kill_count(int(i)) for i in sel)
        if not messagebox.askyesno(APP_NAME, f"Удалить {target}"
                                   + (f" и всю историю ({n} записей)" if n else "") + "?\nЭто необратимо."):
            return
        for i in sel:
            self.db.delete_boss(int(i))
        self.syncer.kick()
        self.refresh_bosses()
        self.refresh_history()

    def manual_kill(self):
        sel = self.tv_boss.selection()
        if len(sel) != 1:
            messagebox.showinfo(APP_NAME, "Для ручной отметки выберите одного босса.")
            return
        bid = int(sel[0])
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
        if len(sel) != 1:
            messagebox.showinfo(APP_NAME, "Для изменения выберите одну запись в истории.")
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
        prompt = (f"Удалить запись «{vals[1]}» от {vals[0]}?" if len(sel) == 1
                  else f"Удалить выбранные записи ({len(sel)})?")
        if messagebox.askyesno(APP_NAME, prompt):
            for i in sel:
                self.db.delete_kill(int(i))
            self.syncer.kick()
            self.refresh_bosses()
            self.refresh_history()

    def export_csv(self):
        bosses = self.tv_boss.selection()
        if not bosses:
            messagebox.showinfo(APP_NAME, "Выберите босса в таблице.")
            return
        name = self.db.boss(int(bosses[0]))["name"] if len(bosses) == 1 else "bosses"
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=f"history_{name}.csv".replace(" ", "_"))
        if not path:
            return
        try:
            # utf-8-sig = UTF-8 с BOM; разделитель «;» — чтобы Excel (RU) разбил на столбцы
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["id", "boss", "killed_at_local", "killed_at_iso", "window_label", "last_hp_pct",
                            "source", "respawn_from", "respawn_to", "note"])
                for k in self.db.kills_for_bosses(bosses):
                    w.writerow([k["id"], k["boss_name"], local_str(parse_iso(k["killed_at"])), k["killed_at"],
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
        out.append(f"WindowsCapture: {'есть' if WindowsCapture else 'НЕТ'}")
        with create_ocr() as engine:
            out.append(f"OCR: {engine.GetLoadedLanguages()}")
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
