import os
import re
import difflib
import numpy as np
from PIL import Image, ImageOps
import tesserocr

from .vision import colored_name_map, rect_to_px
from .paths import RES_DIR


# ============================================================================
# Распознавание имени (Tesseract)
# ============================================================================
def norm_name(s):
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]|_", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def best_match(text, bosses, min_ratio):
    """-> (boss_id, ratio) или None. Сравнение с name и aliases без учёта регистра, ё=е, с допуском на ошибки OCR."""
    text = norm_name(text)
    if not text:
        return None
    exact, partial, fuzzy = {}, {}, {}
    for boss in bosses:
        names = [boss["name"], *(boss["aliases"] or "").split(";")]
        for candidate in filter(None, map(norm_name, names)):
            bid = boss["id"]
            if candidate == text:
                exact[bid] = 1.0
                continue
            if min(len(candidate), len(text)) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, text, candidate).ratio()
            if text in candidate or candidate in text:
                partial[bid] = max(ratio, partial.get(bid, 0))
            elif ratio >= min_ratio:
                fuzzy[bid] = max(ratio, fuzzy.get(bid, 0))
    matches = exact or partial
    if matches:
        return next(iter(matches.items())) if len(matches) == 1 else None
    if not fuzzy:
        return None
    best = max(fuzzy.values())
    winners = [(bid, ratio) for bid, ratio in fuzzy.items() if ratio == best]
    return winners[0] if len(winners) == 1 else None


def create_ocr():
    return tesserocr.PyTessBaseAPI(path=os.path.join(RES_DIR, "tessdata"),
                                  lang="rus+eng", psm=tesserocr.PSM.SINGLE_LINE)


def prep_name_image(crop):
    """Текст -> чёрный на белом. Цвет текста заранее не известен: текст = пиксели, сильнее всего
    отличающиеся от фона (медианный цвет области), поэтому работает и для синего, и для белого, и для красного."""
    a = crop.astype(np.float32)
    med = np.median(a.reshape(-1, 3), axis=0)
    d = np.sqrt(((a - med) ** 2).sum(axis=2))
    top = max(float(np.percentile(d, 99)), 1.0)
    d = np.clip((d - 0.25 * top) / (0.5 * top), 0, 1)
    d[(d > 0.5).mean(axis=1) > 0.6, :] = 0   # длинные горизонтальные линии (рамка окна) — не текст
    d[:, (d > 0.5).mean(axis=0) > 0.8] = 0
    colored = colored_name_map(crop)
    if colored is not None:
        d = colored
    img = Image.fromarray((255 - d * 255).astype(np.uint8))
    img = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
    return ImageOps.expand(img, border=16, fill=255)


def target_name_crop(frame, cfg, bar):
    """Имя по центру окна цели, над фактической строкой заливки HP."""
    if bar["state"] != "TARGET":
        return None
    h, w = frame.shape[:2]
    x0, y0, x1, _ = rect_to_px(cfg.get("hp_rect") or (0, 0, 1, 1), w, h)
    x0 += bar["left"]
    x1 = x0 + bar["w"]
    top = y0 + bar["offset"]
    if top < 15:
        return None
    # В клиенте буквы занимают строки от -15 до -6. Исключаем кнопки по краям.
    margin = min(24, (x1 - x0) // 10)
    return frame[max(0, top - 17):top - 3, x0 + margin:x1 - margin]


def ocr_name(crop, engine):
    img = prep_name_image(crop)
    engine.SetImage(img)
    text = engine.GetUTF8Text().strip()
    # В мелком игровом шрифте разрывы штрихов превращают A в 4.
    # Для буквенно-цифровых имён проверяем два порога усиления штрихов.
    if any(c.isdigit() for c in text) and any(c.isalpha() for c in text):
        readings = []
        for threshold in (210, 230):
            binary = img.point(lambda p: 255 if p > threshold else 0)
            engine.SetImage(binary)
            candidate = engine.GetUTF8Text().strip()
            if candidate == text or not candidate:
                return text, img
            readings.append(candidate)
        if readings[0] == readings[1] and difflib.SequenceMatcher(
                None, text.lower(), candidate.lower()).ratio() >= 0.75:
            return candidate, binary
    return text, img
