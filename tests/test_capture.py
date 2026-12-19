import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from client import capture as rb
from client.hp import read_bar
from client.monitor import Monitor


class CaptureTest(unittest.TestCase):
    def test_frame_lifetime(self):
        for owned in (True, False):
            with self.subTest(owned=owned), patch.object(rb, "WGC_OWNS_BUFFER", owned), \
                    patch.object(rb, "ensure_borderless"), patch.object(rb, "WindowsCapture") as capture:
                session = rb.WgcSession(1)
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
                cap.wgc = Mock(hwnd=1, closed=False, started=0)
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
