# -*- coding: utf-8 -*-
"""
RB Tracker — фиксирует время смерти рейд-босса в Lineage 2 по полоске HP в окне цели.

Программа ТОЛЬКО смотрит на картинку окна (как скриншот). Память клиента не читает,
пакеты не шлёт, клавиши и мышь не нажимает.

Запуск:  python rb_tracker.py [путь_к_config.json]
"""
import ctypes
import os
import sys

# Поиск HP использует поэлементные операции NumPy. Пул BLAS в каждом
# процессе только резервирует память. Задаём до первого импорта NumPy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


# --- DPI awareness: ДО создания любых окон, иначе при масштабе 125–150% координаты поплывут ---
def _enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

if __name__ == "__main__":
    # В оконном EXE multiprocessing пишет ошибки в отсутствующий stderr.
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from multiprocessing import freeze_support
    freeze_support()
    from client.app import main
    main()
