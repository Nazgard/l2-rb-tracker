import json
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from client import hp, ocr
from client.database import Db


class TargetNameTest(unittest.TestCase):
    def test_alphanumeric_name_requires_agreement(self):
        image = Image.new("L", (20, 10), 200)
        for second, expected in (("L2AirinRB2", "L2AirinRB2"),
                                 ("L2AirinRB3", "La4irinRB2")):
            engine = Mock()
            engine.GetUTF8Text.side_effect = ["La4irinRB2", "L2AirinRB2", second]
            with patch.object(ocr, "prep_name_image", return_value=image):
                text, _ = ocr.ocr_name(None, engine)
            self.assertEqual(text, expected)

    def test_auto_hp_dense_background(self):
        rng = np.random.default_rng(42)
        for width in (32, 40, 66, 130, 387):
            for left in (0, 48, 63, 64):
                with self.subTest(width=width, left=left):
                    frame = rng.integers(0, 256, (80, left + width, 4), dtype=np.uint8)[:, :, 2::-1]
                    rows = frame[40:45, left:]
                    rows[:] = np.asarray(hp.PROFILE["fill"])[:, None]
                    if width >= 40:
                        rows[:, 2::5] = 0  # плотность 80%, разрывы по 1 px
                    bar = hp.read_bar(frame, {})
                    self.assertEqual((bar["offset"], bar["left"], bar["w"], bar["edge"]),
                                     (40, left, width, width))

    def test_auto_hp(self):
        dataset = Path(__file__).resolve().parents[1] / "dataset"
        labels = json.loads((dataset / "labels.json").read_text(encoding="utf-8"))
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.assertEqual(hp.read_bar(frame, {})["state"], "NO_TARGET")
        for filename, label in labels.items():
            if not filename.endswith(".png"):
                continue
            with self.subTest(filename=filename):
                sample = np.array(Image.open(dataset / filename).convert("RGB"))
                h, w = sample.shape[:2]
                frame.fill(0)
                frame[230:230+h, 510:510+w] = sample
                bar = hp.read_bar(frame, {"hp_rect": None})
                self.assertEqual((bar["left"], bar["offset"], bar["edge"]),
                                 (510 + label["x0"], 230 + label["y"], label["fill_px"]))
                self.assertEqual(bar["w"], label["x1"] - label["x0"])
                if label["fill_px"]:
                    self.assertIsNotNone(ocr.target_name_crop(frame, {}, bar))

    def test_sparse_gradient_at_frame_edge(self):
        # Как в WGC: каналы RGB в обратном порядке, между пикселями 4 байта.
        frame = np.zeros((100, 48, 4), dtype=np.uint8)[:, :, 2::-1]
        for left in range(3):
            for kind, state in (("fill", "TARGET"), ("track", "EMPTY")):
                with self.subTest(left=left, kind=kind):
                    frame.fill(0)
                    frame[-5:, left:left + 40] = np.asarray(hp.PROFILE[kind])[:, None]
                    # Повреждаем 20% столбцов именно в предварительной выборке.
                    frame[-5:, 3:27:3] = 0
                    bar = hp.read_bar(frame, {})
                    self.assertEqual((bar["state"], bar["left"], bar["w"], bar["offset"]),
                                     (state, left, 40, 95))

    def test_partial_name(self):
        bosses = [dict(id=1, name="Королева Муравьев", aliases="Queen Ant; АК")]
        for text in ("муравьёв", "Queen", "Рейдовый Босс Queen Ant"):
            self.assertEqual(ocr.best_match(text, bosses, 0.75)[0], 1)
        self.assertIsNone(ocr.best_match("Ant", bosses, 0.75))
        bosses.append(dict(id=2, name="Королева льда", aliases=""))
        self.assertIsNone(ocr.best_match("Королева", bosses, 0.75))
        bosses.append(dict(id=3, name="Королева", aliases=""))
        self.assertEqual(ocr.best_match("Королева", bosses, 0.75), (3, 1.0))

    def test_blue_bar_is_not_hp(self):
        path = Path(__file__).resolve().parents[1] / "dataset" / "hp_white.png"
        frame = np.array(Image.open(path).convert("RGB"))
        bar = hp.read_bar(frame[38:], {"hp_rect": [0, 0, 1, 1]})
        self.assertEqual(bar["state"], "NO_TARGET")

    def test_auto_variable_width(self):
        frame = np.zeros((100, 1600, 3), dtype=np.uint8)
        for width in (32, 73, 241, 512, 1329):
            for edge in (0, 1, width // 3, width):
                with self.subTest(width=width, edge=edge):
                    frame.fill(0)
                    rows = frame[64:69, 100:100 + width]
                    rows[:, :edge] = np.asarray(hp.PROFILE["fill"])[:, None]
                    rows[:, edge:] = np.asarray(hp.PROFILE["track"])[:, None]
                    bar = hp.read_bar(frame, {})
                    self.assertEqual((bar["w"], bar["edge"]), (width, edge))
                    self.assertAlmostEqual(bar["pct"], 100 * edge / width)
        frame[30:35, :1500] = np.asarray(hp.PROFILE["fill"])[:, None]
        frame[50:58, 755:775:2] = 255
        self.assertEqual(hp.read_bar(frame, {})["offset"], 64)

    def test_large_margins_and_low_hp(self):
        cfg = {"hp_rect": [0, 0, 1, 1]}
        frame = np.full((80, 600, 3), 45, dtype=np.uint8)
        self.assertEqual(hp.read_bar(frame, cfg)["state"], "NO_TARGET")
        for width in (185, 387):
            for edge in (0, 1, 2, 5, width // 2, width - 1, width):
                with self.subTest(width=width, edge=edge):
                    frame.fill(45)
                    rows = frame[32:37, 150:150 + width]
                    rows[:, :edge] = np.asarray(hp.PROFILE["fill"])[:, None]
                    rows[:, edge:] = np.asarray(hp.PROFILE["track"])[:, None]
                    bar = hp.read_bar(frame, cfg)
                    self.assertEqual(bar["state"], "TARGET" if edge else "EMPTY")
                    self.assertEqual((bar["left"], bar["w"], bar["edge"]), (150, width, edge))

    def test_name_above_hp(self):
        dataset = Path(__file__).resolve().parents[1] / "dataset"
        labels = json.loads((dataset / "labels.json").read_text(encoding="utf-8"))
        with ocr.create_ocr() as engine:
            for filename in sorted(k for k in labels if k.endswith(".png")):
                label = labels[filename]
                frame = np.array(Image.open(dataset / filename).convert("RGB"))
                h, w = frame.shape[:2]
                y = label["y"]
                for left, right, pad in [(0, 0, 0), (4, 4, 10), (16, 2, 8), (1, 8, 12), (w, w, h)]:
                    with self.subTest(filename=filename, margins=(left, right, pad)):
                        x0 = max(0, label["x0"] - left)
                        y0 = max(0, y - pad)
                        cfg = {"hp_rect": [x0 / w, y0 / h, min(w, label["x1"] + right) / w,
                                           min(h, y + 5 + pad) / h]}
                        bar = hp.read_bar(frame, cfg)
                        self.assertEqual(bar["state"], "TARGET" if label["fill_px"] else "EMPTY")
                        self.assertEqual(bar["left"] + x0, label["x0"])
                        self.assertEqual(bar["offset"] + y0, y)
                        self.assertEqual(bar["w"], label["x1"] - label["x0"])
                        self.assertEqual(bar["edge"], label["fill_px"])
                        self.assertAlmostEqual(bar["pct"], 100 * label["fill_px"] / (label["x1"] - label["x0"]))
                        crop = ocr.target_name_crop(frame, cfg, bar)
                        if not label["fill_px"]:
                            self.assertIsNone(crop)
                            continue
                        self.assertIsNotNone(crop)
                        text, _ = ocr.ocr_name(crop, engine)
                        self.assertEqual(text, label["name"])

    def test_english_alias_and_active_bosses(self):
        image = Image.new("RGB", (340, 14), (45, 38, 27))
        ImageDraw.Draw(image).text((170, 7), "Queen Ant", anchor="mm",
                                   font=ImageFont.truetype("arial.ttf", 12), fill=(28, 98, 199))
        with ocr.create_ocr() as engine:
            text, _ = ocr.ocr_name(np.asarray(image), engine)
        self.assertEqual(text, "Queen Ant")
        with tempfile.TemporaryDirectory() as folder:
            db = Db(str(Path(folder) / "test.db"))
            db.save_boss(None, "Королева Муравьев", "АК; Queen Ant", 1, 2, True)
            db.save_boss(None, "Queen Ant", "", 1, 2, False)
            bosses = db.bosses(active_only=True)
            expected = (bosses[0]["id"], 1.0)
            self.assertEqual(ocr.best_match(text, bosses, 0.75), expected)
            self.assertEqual(ocr.best_match("королева муравьёв", bosses, 0.75), expected)
            self.assertIsNone(ocr.best_match(text, db.bosses(), 0.75))
            self.assertIsNone(ocr.best_match("Вампир", bosses, 0.75))
