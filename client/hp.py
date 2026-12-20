import os
import json
from collections import deque, Counter
from datetime import datetime, timezone
import numpy as np

from .vision import colored_name_map, rect_to_px
from .paths import APP_DIR, RES_DIR


# ============================================================================
# Анализ полоски HP
# ============================================================================
MIN_BAR_W = 32


def load_profile():
    """Эталон полоски HP, выученный по скриншотам из dataset/ (tools/build_profile.py): цвета строк
    заливки и пустой части. Отдельная калибровка не нужна."""
    for d in (APP_DIR, RES_DIR):   # файл рядом с exe имеет приоритет над вшитым
        try:
            with open(os.path.join(d, "bar_profile.json"), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return None


PROFILE = load_profile()


def match_rows(rows, prof, tol):
    """rows: (K, w, 3) — K подряд идущих строк кадра; prof: (K, 3) — эталон. -> (w,) доля совпавших строк в столбце.
    Полоска в L2 — 5 строк разного цвета (градиент), пустая часть тоже красноватая и полупрозрачная,
    поэтому сравниваем построчно с эталоном, а не ищем «красный»."""
    return (np.abs(rows.astype(np.int16, copy=False) - prof[:, None, :]).max(axis=2) <= tol).mean(axis=0)


def run_edge(col, gap=3):
    """Длина заливки: непрерывная от левого края (допуск на разрывы gap px). Самый правый пиксель этой заливки."""
    idx = np.flatnonzero(col)
    if idx.size == 0 or idx[0] > max(4, int(0.03 * len(col))):
        return 0
    edge = int(idx[0])
    for x in idx[1:]:
        if x - edge - 1 > gap:
            break
        edge = int(x)
    return edge + 1


def bar_gradient(pixels, count):
    """Проверяем перепад на третьей строке без переполнения uint8."""
    green = pixels[2:2 + count, :, 1].astype(np.int16)
    red = pixels[2:2 + count, :, 0]
    return ((pixels[1:1 + count, :, 1] - green >= 10)
            & (red - green >= 13)
            & (pixels[3:3 + count, :, 0] > red))


def dense_gradient_rows(gradient):
    """Необходимое условие для полоски шириной от 32 с плотностью >= 80%."""
    # В одном-двух блоках хотя бы 16 из 32 совпадений попадут в один блок.
    # Для n >= 3 блоков ширина >= 64*(n-2)+2, и при плотности 80%
    # среднее число совпадений на блок уже больше 16.
    h, w = gradient.shape
    if w < MIN_BAR_W:
        return np.empty(0, dtype=np.intp)
    end = w - w % 64
    blocks = gradient[:, :end].reshape(h, -1, 64).sum(axis=2, dtype=np.uint8)
    keep = (blocks >= 16).any(axis=1)
    if end < w:
        keep |= gradient[:, end:].sum(axis=1, dtype=np.uint8) >= 16
    return np.flatnonzero(keep)


def read_bar(frame, cfg, profile=None):
    """Находит полную ширину HP внутри выделения, включая незаполненную часть."""
    out = dict(state=None, pct=None, edge=0, w=0, crop=None, track_score=None, offset=0, left=0)
    prof = profile or PROFILE
    auto = not cfg.get("hp_rect")
    rect = cfg.get("hp_rect") or (0, 0, 1, 1)
    if not prof:
        return out
    fill = np.array(prof["fill"], dtype=np.int16)
    track = np.array(prof["track"], dtype=np.int16)
    K = len(fill)
    H, W = frame.shape[:2]
    x0, y0, x1, y1 = rect_to_px(rect, W, H)
    crop = frame[y0:y1, x0:x1]
    h, w = crop.shape[:2]
    if h < K or K < 4:
        return out
    tol = int(cfg.get("rgb_tol", 35))
    preview = crop[:K, :min(w, 387)] if auto else crop
    out.update(state="NO_TARGET", crop=preview, w=preview.shape[1])
    # И заливка, и пустая дорожка имеют перепад яркости на третьей строке.
    # Одна проверка цвета захватывала бы также тёмную рамку и фон.
    count = h - K + 1
    if auto:
        # При плотности >= 80% среди каждого третьего столбца остаётся
        # минимум floor(width/3) - floor(width/5) совпадений, т.е. >= 4
        # при width >= 32. Точные границы ищем по всем пикселям строки.
        sample = bar_gradient(crop[:, ::3], count)
        candidates = np.flatnonzero(sample.sum(axis=1) >= 4)
    else:
        candidates = np.arange(count)
    if not candidates.size:
        return out
    # На шумном фоне выгоднее обработать строки одним вызовом NumPy.
    gradient = None
    if candidates.size * 16 >= count:
        gradient = bar_gradient(crop, count)
        candidates = dense_gradient_rows(gradient) if auto else np.flatnonzero(gradient.sum(axis=1) >= MIN_BAR_W)
    best_score = (False, 0.0)
    for o in candidates:
        if auto and o < 15:
            continue
        rows = crop[o:o + K]
        mask = bar_gradient(rows, 1)[0] if gradient is None else gradient[o]
        if np.count_nonzero(mask) < MIN_BAR_W:
            continue
        rows = np.ascontiguousarray(rows, dtype=np.int16)
        fill_score = match_rows(rows, fill, tol)
        filled = fill_score >= 0.6
        empty = match_rows(rows, track, tol)
        # У скруглённых концов заливки совпадают только три центральные строки.
        xs = np.flatnonzero(mask & (filled | (empty >= 0.8)))
        # Пропускаем до трёх повреждённых столбцов внутри одной полоски.
        for span in np.split(xs, np.flatnonzero(np.diff(xs) > 4) + 1):
            if span.size < MIN_BAR_W:
                continue
            left, right = int(span[0]), int(span[-1]) + 1
            width = right - left
            if span.size < 0.8 * width:
                continue
            # Имя помогает отличить цель от более длинной полоски персонажа.
            # При исчезновении имени всё ещё нужно видеть пустую дорожку.
            has_name = False
            if auto:
                margin = min(24, width // 10)
                name = crop[max(0, o - 17):o - 3, left + margin:right - margin]
                has_name = colored_name_map(name) is not None
            score = (has_name, np.maximum(fill_score[span], empty[span]).sum())
            if score <= best_score:
                continue
            best_score = score
            edge = run_edge(filled[left:right])
            out.update(state="TARGET" if edge else "EMPTY", pct=100.0 * edge / width,
                       w=width, edge=edge, offset=int(o), left=left,
                       crop=crop[o:o + K, left:right],
                       track_score=float(empty[left:right].mean()) if not edge else None)
    return out


class Smoother:
    def __init__(self):
        self.buf = deque(maxlen=5)

    def clear(self):
        self.buf.clear()

    def push(self, state, pct, n):
        n = max(1, int(n))
        if self.buf.maxlen != n:
            self.buf = deque(self.buf, maxlen=n)
        self.buf.append((state, pct if pct is not None else 0.0))
        states = [s for s, _ in self.buf]
        cnt = Counter(states)
        top = max(cnt.values())
        cands = [s for s in cnt if cnt[s] == top]
        st = states[-1] if states[-1] in cands else cands[0]
        if st == "NO_TARGET":
            return st, None
        if st == "EMPTY":
            return st, 0.0
        vals = sorted(p for s, p in self.buf if s == "TARGET")
        return st, float(vals[len(vals) // 2]) if len(vals) % 2 else float((vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2)


class DeathDetector:
    """Смерть засчитывается, когда полоска пропала/опустела и это держится hold секунд, И выполнено одно из:
      1) последний надёжный HP был ниже порога thr;
      2) полоска стала EMPTY (рамка на месте, заливки нет) — HP дошло до нуля, даже если RB убили за пару кадров;
      3) HP быстро падал (не меньше fast_drop п.п. за последние 4 с) и был ниже fast_thr — RB убили быстрее,
         чем успели увидеть HP ниже порога.
    Если таргет пропал (NO_TARGET) при высоком или медленно падавшем HP — это потеря таргета, не смерть."""

    HIST_SEC = 4.0

    def __init__(self):
        self.reset()

    def reset(self):
        self.last_pct = None
        self.low_wall = None       # когда HP впервые стало ниже порога
        self.gone_since = None     # монотонное время начала пропажи (сглаженное состояние)
        self.raw_gone_wall = None  # когда впервые пропала полоска (сырые кадры)
        self._raw_gone = False
        self.raw_empty = 0         # подряд идущих сырых кадров EMPTY
        self.hist = deque()        # (время, HP%) последних кадров с целью

    def update(self, now, state, pct, raw_state, thr, hold, fast_thr=15.0, fast_drop=5.0):
        wall = datetime.now(timezone.utc)
        if raw_state == "TARGET":
            self._raw_gone = False
            self.raw_gone_wall = None
            self.raw_empty = 0
        else:
            if not self._raw_gone:
                self._raw_gone = True
                self.raw_gone_wall = wall
            if raw_state == "EMPTY" and self.last_pct is not None:
                self.raw_empty += 1   # копится, пока снова не появится заливка
        if state == "TARGET":
            self.gone_since = None
            self.last_pct = pct
            self.hist.append((now, pct))
            while self.hist and now - self.hist[0][0] > self.HIST_SEC:
                self.hist.popleft()
            if pct < thr:
                if self.low_wall is None:
                    self.low_wall = wall
            else:
                self.low_wall = None
            return None
        if self.last_pct is None:
            return None
        if self.gone_since is None:
            self.gone_since = now
        if now - self.gone_since < hold:
            return None
        lp = self.last_pct
        drop = max((p for _, p in self.hist), default=lp) - lp
        when = self.low_wall or self.raw_gone_wall or wall
        if lp < thr:
            ev = ("death", when, lp, f"HP был ниже {thr:g}%")
        elif self.raw_empty >= 2:
            ev = ("death", when, lp, "полоска опустела (HP дошло до нуля)")
        elif lp < fast_thr and drop >= fast_drop:
            ev = ("death", when, lp, f"HP быстро упал (−{drop:.0f}% за {self.HIST_SEC:g} с)")
        else:
            ev = ("lost", None, lp, "")
        self.last_pct = None
        self.low_wall = None
        self.gone_since = None
        self.hist.clear()
        self.raw_empty = 0
        return ev
