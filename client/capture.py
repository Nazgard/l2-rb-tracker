import time
import ctypes
import ctypes.wintypes
import threading
import mmap
import multiprocessing
import uuid
import numpy as np
import win32gui
import win32ui
import mss


try:
    import windows_capture
    WindowsCapture = windows_capture.WindowsCapture
    WGC_OWNS_BUFFER = hasattr(windows_capture, "NativeMappedFrame")
except Exception:
    WindowsCapture = None
    WGC_OWNS_BUFFER = False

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


class _NativeSession:
    """Windows Graphics Capture одного окна: кадры приходят из системы, перекрытие другими окнами не мешает."""

    def __init__(self, hwnd, interval_ms=100):
        self.hwnd = hwnd
        self.interval_ms = interval_ms
        self.lock = threading.Lock()
        self.frame = None
        self.closed = False
        self.started = time.monotonic()
        ensure_borderless()
        # draw_border=False убирает рамку Graphics Capture (Windows 11 / Win10 2004+ без запроса прав для desktop-приложений)
        cap = WindowsCapture(cursor_capture=False, draw_border=False, minimum_update_interval=interval_ms, window_hwnd=hwnd)

        @cap.event
        def on_frame_arrived(frame, control):
            # В windows-capture 2.0.1 ndarray удерживает NativeMappedFrame через
            # buffer_view(). У старых версий буфер действителен только в callback.
            buf = frame.frame_buffer
            if not WGC_OWNS_BUFFER:
                buf = buf.copy()
            with self.lock:
                if not self.closed:
                    self.frame = buf

        @cap.event
        def on_closed():
            with self.lock:
                self.closed = True
                self.frame = None

        self._backend = cap
        try:
            self.control = cap.start_free_threaded()
        except BaseException:
            self._detach_backend()
            raise

    def _detach_backend(self):
        # windows-capture 2.0.1: native-объект хранит связанные методы
        # WindowsCapture. Python GC не видит обратную ссылку из Rust.
        cap, self._backend = self._backend, None
        cap.frame_handler = cap.closed_handler = None
        cap.capture = None

    def get(self, wait=0.0):
        end = time.monotonic() + wait
        while True:
            with self.lock:
                f = self.frame
            if f is not None or time.monotonic() >= end or self.closed:
                return f
            time.sleep(0.02)

    def stop(self):
        with self.lock:
            self.closed = True
            self.frame = None
            control, self.control = self.control, None
        if control is None:
            return
        try:
            control.stop()
        except Exception:
            pass
        finally:
            self._detach_backend()


def _capture_worker(pipe, hwnd, interval_ms):
    # Драйвер может удерживать ALPC-порт до завершения процесса.
    # Один процесс на сессию, кадры передаём через память, без файлов.
    with pipe:
        session = None
        try:
            while True:
                try:
                    wait = pipe.recv()
                except (EOFError, OSError):
                    break
                if wait is None:
                    break
                if session is None:
                    session = _NativeSession(hwnd, interval_ms)
                frame = session.get(wait)
                if frame is None:
                    pipe.send((None, None, session.closed, _borderless["status"]))
                    continue
                # До следующего запроса держим отображение открытым. У читателя
                # своя ссылка на него, поэтому старые кадры остаются неизменными.
                name = "RBTracker-" + uuid.uuid4().hex
                mapping = mmap.mmap(-1, frame.nbytes, tagname=name)
                np.ndarray(frame.shape, np.uint8, buffer=mapping)[:] = frame
                pipe.send((name, frame.shape, False, _borderless["status"]))
                del frame
        except Exception as exc:
            # Включая отказ Windows при создании сессии. Родитель выбирает
            # резервный метод, а при закрытии приложения канал уже недоступен.
            try:
                pipe.send(f"{type(exc).__name__}: {exc}")
            except (EOFError, OSError):
                pass
        finally:
            if session is not None:
                session.stop()


class WgcSession:
    created = 0

    def __init__(self, hwnd, interval_ms=100):
        self.hwnd = hwnd
        self.interval_ms = interval_ms
        self.closed = False
        self.started = time.monotonic()
        ctx = multiprocessing.get_context("spawn")
        self.pipe, child = ctx.Pipe()
        self.worker = ctx.Process(target=_capture_worker, args=(child, hwnd, interval_ms), daemon=True)
        try:
            self.worker.start()
        except BaseException:
            self.pipe.close()
            raise
        finally:
            child.close()
        WgcSession.created += 1

    def get(self, wait=0.0):
        if self.closed:
            return None
        try:
            self.pipe.send(wait)
            if not self.pipe.poll(wait + 2):
                raise TimeoutError("WGC не отвечает")
            reply = self.pipe.recv()
            if isinstance(reply, str):
                raise RuntimeError(f"WGC: {reply}")
            name, shape, self.closed, _borderless["status"] = reply
            if name is None:
                return None
            mapping = mmap.mmap(-1, int(np.prod(shape)), tagname=name, access=mmap.ACCESS_READ)
            return np.ndarray(shape, np.uint8, buffer=mapping)
        except Exception:
            self.stop()
            raise

    def stop(self):
        self.closed = True
        if self.pipe.closed:
            return
        self.pipe.close()
        self.worker.join(0.75)
        if self.worker.is_alive():
            self.worker.terminate()
            self.worker.join()
        self.worker.close()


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
        self.interval_ms = 100
        self.wgc_failure = None

    def _close_wgc(self):
        if self.wgc:
            self.wgc.stop()
            self.wgc = None

    def _close_mss(self):
        if self.sct is not None:
            sct, self.sct = self.sct, None
            sct.close()

    def close(self):
        self._close_wgc()
        self._close_mss()
        self.wgc_failure = None

    @staticmethod
    def geometry(hwnd):
        wrect = win32gui.GetWindowRect(hwnd)
        _, _, cw, ch = win32gui.GetClientRect(hwnd)
        cx, cy = win32gui.ClientToScreen(hwnd, (0, 0))
        return wrect, (cx, cy, cw, ch)

    def _wgc(self, hwnd, wrect, client):
        if WindowsCapture is None:
            return None
        if self.wgc_failure:
            failed_hwnd, retry_at, message = self.wgc_failure
            if failed_hwnd == hwnd and time.monotonic() < retry_at:
                raise RuntimeError(message)
            self.wgc_failure = None
        try:
            if (self.wgc is None or self.wgc.hwnd != hwnd or self.wgc.closed
                    or self.wgc.interval_ms != self.interval_ms):
                self._close_wgc()
                self.wgc = WgcSession(hwnd, self.interval_ms)
            f = self.wgc.get(wait=0.8 if time.monotonic() - self.wgc.started < 1.0 else 0.0)
            if self.wgc.closed:
                raise RuntimeError("WGC: сессия закрыта")
        except Exception as exc:
            self._close_wgc()
            self.wgc_failure = (hwnd, time.monotonic() + 10, str(exc))
            raise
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
        return f[oy:oy + ch, ox:ox + cw, 2::-1]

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
            return arr[oy:oy + ch, ox:ox + cw, 2::-1]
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
        arr = np.asarray(shot)  # BGRA
        return arr[:, :, 2::-1]

    def grab(self, hwnd, mode="auto"):
        """-> (RGB-представление без копирования BGRA, method, wrect, client).
        Кадр только для чтения. Для плотного RGB копируем лишь нужную область."""
        self.counter += 1
        wrect, client = self.geometry(hwnd)
        if client[2] <= 0 or client[3] <= 0:
            raise RuntimeError("нулевой размер клиентской области")
        names = {"wgc": "Graphics Capture (работает при перекрытии)", "printwindow": "PrintWindow (работает при перекрытии)",
                 "mss": "mss (с экрана; окно не должно быть перекрыто)"}
        if mode in ("printwindow", "mss"):
            self._close_wgc()
        if mode in ("printwindow", "wgc"):
            self._close_mss()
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
        except Exception as exc:
            for fallback in ("printwindow", "mss"):
                names[fallback] += f" — {exc}"
            f = None
        if f is not None and not is_black(f):
            self._close_mss()
            return f, names["wgc"], wrect, client
        if self.pw_ok or self.counter % 100 == 0:
            try:
                f = self._printwindow(hwnd, wrect, client)
            except Exception:
                f = None
            self.pw_ok = f is not None and not is_black(f)
            if self.pw_ok:
                self._close_mss()
                return f, names["printwindow"], wrect, client
        return self._mss(client), names["mss"], wrect, client
