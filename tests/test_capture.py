import json
import gc
import weakref
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from client import capture as rb
from client.hp import read_bar
from client.monitor import Monitor
from client.config import DEFAULTS


class CaptureTest(unittest.TestCase):
    def test_worker_reports_graphics_error(self):
        parent, child = rb.multiprocessing.Pipe()
        with parent, patch.object(rb, "_NativeSession", side_effect=RuntimeError("Graphics capture error")):
            parent.send(0.8)
            rb._capture_worker(child, 42, 250)
            self.assertIn("Graphics capture error", parent.recv())
            self.assertTrue(child.closed)

    def test_worker_error_fallback_and_retry(self):
        cap = rb.Capturer()
        cap.geometry = Mock(return_value=((0, 0, 4, 4), (0, 0, 4, 4)))
        cap._printwindow = Mock(return_value=np.full((4, 4, 3), 255, dtype=np.uint8))
        with patch.object(rb, "WindowsCapture"), patch.object(rb.time, "monotonic", return_value=10) as clock, \
                patch.object(rb.multiprocessing, "get_context") as context:
            pipe = Mock(closed=False)
            pipe.close.side_effect = lambda: setattr(pipe, "closed", True)
            context.return_value.Pipe.return_value = pipe, Mock()
            pipe.recv.return_value = "Graphics capture error"
            worker = context.return_value.Process.return_value
            worker.is_alive.return_value = False
            for _ in range(2):
                method = cap.grab(42, "auto")[1]
                self.assertIn("PrintWindow", method)
                self.assertIn("Graphics capture error", method)
            with self.assertRaisesRegex(RuntimeError, "Graphics capture error"):
                cap.grab(42, "wgc")
            worker.close.assert_called_once()
            worker.start.assert_called_once()
            clock.return_value = 21
            context.return_value.Pipe.return_value = Mock(closed=False, **{"recv.return_value": "error"}), Mock()
            cap.grab(42, "auto")
            self.assertEqual(worker.start.call_count, 2)

    def test_native_session_releases_callbacks(self):
        with patch.object(rb, "ensure_borderless"), patch.object(rb, "WindowsCapture") as factory:
            backend = factory.return_value
            backend.event.side_effect = lambda fn: setattr(
                backend, "closed_handler" if fn.__name__ == "on_closed" else "frame_handler", fn)
            session = rb._NativeSession(1)
            ref = weakref.ref(session)
            backend.start_free_threaded.return_value.stop.side_effect = RuntimeError
            session.stop()
            session.stop()
            self.assertIsNone(backend.capture)
            self.assertIsNone(backend.frame_handler)
            self.assertIsNone(backend.closed_handler)
            # Mock хранит аргументы вызовов, включая сами обработчики.
            factory.reset_mock()
            del session
            gc.collect()
            self.assertIsNone(ref())

    def test_worker_timeout_releases_process(self):
        with patch.object(rb.multiprocessing, "get_context") as context:
            pipe, child = Mock(closed=False), Mock()
            context.return_value.Pipe.return_value = pipe, child
            pipe.poll.return_value = False
            worker = context.return_value.Process.return_value
            session = rb.WgcSession(1)
            with self.assertRaises(TimeoutError):
                session.get()
            child.close.assert_called_once()
            pipe.close.assert_called_once()
            worker.terminate.assert_called_once()
            worker.close.assert_called_once()

    @patch("client.monitor.win32gui")
    def test_auto_name_in_monitor(self, gui):
        gui.IsIconic.return_value = False
        dataset = Path(__file__).resolve().parents[1] / "dataset"
        labels = json.loads((dataset / "labels.json").read_text(encoding="utf-8"))
        cap, db = Mock(), Mock()
        monitor = Monitor(None, db)
        cfg = dict(DEFAULTS, detect_name=True, debug=False, smooth_n=1)
        try:
            for filename, label in labels.items():
                if not filename.endswith(".png") or not label.get("name"):
                    continue
                with self.subTest(filename=filename):
                    frame = np.array(Image.open(dataset / filename).convert("RGBA"))
                    frame[:, :, :3] = frame[:, :, 2::-1].copy()
                    cap.grab.return_value = (frame[:, :, 2::-1], "test", None, None)
                    db.bosses.return_value = [dict(id=1, name=label["name"], aliases="")]
                    monitor.last_ocr = 0
                    monitor.step(cap, cfg, 1)
                    self.assertEqual(monitor.get_snapshot()["ocr"], label["name"])
                    self.assertEqual(monitor.ocr["boss"], 1)
            monitor.step(cap, dict(cfg, detect_name=False), 1)
            self.assertIsNone(monitor.get_snapshot()["ocr"])
        finally:
            if monitor.ocr_engine is not None:
                monitor.ocr_engine.End()

    def test_release_closed_window(self):
        monitor = Monitor(None, None)
        monitor.set_hwnd(42)
        monitor.last_frame = np.zeros((10, 10, 3), dtype=np.uint8)
        cap = rb.Capturer()
        cap.sct = sct = Mock()
        cap.wgc = wgc = Mock()
        with patch.object(rb.win32gui, "IsWindow", return_value=False):
            monitor.step(cap, {}, 42)
        cap.close()
        sct.close.assert_called_once()
        wgc.stop.assert_called_once()
        self.assertIsNone(monitor.last_frame)
        self.assertEqual(monitor.events.get_nowait(), ("closed",))

    def test_capture_rate_and_reuse(self):
        store = Mock()
        store.get.side_effect = [{"poll_hz": rate} for rate in (4, 4, 8)]
        monitor = Monitor(store, None)
        cap = rb.Capturer()
        monitor.stop_evt = Mock()
        monitor.stop_evt.is_set.side_effect = [False, False, False, True]
        def step(cap, cfg, hwnd):
            cap._wgc(42, None, None)
        monitor.step = step
        with patch.object(rb, "WindowsCapture"), patch.object(rb, "WgcSession") as session:
            def create(hwnd, interval):
                obj = Mock(hwnd=hwnd, closed=False, started=0, interval_ms=interval)
                obj.get.return_value = None
                return obj
            session.side_effect = create
            monitor._loop(cap)
            self.assertEqual([c.args for c in session.call_args_list], [(42, 250), (42, 125)])

    def test_mss_reused_until_mode_change(self):
        cap = rb.Capturer()
        cap.geometry = Mock(return_value=((0, 0, 4, 4), (0, 0, 4, 4)))
        frame = np.ones((4, 4, 4), dtype=np.uint8)
        with patch.object(rb.mss, "mss") as factory:
            factory.return_value.grab.return_value = frame
            cap.grab(1, "mss")
            cap.grab(1, "mss")
            factory.assert_called_once()
            factory.return_value.close.assert_not_called()
            cap._printwindow = Mock(return_value=frame)
            cap.grab(1, "printwindow")
            factory.return_value.close.assert_called_once()

    def test_frame_lifetime(self):
        for owned in (True, False):
            with self.subTest(owned=owned), patch.object(rb, "WGC_OWNS_BUFFER", owned), \
                    patch.object(rb, "ensure_borderless"), patch.object(rb, "WindowsCapture") as capture:
                session = rb._NativeSession(1)
                receive = capture.return_value.event.call_args_list[0].args[0]
                raw = np.full((8, 8, 4), 42, dtype=np.uint8)
                receive(Mock(frame_buffer=raw), None)
                previous = session.get()
                self.assertEqual(np.shares_memory(previous, raw), owned)
                if not owned:
                    raw.fill(0)  # старый backend повторно использует память
                receive(Mock(frame_buffer=np.zeros_like(raw)), None)
                monitor = Mock(lock=threading.Lock(), last_frame=previous[:, :, 2::-1])
                snapshot = Monitor.get_frame(monitor)
                self.assertTrue(snapshot.flags.c_contiguous)
                self.assertFalse(np.shares_memory(snapshot, previous))
                np.testing.assert_array_equal(snapshot, 42)
                np.testing.assert_array_equal(session.get(), 0)
                session.stop()
                receive(Mock(frame_buffer=raw), None)
                self.assertIsNone(session.get())

    def test_strided_rgb(self):
        dataset = Path(__file__).resolve().parents[1] / "dataset"
        labels = json.loads((dataset / "labels.json").read_text(encoding="utf-8"))
        for name, label in labels.items():
            if not name.endswith(".png"):
                continue
            with self.subTest(name=name):
                rgb = np.array(Image.open(dataset / name).convert("RGB"))
                h, w = rgb.shape[:2]
                # Отступ окна, выравнивание строк и непрозрачный альфа-канал.
                raw = np.full((h + 2, w + 16, 4), 255, dtype=np.uint8)
                raw[1:h+1, 2:w+2, 2::-1] = rgb
                cap = rb.Capturer()
                cap.wgc = Mock(hwnd=1, closed=False, started=0, interval_ms=100)
                cap.wgc.get.return_value = raw
                bounds = (0, 0, w + 16, h + 2)
                with patch.object(rb, "frame_bounds", return_value=bounds):
                    view = cap._wgc(1, bounds, (2, 1, w, h))
                self.assertTrue(np.shares_memory(view, raw))
                np.testing.assert_array_equal(view, rgb)
                y = label["y"]
                cfg = {"hp_rect": [(label["x0"] - 3) / w, (y - 4) / h,
                                   (label["x1"] + 3) / w, (y + 9) / h]}
                expected = read_bar(rgb, cfg)
                actual = read_bar(view, cfg)
                np.testing.assert_array_equal(actual.pop("crop"), expected.pop("crop"))
                self.assertEqual(actual, expected)
                self.assertEqual(actual["state"], "TARGET" if label["fill_px"] else "EMPTY")
                self.assertLess(abs(actual["edge"] - label["fill_px"]), 4)
                raw[:, :, :3] = 0
                self.assertTrue(rb.is_black(view))
