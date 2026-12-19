import os
import json
import threading
import traceback
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime

from .catalog import l2c_cached


# ============================================================================
# Синхронизация с сервером
# ============================================================================
SYNC_BATCH = 500


class SyncError(Exception):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code   # HTTP-код ответа сервера, если он был


def sync_post(url, key, payload, timeout=15, path="/api/v1/ingest"):
    """POST на сервер. Возвращает ответ (dict) или бросает SyncError с понятным текстом."""
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SyncError("сервер отклонил ключ (401)", 401)
        raise SyncError(f"сервер ответил {e.code}", e.code)
    except urllib.error.URLError as e:
        raise SyncError(f"нет связи: {e.reason}")
    except (OSError, ValueError) as e:
        raise SyncError(f"ошибка связи: {e}")


def sync_upload_image(url, key, boss_name, data, timeout=20):
    """Портрет босса на сервер: тело — байты картинки. -> True, если сервер сохранил новую версию."""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/v1/boss-image?boss=" + urllib.parse.quote(boss_name, safe=""),
        data=data, headers={"Content-Type": "application/octet-stream", "Authorization": f"Bearer {key}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return bool(json.load(r).get("changed"))
    except urllib.error.HTTPError as e:
        raise SyncError("сервер отклонил ключ (401)" if e.code == 401 else f"сервер ответил {e.code}", e.code)
    except urllib.error.URLError as e:
        raise SyncError(f"нет связи: {e.reason}")
    except (OSError, ValueError) as e:
        raise SyncError(f"ошибка связи: {e}")


class Syncer(threading.Thread):
    """Фоновая отправка боссов и смертей на сервер. Идемпотентна: сервер отсекает повторы,
    поэтому при обрыве связи просто повторяем в следующем цикле."""

    def __init__(self, store, db):
        super().__init__(daemon=True)
        self.store, self.db = store, db
        self.stop_evt = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.status = ("off", "Синхронизация выключена")
        self.sent_bosses = None   # последний успешно отправленный список боссов
        self.full_evt = threading.Event()
        self.sent_images = {}     # имя босса -> (файл, mtime, размер) последней отправленной картинки

    def kick(self):
        self.wake.set()

    def request_full(self):
        """Полная синхронизация: сервер становится точной копией трекера (выполняется в фоновом потоке)."""
        self.full_evt.set()
        self.wake.set()

    def stop(self):
        self.stop_evt.set()
        self.wake.set()

    def get_status(self):
        with self.lock:
            return self.status

    def _set(self, kind, text):
        with self.lock:
            self.status = (kind, f"[{datetime.now().strftime('%H:%M:%S')}] {text}")

    def run(self):
        while not self.stop_evt.is_set():
            self.wake.clear()   # kick во время отправки не потеряется: следующий wait сразу вернётся
            cfg = self.store.get()
            if cfg["sync_enabled"] and cfg["sync_url"].strip() and cfg["sync_key"].strip():
                try:
                    if self.full_evt.is_set():
                        self.full_evt.clear()
                        self.full_sync(cfg)
                    else:
                        self.sync_once(cfg)
                except SyncError as e:
                    self._set("err", f"Сервер: {e}. Повторю позже.")
                except Exception as e:
                    traceback.print_exc()
                    self._set("err", f"Сервер: внутренняя ошибка ({e})")
            else:
                self.full_evt.clear()
                self._set("off", "Синхронизация выключена")
                self.sent_bosses = None
                self.sent_images = {}
            try:
                interval = float(cfg["sync_interval"])
            except (TypeError, ValueError):
                interval = 60.0
            self.wake.wait(max(10.0, min(3600.0, interval)))

    def _bosses_payload(self, game="main"):
        return [{
            "name": b["name"],
            "aliases": [a.strip() for a in (b["aliases"] or "").split(";") if a.strip()],
            "respawn_min_hours": b["respawn_min_hours"],
            "respawn_max_hours": b["respawn_max_hours"],
            "is_active": bool(b["is_active"]),
            "l2c_id": b["l2c_id"],      # id NPC на l2central.info: страница строит по нему ссылку
            "l2c_game": game,           # раздел сайта: main | essence | classic
        } for b in self.db.bosses()]

    def sync_once(self, cfg):
        url, key = cfg["sync_url"].strip(), cfg["sync_key"].strip()
        sent = rejected = deleted = 0
        first_reason = ""
        while True:
            rows = self.db.sync_pending(SYNC_BATCH)
            dels = self.db.pending_deletes(SYNC_BATCH)
            bosses = self._bosses_payload(cfg.get("l2c_game") or "main")
            if not rows and not dels and bosses == self.sent_bosses:
                break
            kills = [{
                "boss": r["boss_name"],
                "killed_at": r["killed_at"],
                # стабильный ключ записи: не меняется при правке, сервер по нему обновляет, а не дублирует
                "external_id": r["uid"],
                "window_label": r["window_label"] or "",
                "last_hp_pct": r["last_hp_pct"],
                "source": r["source"] or "",
                "note": r["note"] or "",
                "respawn_from": r["respawn_from"],
                "respawn_to": r["respawn_to"],
            } for r in rows]
            res = sync_post(url, key, {"bosses": bosses, "kills": kills, "deleted": dels})
            self.sent_bosses = bosses
            self.db.clear_deletes(dels)   # сервер удалил (или такой записи у него уже нет)
            deleted += len(dels)
            bad = {x["index"] for x in res.get("rejected", []) if x.get("kind") == "kill"}
            if not first_reason and res.get("rejected"):
                first_reason = res["rejected"][0].get("reason", "")
            self.db.mark_synced([r["id"] for i, r in enumerate(rows) if i not in bad])
            sent += len(rows) - len(bad)
            rejected += len(bad)
            if (len(rows) < SYNC_BATCH and len(dels) < SYNC_BATCH) or (len(bad) == len(rows) and not dels):
                break   # всё отправлено либо нет прогресса (остальное сервер отклоняет)
        self._push_images(url, key, cfg.get("l2c_game") or "main")
        if rejected:
            self._set("err", f"Сервер отклонил смертей: {rejected} ({first_reason})")
        elif sent or deleted:
            parts = ([f"отправлено смертей: {sent}"] if sent else []) + ([f"удалено: {deleted}"] if deleted else [])
            self._set("ok", "Сервер: " + ", ".join(parts))
        elif self.status[0] != "ok":
            self._set("ok", "Связь с сервером есть, всё отправлено")

    def boss_names_with_images(self, game):
        """Имена боссов, у которых в кэше l2central есть картинка."""
        names = []
        for b in self.db.bosses():
            cached = l2c_cached(game, b["l2c_id"]) if b["l2c_id"] else None
            if cached and cached[1]:
                names.append(b["name"])
        return names

    def _push_images(self, url, key, game):
        """Портреты боссов из кэша l2central (их скачивает сам трекер) -> сервер. Только новые и изменённые."""
        for b in self.db.bosses():
            if not b["l2c_id"]:
                continue
            cached = l2c_cached(game, b["l2c_id"])
            path = cached[1] if cached else None
            if not path:
                continue          # картинка ещё не скачана — попробуем в следующем цикле
            try:
                st = os.stat(path)
                sig = (path, st.st_mtime_ns, st.st_size)
                if self.sent_images.get(b["name"]) == sig:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            try:
                sync_upload_image(url, key, b["name"], data)
            except SyncError as e:
                if e.code in (400, 413):
                    self.sent_images[b["name"]] = sig     # сервер не принимает эту картинку — не долбим повторно
                    continue
                if e.code in (404, 405):
                    continue      # босса ещё нет на сервере либо сервер старый (без картинок)
                raise
            self.sent_images[b["name"]] = sig

    def full_sync(self, cfg):
        """Трекер — главная система: выгружает ВСЁ и удаляет на сервере то, чего нет в трекере.
        Удаление идёт только после успешной выгрузки: при любой ошибке сети на сервере ничего не пропадёт."""
        url, key = cfg["sync_url"].strip(), cfg["sync_key"].strip()
        self._set("run", "Полная синхронизация: выгружаю всё…")
        self.db.reset_sync()
        self.db.clear_all_deletes()     # итоговая чистка ниже покрывает и удалённые ранее записи
        self.sent_bosses = None
        self.sent_images = {}
        self.sync_once(cfg)
        unsent = len(self.db.sync_pending(1))
        try:
            res = sync_post(url, key, {"kills": self.db.all_uids(), "bosses": [b["name"] for b in self.db.bosses()],
                                       "images": self.boss_names_with_images(cfg.get("l2c_game") or "main")},
                            timeout=60, path="/api/v1/reconcile")
        except SyncError as e:
            if e.code in (404, 405):   # старый сервер: такого адреса нет
                raise SyncError("сервер не поддерживает полную синхронизацию — обновите сервер (данные выгружены, "
                                "ничего не удалено)")
            raise
        text = (f"Полная синхронизация завершена. Удалено на сервере: смертей {res.get('kills_deleted', 0)}, "
                f"боссов {res.get('bosses_deleted', 0)}, картинок {res.get('images_deleted', 0)}.")
        if unsent:
            self._set("err", text + " Часть смертей сервер отклонил (на сервере они не появились).")
        else:
            self._set("ok", text)
