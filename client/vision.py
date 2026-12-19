import numpy as np


def rect_to_px(rect, W, H):
    x0 = int(round(rect[0] * W)); y0 = int(round(rect[1] * H))
    x1 = int(round(rect[2] * W)); y1 = int(round(rect[3] * H))
    x0 = min(max(x0, 0), W - 1); y0 = min(max(y0, 0), H - 1)
    x1 = min(max(x1, x0 + 1), W); y1 = min(max(y1, y0 + 1), H)
    return x0, y0, x1, y1


def colored_name_map(crop):
    """Выделяем цветные буквы или белую надпись в центре окна цели."""
    red, green, blue = crop.astype(np.float32).transpose(2, 0, 1)
    redness = red - np.maximum(green, blue)
    if np.count_nonzero(redness > 200) >= 15:
        return np.clip((redness - 60) / 120, 0, 1)
    strength = np.minimum(blue - green, (blue - red) * 0.6)
    ys, xs = np.nonzero(strength > 47.5)
    if len(xs) >= 15 and 4 <= np.ptp(ys) <= 20 and np.ptp(xs) >= 5:
        # Цвет отделяет буквы от фона, яркость синего канала сохраняет
        # сглаженные края тонких штрихов и просветы между буквами.
        mask = np.where(strength > 20, np.clip((blue - 30) / 165, 0, 1), 0)
        return mask[:, max(0, xs.min() - 1):xs.max() + 2]
    # Белые буквы яркие во всех трёх каналах. Отсекаем блики по бокам
    # по промежуткам шире обычного пробела в игровом шрифте.
    white = np.clip((crop.min(axis=2).astype(np.float32) - 115) / 125, 0, 1)
    columns = np.flatnonzero((white > 0.5).any(axis=0))
    center = crop.shape[1] // 2
    for group in np.split(columns, np.flatnonzero(np.diff(columns) > 8) + 1):
        if group.size < 5 or not group[0] - 8 <= center <= group[-1] + 8:
            continue
        line = white[:, max(0, group[0] - 4):group[-1] + 5]
        ys = np.nonzero(line > 0.5)[0]
        if len(ys) >= 15 and np.ptp(ys) >= 4:
            return line
    return None
