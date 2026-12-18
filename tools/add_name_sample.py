# -*- coding: utf-8 -*-
"""Добавить образец имени босса из готового скриншота имени.

    python tools/add_name_sample.py "Вампир" dataset/name_2.png
"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import rb_tracker as rb  # noqa: E402


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    name, path = sys.argv[1], sys.argv[2]
    db = rb.Db(os.path.join(ROOT, "rb_tracker.db"))
    boss = next((b for b in db.bosses() if b["name"].lower() == name.lower()), None)
    if not boss:
        sys.exit(f"Босс «{name}» не найден в базе — сначала добавьте его в программе.")
    ok = rb.NameTemplates(os.path.join(ROOT, "names")).add(boss["id"], np.array(Image.open(path).convert("RGB")))
    print("образец добавлен" if ok else "в картинке не найден текст")


if __name__ == "__main__":
    main()
