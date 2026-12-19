import threading
import re
from datetime import datetime, timedelta
from PIL import Image, ImageTk
import tkinter as tk
from tkinter import ttk, messagebox

from .theme import ERROR_COLOR, MUTED, SUCCESS
from .catalog import l2c_cached, l2c_fetch, l2c_thumb
from .dates import local_str, parse_iso, parse_manual_time
from .paths import APP_NAME
from .sync import SyncError, sync_post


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
        self.lbl_img = ttk.Label(f, text="", foreground=MUTED, compound="left")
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
                  foreground=MUTED, wraplength=380, justify="left").grid(row=4, column=0, columnspan=2, sticky="w",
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
                  foreground=MUTED).grid(row=5, column=0, columnspan=2, sticky="w", padx=4)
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
        ttk.Label(ff, text="Выгрузит всё и удалит на сервере то, чего нет в трекере.", foreground=MUTED).pack()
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
                self.lbl.config(text="Адрес должен начинаться с http:// или https://", foreground=ERROR_COLOR)
                return None
            if not key:
                self.lbl.config(text="Введите ключ (токен из RB_INGEST_KEYS на сервере).", foreground=ERROR_COLOR)
                return None
        return url, key, interval

    def test(self):
        v = self._values()
        if v is None:
            return
        url, key, _ = v
        self.lbl.config(text="Проверяю…", foreground=MUTED)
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
            self.lbl.config(text=text, foreground=SUCCESS if kind == "ok" else ERROR_COLOR)
            self.btn_test.state(["!disabled"])
        check()

    def resend(self):
        if not messagebox.askyesno(APP_NAME, "Отправить на сервер всю историю заново?\n"
                                   "Повторы сервер отсеет сам, это безопасно.", parent=self):
            return
        self.app.db.reset_sync()
        self.app.syncer.kick()
        self.lbl.config(text="Вся история поставлена в очередь на отправку.", foreground=SUCCESS)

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
        self.lbl.config(text="Полная синхронизация запущена — ход и итог видны в главном окне.", foreground=SUCCESS)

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
