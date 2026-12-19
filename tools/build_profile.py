# -*- coding: utf-8 -*-
"""Учит эталон полоски HP по размеченным скриншотам из dataset/ и проверяет детектор на них же.

    python tools/build_profile.py

Читает dataset/labels.json (x0, x1, y, fill_px для каждого hp_*.png), пишет bar_profile.json.
Чтобы добавить примеры (другой цвет/тип полоски) — положите скриншот в dataset/, добавьте строку в labels.json
и запустите скрипт заново.
"""
import json
import os
import sys

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DS = os.path.join(ROOT, "dataset")
K = 5  # строк в полоске


def main():
    labels = {k: v for k, v in json.load(open(os.path.join(DS, "labels.json"), encoding="utf-8")).items()
              if not k.startswith("_")}
    fills, tracks = [], []
    for name, L in labels.items():
        img = np.array(Image.open(os.path.join(DS, name)).convert("RGB"))
        rows = img[L["y"]:L["y"] + K]
        a, b = L["x0"], L["x0"] + L["fill_px"]
        if L["fill_px"] > 10:       # заливка: без краёв (скругления)
            fills.append(np.median(rows[:, a + 2:b - 2].reshape(K, -1, 3), axis=1))
        if L["x1"] - b > 12:        # пустая часть правее заливки
            tracks.append(np.median(rows[:, b + 3:L["x1"] - 3].reshape(K, -1, 3), axis=1))
    prof = {"bar_height": K,
            "fill": np.median(fills, axis=0).round().astype(int).tolist(),
            "track": np.median(tracks, axis=0).round().astype(int).tolist(),
            "examples": {"fill": len(fills), "track": len(tracks)}}
    with open(os.path.join(ROOT, "bar_profile.json"), "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    print("fill :", prof["fill"])
    print("track:", prof["track"])

    # проверка детектора на датасете: область — с запасом по высоте и ширине
    sys.path.insert(0, ROOT)
    from client.hp import read_bar
    worst = 0
    for name, L in labels.items():
        img = np.array(Image.open(os.path.join(DS, name)).convert("RGB"))
        H, W = img.shape[:2]
        x0, x1, y0, y1 = L["x0"] - 3, L["x1"] + 3, L["y"] - 4, L["y"] + K + 4
        cfg = {"hp_rect": [x0 / W, y0 / H, x1 / W, y1 / H], "rgb_tol": 35}
        r = read_bar(img, cfg, prof)
        want_px = L["fill_px"]
        got_px = r["edge"]
        want_state = "TARGET" if want_px else "EMPTY"
        err_pct = abs(got_px - want_px) / (L["x1"] - L["x0"]) * 100
        worst = max(worst, err_pct)
        ok = r["state"] == want_state and err_pct < 1.0
        print(f"{name}: ждали {want_state} {want_px}px, получили {r['state']} {got_px}px, ошибка {err_pct:.2f}% "
              f"{'OK' if ok else 'ПЛОХО'}")
    print("макс. ошибка, % полоски:", round(worst, 2))


if __name__ == "__main__":
    main()
