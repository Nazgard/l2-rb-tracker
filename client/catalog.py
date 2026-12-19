import sys
import os
import json
import time
import re
import io
import urllib.request
import urllib.parse
import urllib.error
from PIL import Image, ImageTk

from .paths import APP_DIR, APP_NAME


# ============================================================================
# l2central.info: имя и картинка босса по id NPC
# ============================================================================
L2C_HOST = "https://l2central.info"
L2C_GAMES = ("main", "essence", "classic")
L2C_DIR = os.path.join(APP_DIR, "l2c_cache")
_L2C_NAME_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
_L2C_IMG_RE = re.compile(r'<div class="preview">\s*<img[^>]*?src="([^"]+)"', re.S)


def _l2c_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def l2c_cached(game, npc_id):
    """-> (имя, путь к картинке или None) из кэша либо None."""
    meta = os.path.join(L2C_DIR, f"{game}_{npc_id}.json")
    try:
        with open(meta, "r", encoding="utf-8") as f:
            name = json.load(f)["name"]
    except Exception:
        return None
    img = os.path.join(L2C_DIR, f"{game}_{npc_id}.img")
    return name, (img if os.path.exists(img) else None)


_L2C_JS = """(() => {
  const h = document.querySelector('h1'); const im = document.querySelector('.preview img');
  return h ? JSON.stringify({name: h.textContent.trim(), img: im ? im.src : ''}) : '';
})()"""


def l2c_browser_main(game, npc_id, out_path):
    """Режим «--l2c-browser»: встроенный браузер (WebView2) открывает страницу и отдаёт имя и адрес картинки в out_path."""
    import webview
    url = f"{L2C_HOST}/{game}/npcs/{int(npc_id)}.html"
    win = webview.create_window("l2central", url, width=900, height=650, hidden=True)

    def work():
        deadline, seen = time.time() + 25, None
        try:
            while time.time() < deadline:
                time.sleep(0.5)
                try:
                    r = win.evaluate_js(_L2C_JS)
                except Exception:
                    continue
                if r:
                    seen = json.loads(r)
                    if seen["img"] or time.time() > deadline - 20:   # картинка подгрузилась (или ждали достаточно)
                        break
            if seen:
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(seen, f, ensure_ascii=False)
        finally:
            win.destroy()
    webview.start(work)


def _l2c_via_browser(game, npc_id, timeout=40):
    """Запасной путь: страницу открывает встроенный браузер в отдельном процессе -> (имя, url картинки)."""
    import subprocess
    import tempfile
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.remove(out)
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd.append(os.path.join(APP_DIR, "rb_tracker.py"))
    cmd.extend(["--l2c-browser", game, str(int(npc_id)), out])
    try:
        subprocess.run(cmd, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(out, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        raise ValueError("встроенный браузер не смог открыть страницу (нет сети, неверный id или не установлен pywebview/WebView2)")
    finally:
        if os.path.exists(out):
            os.remove(out)
    return d["name"], d.get("img") or ""


def l2c_fetch(game, npc_id, timeout=10):
    """Получает имя и картинку NPC, кэширует -> (имя, путь к картинке или None). Бросает исключение при ошибке.
    Сначала обычный запрос; если сайт отдал пустую страницу — открывает её во встроенном браузере."""
    if game not in L2C_GAMES:
        game = "main"
    name, img_url = "", ""
    try:
        html = _l2c_get(f"{L2C_HOST}/{game}/npcs/{int(npc_id)}.html", timeout).decode("utf-8", "replace")
    except Exception:
        html = ""
    m = _L2C_NAME_RE.search(html)
    if m:
        name = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        mi = _L2C_IMG_RE.search(html)
        img_url = mi.group(1) if mi else ""
    if not name and not html.strip():
        name, img_url = _l2c_via_browser(game, npc_id)
    if not name:
        raise ValueError("не удалось найти имя на странице (неверный id?)")
    name = name.replace("&amp;", "&").replace("&#039;", "'").replace("&quot;", '"')
    os.makedirs(L2C_DIR, exist_ok=True)
    img_path = os.path.join(L2C_DIR, f"{game}_{npc_id}.img")
    if img_url:
        try:
            data = _l2c_get(urllib.parse.urljoin(L2C_HOST + "/", img_url), timeout)
            Image.open(io.BytesIO(data)).verify()
            with open(img_path, "wb") as f:
                f.write(data)
        except Exception:
            pass   # без картинки обойдёмся
    with open(os.path.join(L2C_DIR, f"{game}_{npc_id}.json"), "w", encoding="utf-8") as f:
        json.dump({"name": name}, f, ensure_ascii=False)
    return name, (img_path if os.path.exists(img_path) else None)


def l2c_thumb(path, size):
    """Картинка из кэша, вписанная в size x size -> PhotoImage или None."""
    try:
        im = Image.open(path).convert("RGBA")
        im.thumbnail((size, size))
        return ImageTk.PhotoImage(im)
    except Exception:
        return None
