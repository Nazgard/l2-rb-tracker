# -*- coding: utf-8 -*-
"""
RB Tracker — фиксирует время смерти рейд-босса в Lineage 2 по полоске HP в окне цели.

Программа ТОЛЬКО смотрит на картинку окна (как скриншот). Память клиента не читает,
пакеты не шлёт, клавиши и мышь не нажимает.

Запуск:  python rb_tracker.py [путь_к_config.json]
"""
import ctypes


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

from client.app import main


if __name__ == "__main__":
    main()
