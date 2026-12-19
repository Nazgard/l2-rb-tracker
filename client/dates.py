import re
from datetime import datetime, timedelta, timezone


# ============================================================================
# Время
# ============================================================================
def utc_iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    return datetime.fromisoformat(s)


def local_str(dt, fmt="%d.%m.%Y %H:%M:%S"):
    return dt.astimezone().strftime(fmt)


def fmt_td(seconds):
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}д " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


def parse_manual_time(text):
    """'' -> сейчас; 'ЧЧ:ММ'; 'ДД.ММ ЧЧ:ММ'; 'ДД.ММ.ГГГГ ЧЧ:ММ'. Возвращает aware-datetime (локальный)."""
    now = datetime.now().astimezone()
    text = text.strip()
    if not text:
        return now
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", text)
    if m:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if dt > now + timedelta(minutes=1):
            dt -= timedelta(days=1)
        return dt
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(\d{1,2}):(\d{2})", text)
    if m:
        day, mon, year, hh, mm = m.groups()
        y = int(year) if year else now.year
        dt = now.replace(year=y, month=int(mon), day=int(day), hour=int(hh), minute=int(mm),
                         second=0, microsecond=0)
        if not year and dt > now + timedelta(minutes=1):
            dt = dt.replace(year=y - 1)
        return dt
    raise ValueError("Формат: ЧЧ:ММ или ДД.ММ ЧЧ:ММ (пусто — сейчас)")
