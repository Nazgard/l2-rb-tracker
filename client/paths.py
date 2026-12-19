import sys
import os


if getattr(sys, "frozen", False):   # exe: данные пользователя (конфиг, база) — рядом с exe
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)   # ресурсы, вшитые в exe
else:
    APP_DIR = RES_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_NAME = "RB Tracker"
