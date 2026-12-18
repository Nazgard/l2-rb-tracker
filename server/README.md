# RB Tracker — сервер (Go, onion)

```
ПК (rb_tracker.py → rb_tracker.db) ──HTTPS POST /api/v1/ingest──▶ VDS: nginx/caddy ▶ rb-server ▶ SQLite
                                                                                       ▲
                                                              браузер: GET / (страница), GET /api/v1/bosses
```

Трекер остаётся локальным и работает офлайн. Отправку делает сам трекер (фоновый поток `Syncer` в `rb_tracker.py`):
новая смерть уходит сразу, неотправленное (флаг `kills.synced` в локальной базе) дошлётся при следующем цикле.
Отправка идемпотентна, поэтому обрыв связи не страшен. Настройки — кнопка «Сервер…» в окне трекера.

## Слои (зависимости только внутрь)

| Слой | Каталог | Что внутри |
|---|---|---|
| Domain | `internal/domain` | `Boss`, `Kill`, окно респауна, состояние (`waiting/window/spawned`) |
| Application | `internal/application` | порты `BossRepository`/`KillRepository`/`Clock`, сценарии `Ingest` и `Query` |
| Infrastructure | `internal/infrastructure/sqlite` | реализация портов на SQLite (modernc, без cgo) |
| Interfaces | `internal/interfaces/httpapi` | HTTP/JSON, авторизация, страница `web/index.html` |
| Composition root | `cmd/server` | конфиг из окружения, сборка зависимостей |

## API

`POST /api/v1/ingest` — `Authorization: Bearer <токен>`; тело:

```json
{"bosses":[{"name":"Вампир","aliases":["Vampire"],"respawn_min_hours":6,"respawn_max_hours":8,"is_active":true}],
 "kills":[{"boss":"Вампир","killed_at":"2026-12-18T10:00:00+00:00","external_id":"Вампир|2026-12-18T10:00:00+00:00",
           "window_label":"win1","last_hp_pct":1.5,"source":"auto"}]}
```

Ответ: `{"bosses_upserted":1,"kills_added":1,"kills_updated":0,"kills_duplicate":0,"rejected":[]}`. Запись с уже известным `external_id` обновляется (`kills_updated`), если данные изменились.
Дубль — тот же `external_id` от того же клиента **или** смерть того же босса ближе 10 минут (второе окно/ПК увидело то же убийство).
Имя клиента берётся из токена, не из тела. Лимит: 1 МиБ и 1000 записей.

`POST /api/v1/reconcile` — «трекер главный»: тело `{"kills":[external_id…],"bosses":[имена…]}`. Сервер удаляет смерти **этого ключа**, которых нет в списке, и боссов без смертей, которых нет в списке (боссы со смертями других ключей остаются). Трекер вызывает его только после полной успешной выгрузки (кнопка «Полная синхронизация» в «Сервер…»).

Боссу можно передать `l2c_id` (id NPC на l2central.info) и `l2c_game` (`main`/`essence`/`classic`, по умолчанию `main`): на странице название босса становится ссылкой `https://l2central.info/<раздел>/npcs/<id>.html`.

`POST /api/v1/boss-image?boss=<имя>` — портрет босса: тело запроса — байты картинки (png/jpeg/gif/webp до 1 МиБ; тип определяется по содержимому, SVG не принимается). Трекер сам выгружает картинки, которые скачал с l2central (только новые и изменённые). Отдаётся как `GET /api/v1/bosses/{id}/image` с кэшированием, в списке боссов — полем `image`.

`GET /api/v1/bosses` — боссы, последняя смерть, окно респауна, состояние. `GET /api/v1/bosses/{id}/kills?limit=50` — история.
Чтение открытое; если не хотите, закройте basic-auth на уровне nginx/caddy.

## Запуск

Окружение: `RB_INGEST_KEYS` (обязательно, `имя:токен,имя2:токен2`, токен ≥ 16 символов), `RB_LISTEN` (по умолчанию `0.0.0.0:8080`), `RB_DB` (по умолчанию `data/rb.db`).

Сборка под VDS прямо с Windows:

```powershell
cd server
$env:GOOS="linux"; $env:GOARCH="amd64"; go build -o rb-server ./cmd/server; Remove-Item Env:GOOS,Env:GOARCH
```

Дальше: скопировать `rb-server` в `/opt/rb-tracker`, поднять `deploy/rb-tracker.service`, поставить перед ним nginx/caddy с TLS
(без HTTPS токен уйдёт открытым текстом). Тесты: `go test ./...`.

### Docker

```powershell
docker build -t rb-tracker-server server
docker run -d --name rb-server -p 8080:8080 -v rb-data:/data -e RB_INGEST_KEYS="home-pc:<токен>" rb-tracker-server
```

База лежит в томе `/data` (`RB_DB=/data/rb.db`). TLS по-прежнему на стороне nginx/caddy.

## Отправка с ПК

В окне трекера: **Сервер…** → включить, указать адрес (`https://rb.example.com`) и ключ из `RB_INGEST_KEYS`,
**Проверить связь**, **Сохранить**. Статус отправки виден в главном окне. Первая синхронизация зальёт всю накопленную
историю; «Отправить всё заново» повторяет это (сервер отсекает дубли).
Правка записи (двойной клик в истории или «Изменить запись») уходит на сервер и обновляет её там, дубль не создаётся.
Удаление записи (и босса вместе с его смертями) тоже передаётся: трекер запоминает удалённые записи и сообщает о них серверу в поле `deleted` (список `external_id`).
