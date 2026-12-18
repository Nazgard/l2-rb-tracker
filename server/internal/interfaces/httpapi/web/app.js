"use strict";
const LABEL = { unknown: "нет данных", waiting: "ждем респ", window: "окно респауна", spawned: "должен стоять" };
const ORDER = { window: 0, waiting: 1, spawned: 2, unknown: 3 };
const $ = id => document.getElementById(id);
const CENTRAL_HOST = "https://l2central.info";
const CENTRAL_GAMES = ["main", "essence", "classic"];

let bosses = [];

// ---- утилиты ----
const fmtDT = d => new Date(d).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });

function dur(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
  if (d) return `${d} д ${h} ч`;
  if (h) return `${h} ч ${String(m).padStart(2, "0")} мин`;
  return `${m} мин ${String(sec).padStart(2, "0")} с`;
}

// Состояние считаем в браузере по текущему времени, чтобы таймеры шли между опросами.
function stateOf(b, now) {
  if (!b.respawn_from) return "unknown";
  if (now < Date.parse(b.respawn_from)) return "waiting";
  if (now <= Date.parse(b.respawn_to)) return "window";
  return "spawned";
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

// ---- карточка ----
const portraits = new Map(); // id -> <img>
const cards = new Map(); // id -> <div>; переиспользуем узлы, чтобы не пересоздавать DOM каждую секунду

function card(b, now) {
  const st = stateOf(b, now);
  let c = cards.get(b.id);
  if (!c) { c = el("div"); c.dataset.id = b.id; cards.set(b.id, c); }
  c.className = `card ${st}`;
  c.replaceChildren();

  const top = el("div", "row");
  let name;
  if (Number.isInteger(b.l2c_id) && b.l2c_id > 0) {   // страница босса на Централе
    const game = CENTRAL_GAMES.includes(b.l2c_game) ? b.l2c_game : "main";
    name = el("a", "name", b.name);
    name.href = `${CENTRAL_HOST}/${game}/npcs/${b.l2c_id}.html`;
    name.target = "_blank";
    name.rel = "noopener noreferrer";
  } else {
    name = el("span", "name", b.name);
  }
  top.append(name, el("span", "badge", LABEL[st]));
  if (b.image) {   // портрет босса (его присылает трекер)
    let img = portraits.get(b.id);
    if (!img || img.dataset.src !== b.image) {   // элемент переиспользуем, иначе картинка мигает при перерисовке
      img = el("img", "portrait");
      img.dataset.src = b.image;
      img.src = b.image;
      img.alt = "";
      img.onerror = () => { img.dataset.failed = "1"; img.remove(); };
      portraits.set(b.id, img);
    }
    if (!img.dataset.failed) top.prepend(img);
  }

  let big = "—", sub = "Смертей пока нет";
  if (b.last_kill) {
    const killed = Date.parse(b.last_kill.killed_at);
    sub = `Убит ${fmtDT(killed)} (${dur(now - killed)} назад)`;
  }
  if (st === "waiting") big = "через " + dur(Date.parse(b.respawn_from) - now);
  else if (st === "window") big = "ещё " + dur(Date.parse(b.respawn_to) - now);
  else if (st === "spawned") big = "+" + dur(now - Date.parse(b.respawn_to));

  c.append(top, el("div", "big", big));

  if (b.last_kill && b.respawn_from) {
    const t0 = Date.parse(b.last_kill.killed_at), t1 = Date.parse(b.respawn_from), t2 = Date.parse(b.respawn_to);
    const span = Math.max(t2 - t0, 1), pct = x => Math.min(100, Math.max(0, (x - t0) / span * 100));
    const bar = el("div", "bar");
    const win = el("div", "win");
    win.style.left = pct(t1) + "%"; win.style.right = (100 - pct(t2)) + "%";
    const fill = el("div", "fill");
    fill.style.width = pct(now) + "%";
    const nowEl = el("div", "now");
    nowEl.style.left = `calc(${pct(now)}% - 1px)`;
    bar.append(fill, win, nowEl);
    c.append(bar, el("div", "sub", t1 === t2 ? `Респ: ${fmtDT(t1)}` : `Респ: ${fmtDT(t1)} – ${fmtDT(t2)}`));
  }
  c.append(el("div", "sub", sub));
  return c;
}

function render() {
  const now = Date.now();
  const grid = $("grid");
  const list = bosses
    .map(b => ({ b, st: stateOf(b, now) }))
    .sort((x, y) => ORDER[x.st] - ORDER[y.st] ||
      (Date.parse(x.b.respawn_from) || 0) - (Date.parse(y.b.respawn_from) || 0) ||
      x.b.name.localeCompare(y.b.name));
  if (!list.length) {
    grid.replaceChildren(el("p", "empty", "Боссов пока нет"));
    return;
  }
  const nodes = list.map(x => card(x.b, now));
  // Узлы трогаем, только если изменился состав или порядок.
  const same = grid.children.length === nodes.length && nodes.every((n, i) => grid.children[i] === n);
  if (!same) grid.replaceChildren(...nodes);
}

// ---- загрузка ----
let loading = false;
async function load() {
  if (loading) return;
  loading = true;
  try {
    const r = await fetch("/api/v1/bosses", { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    bosses = await r.json();
    // Убираем узлы боссов, которых больше нет на сервере (например, после полной синхронизации).
    const ids = new Set(bosses.map(b => b.id));
    for (const m of [cards, portraits]) for (const id of m.keys()) if (!ids.has(id)) m.delete(id);
    $("banner").hidden = true;
    $("upd").textContent = "Обновлено " + new Date().toLocaleTimeString("ru-RU");
    render();
  } catch (e) {
    $("banner").textContent = "Не удалось получить данные: " + e.message;
    $("banner").hidden = false;
  } finally {
    loading = false;
  }
}

load();
setInterval(load, 10000);   // данные с сервера
setInterval(render, 1000);  // живые таймеры
// Фоновые вкладки браузер замораживает: при возврате сразу тянем свежие данные.
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
window.addEventListener("focus", load);
window.addEventListener("online", load);
