import asyncio, html, logging, os, sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
import zxingcpp
from PIL import Image
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup)
from dotenv import load_dotenv

from foods import FOODS

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_ID = int(os.environ["ALLOWED_ID"])
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
DEFAULT_GOAL = int(os.getenv("WATER_GOAL", "2000"))
REMIND_HOURS = {int(h) for h in os.getenv("REMIND_HOURS", "10,12,14,16,18,20").split(",") if h.strip()}
WATER = "💧 Вода"
MINE = "🗂 Мои продукты"
UA = {"User-Agent": "PersonalCalorieBot/1.0"}

CALC, ADD, STATS = "🍽 Посчитать калории", "➕ Добавить продукт", "📊 Статистика"
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text=CALC), KeyboardButton(text=WATER)],
    [KeyboardButton(text=MINE), KeyboardButton(text=ADD)],
    [KeyboardButton(text=STATS)]])

DB_PATH = os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
logging.warning("База данных: %s", DB_PATH)
db = sqlite3.connect(DB_PATH)
db.executescript("""
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, name TEXT, key TEXT UNIQUE, kcal REAL, p REAL, f REAL, c REAL);
CREATE TABLE IF NOT EXISTS diary(
  id INTEGER PRIMARY KEY, day TEXT, name TEXT, grams REAL, kcal REAL, p REAL, f REAL, c REAL);
CREATE TABLE IF NOT EXISTS water(id INTEGER PRIMARY KEY, day TEXT, ml INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
""")


def today_str():
    return datetime.now(TZ).date().isoformat()


def water_goal():
    row = db.execute("SELECT value FROM settings WHERE key='goal'").fetchone()
    return int(row[0]) if row else DEFAULT_GOAL


def water_total():
    return db.execute("SELECT COALESCE(SUM(ml),0) FROM water WHERE day=?", (today_str(),)).fetchone()[0]


def water_text():
    return f"💧 За день выпито {water_total()}/{water_goal()} мл"


def water_kb():
    add = [InlineKeyboardButton(text=f"+{v} мл", callback_data=f"water:{v}") for v in (200, 300, 500)]
    undo = InlineKeyboardButton(text="↩️ Отменить последнее", callback_data="water:undo")
    return InlineKeyboardMarkup(inline_keyboard=[add, [undo]])


# Миграция: помечаем свои продукты (всё, чего нет в базовом списке)
if "mine" not in [r[1] for r in db.execute("PRAGMA table_info(products)")]:
    base = {" ".join(f[0].lower().replace("ё", "е").split()) for f in FOODS}
    with db:
        db.execute("ALTER TABLE products ADD COLUMN mine INTEGER NOT NULL DEFAULT 0")
        for pid, key in db.execute("SELECT id,key FROM products").fetchall():
            if key not in base:
                db.execute("UPDATE products SET mine=1 WHERE id=?", (pid,))


class S(StatesGroup):
    goal = State()
    dish_name = State()
    dish_weight = State()
    rename = State()
    rebju = State()
    search = State()
    grams = State()
    name = State()
    bju = State()


def norm(s: str) -> str:
    return " ".join(s.lower().replace("ё", "е").split())


def save_product(name, kcal, p, f, c, overwrite=True):
    verb = "REPLACE" if overwrite else "IGNORE"
    with db:
        db.execute(f"INSERT OR {verb} INTO products(name,key,kcal,p,f,c) VALUES(?,?,?,?,?,?)",
                   (name, norm(name), kcal, p, f, c))


def setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


GOAL_PROMPT = ("Какая у тебя дневная цель? Напиши калории (например, 2000) "
               "или 4 числа: ккал белки жиры углеводы. Изменить потом: /goal")


def goal_text(total):
    goal = setting("kcal_goal")
    if not goal:
        return "Цель не задана: /goal"
    values = [float(x) for x in goal.split()]
    left = values[0] - total[0]
    text = f"🎯 Цель {values[0]:.0f} ккал, " + (f"осталось {left:.0f}" if left >= 0 else f"выше на {-left:.0f}")
    if len(values) == 4:
        text += "\nБ {:.0f}/{:.0f} · Ж {:.0f}/{:.0f} · У {:.0f}/{:.0f}".format(
            total[1], values[1], total[2], values[2], total[3], values[3])
    return text


def recent_kb():
    rows = db.execute("SELECT id,name,grams FROM diary WHERE id IN "
                      "(SELECT MAX(id) FROM diary GROUP BY name) ORDER BY id DESC LIMIT 6").fetchall()
    kb = [[InlineKeyboardButton(text=f"{n[:40]} · {g:g} г", callback_data=f"again:{i}")] for i, n, g in rows]
    return InlineKeyboardMarkup(inline_keyboard=kb) if kb else None


def entries_kb():
    rows = db.execute("SELECT id,name,grams FROM diary WHERE day=? ORDER BY id DESC LIMIT 30",
                      (today_str(),)).fetchall()
    kb = [[InlineKeyboardButton(text=f"🗑 {n[:40]} · {g:g} г", callback_data=f"rm:{i}")] for i, n, g in rows]
    return InlineKeyboardMarkup(inline_keyboard=kb) if kb else None


async def send_backup(bot: Bot):
    path = DB_PATH + ".backup"
    copy = sqlite3.connect(path)
    db.backup(copy)
    copy.close()
    await bot.send_document(ALLOWED_ID, FSInputFile(path, filename=f"bot-{today_str()}.db"),
                            caption="Резервная копия дневника. Не удаляй это сообщение.")
    set_setting("backup", today_str())
    os.remove(path)


def mark_mine(name):
    with db:
        db.execute("UPDATE products SET mine=1 WHERE key=?", (norm(name),))


def get_product(pid):
    return db.execute("SELECT name,kcal,p,f,c FROM products WHERE id=?", (pid,)).fetchone()


def card(name, kcal, p, f, c):
    return f"<b>{html.escape(name)}</b>\nНа 100 г: {kcal:.0f} ккал, Б {p:g} · Ж {f:g} · У {c:g}"


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def mine_kb(page=0):
    rows = db.execute("SELECT id,name FROM products WHERE mine=1 ORDER BY key").fetchall()
    page = max(0, min(page, max(len(rows) - 1, 0) // 8))
    kb = [[btn(name[:55], f"p:{pid}")] for pid, name in rows[page * 8:page * 8 + 8]]
    nav = ([btn("◀️", f"my:{page - 1}")] if page else []) + \
          ([btn("▶️", f"my:{page + 1}")] if (page + 1) * 8 < len(rows) else [])
    return InlineKeyboardMarkup(inline_keyboard=[[btn("🍲 Собрать блюдо", "dish:new")]] + kb + ([nav] if nav else []))


def product_kb(pid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🍽 Съела сейчас", f"eat:{pid}")],
        [btn("✏️ Название", f"ren:{pid}"), btn("✏️ КБЖУ", f"bju:{pid}")],
        [btn("🗑 Удалить", f"del:{pid}"), btn("⬅️ К списку", "my:0")]])


def search_local(query):
    words = norm(query).split()
    if not words:
        return []
    where = " AND ".join("instr(key, ?) > 0" for _ in words)
    return db.execute(f"SELECT name,kcal,p,f,c FROM products WHERE {where} "
                      "ORDER BY length(name) LIMIT 8", words).fetchall()


def parse_off(item):
    n = item.get("nutriments") or {}
    name = item.get("product_name_ru") or item.get("product_name")
    brand = item.get("brands")
    if isinstance(brand, list):
        brand = ", ".join(brand)
    values = [n.get(k) for k in ("energy-kcal_100g", "proteins_100g", "fat_100g", "carbohydrates_100g")]
    if not isinstance(name, str) or not name or any(v is None for v in values):
        return None
    if brand:
        name = f"{name} ({brand})"
    return (name[:80], *map(float, values))


async def search_off(query):
    """Open Food Facts: штрихкод или поиск по названию. None = сервис недоступен."""
    fields = "product_name,product_name_ru,brands,nutriments"
    try:
        async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=15)) as s:
            if query.isdigit() and len(query) >= 8:
                url = f"https://world.openfoodfacts.org/api/v2/product/{query}.json"
                async with s.get(url, params={"fields": fields}) as r:
                    if r.status == 404:
                        return []
                    r.raise_for_status()
                    data = await r.json()
                items = [data.get("product") or {}]
            else:
                params = {"q": query, "langs": "ru", "page_size": "15", "fields": fields}
                async with s.get("https://search.openfoodfacts.org/search", params=params) as r:
                    r.raise_for_status()
                    items = (await r.json()).get("hits", [])
        return [x for x in map(parse_off, items) if x][:8]
    except Exception:
        logging.exception("Open Food Facts error")
        return None


def number(text):
    value = float(text.strip().replace(",", "."))
    if not 0 <= value <= 10000:
        raise ValueError
    return value


def results_kb(items, online):
    rows = [[InlineKeyboardButton(text=f"{x[0][:45]} · {x[1]:.0f} ккал", callback_data=f"pick:{i}")]
            for i, x in enumerate(items)]
    if not online:
        rows.append([InlineKeyboardButton(text="🌐 Искать в Open Food Facts", callback_data="online")])
    rows.append([InlineKeyboardButton(text="➕ Добавить вручную", callback_data="manual")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_results(msg: Message, state: FSMContext, query: str, online: bool):
    items = [] if online else search_local(query)
    if not items:
        online = True
        items = await search_off(query)
    failed = items is None
    items = items or []
    await state.update_data(query=query, items=items)
    if failed:
        text = "Справочник сейчас не отвечает. Попробуй позже или добавь вручную."
    elif items:
        text = "Выбери продукт (цифры на 100 г):"
    else:
        text = "Ничего не нашла. Напиши по-другому или добавь вручную."
    await msg.answer(text, reply_markup=results_kb(items, online))


dp = Dispatcher()


@dp.update.outer_middleware()
async def only_owner(handler, event, data):
    user = data.get("event_from_user")
    chat = data.get("event_chat")
    if user and user.id == ALLOWED_ID and (chat is None or chat.type == "private"):
        return await handler(event, data)
    return None  # всех остальных молча игнорируем


@dp.message(Command("start", "cancel"))
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Привет! Выбирай кнопку 👇", reply_markup=MENU)


@dp.message(F.text == CALC)
async def calc(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(S.search)
    await m.answer("Напиши название продукта, цифры штрихкода или пришли его фото:")
    if recent_kb():
        await m.answer("Или повтори недавнее (запишется сразу):", reply_markup=recent_kb())


@dp.message(F.text == WATER)
async def water(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(water_text() + "\n\nИзменить норму: /norm 1800", reply_markup=water_kb())


@dp.message(Command("norm"))
async def set_norm(m: Message):
    parts = m.text.split()
    if len(parts) != 2 or not parts[1].isdecimal() or not 500 <= int(parts[1]) <= 5000:
        return await m.answer("Напиши так: /norm 1800 (от 500 до 5000 мл)")
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES('goal', ?)", (parts[1],))
    await m.answer(water_text())


@dp.callback_query(F.data.startswith("water:"))
async def water_button(cb: CallbackQuery):
    value = cb.data.split(":")[1]
    with db:
        if value == "undo":
            db.execute("DELETE FROM water WHERE id=(SELECT MAX(id) FROM water WHERE day=?)", (today_str(),))
        else:
            db.execute("INSERT INTO water(day,ml) VALUES(?,?)", (today_str(), int(value)))
    await cb.answer("Готово")
    await cb.message.answer(water_text(), reply_markup=water_kb())


@dp.message(F.text == MINE)
async def my_list(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Твои продукты и блюда:", reply_markup=mine_kb())


@dp.callback_query(F.data.regexp(r"^(my|p|eat|ren|bju|del|delok):\d+$"))
async def my_actions(cb: CallbackQuery, state: FSMContext):
    action, num = cb.data.split(":")
    num = int(num)
    await cb.answer()
    await state.clear()
    if action == "my":
        return await cb.message.edit_text("Твои продукты и блюда:",
                                          reply_markup=mine_kb(num))
    item = get_product(num)
    if not item:
        return await cb.message.answer("Этого продукта уже нет, открой список заново.")
    if action == "p":
        await cb.message.edit_text(card(*item), reply_markup=product_kb(num))
    elif action == "eat":
        await state.set_state(S.grams)
        await state.update_data(product=list(item))
        await cb.message.answer(card(*item) + "\n\nСколько граммов?")
    elif action == "ren":
        await state.set_state(S.rename)
        await state.update_data(pid=num)
        await cb.message.answer("Напиши новое название:")
    elif action == "bju":
        await state.set_state(S.rebju)
        await state.update_data(pid=num)
        await cb.message.answer("Напиши на 100 г: ккал белки жиры углеводы")
    elif action == "del":
        await cb.message.edit_text(f"Удалить «{html.escape(item[0])}»?",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                       btn("Да, удалить", f"delok:{num}"), btn("Отмена", f"p:{num}")]]))
    elif action == "delok":
        with db:
            db.execute("DELETE FROM products WHERE id=?", (num,))
        await cb.message.edit_text("Удалено ✅", reply_markup=mine_kb())


@dp.message(S.rename, F.text)
async def rename(m: Message, state: FSMContext):
    pid = (await state.get_data())["pid"]
    name = m.text.strip()[:80]
    try:
        with db:
            db.execute("UPDATE products SET name=?, key=? WHERE id=?", (name, norm(name), pid))
    except sqlite3.IntegrityError:
        return await m.answer("Такое название уже есть, напиши другое.")
    await state.clear()
    item = get_product(pid)
    if item:
        await m.answer(card(*item), reply_markup=product_kb(pid))


@dp.message(S.rebju, F.text)
async def rebju(m: Message, state: FSMContext):
    try:
        kcal, p, f, c = map(number, m.text.split())
        if kcal > 900 or p + f + c > 100.5:
            raise ValueError
    except ValueError:
        return await m.answer("Нужно 4 числа на 100 г: ккал белки жиры углеводы")
    pid = (await state.get_data())["pid"]
    with db:
        db.execute("UPDATE products SET kcal=?, p=?, f=?, c=? WHERE id=?", (kcal, p, f, c, pid))
    await state.clear()
    item = get_product(pid)
    if item:
        await m.answer(card(*item), reply_markup=product_kb(pid))


@dp.callback_query(F.data.startswith("dish:"))
async def dish_actions(cb: CallbackQuery, state: FSMContext):
    action = cb.data.split(":")[1]
    await cb.answer()
    if action == "new":
        await state.clear()
        await state.set_state(S.dish_name)
        return await cb.message.answer("Как назовём блюдо?")
    if action == "cancel":
        await state.clear()
        return await cb.message.answer("Отменила.")
    dish = (await state.get_data()).get("dish")
    if not dish or not dish["parts"]:
        return await cb.message.answer("Нет ингредиентов, начни блюдо заново.")
    raw = sum(x[1] for x in dish["parts"])
    await state.set_state(S.dish_weight)
    await cb.message.answer(f"Сколько весит готовое блюдо в граммах? Сырые ингредиенты: {raw:g} г.\n"
                            "Взвесь без кастрюли. Если вес не менялся, напиши это же число.")


@dp.message(S.dish_name, F.text)
async def dish_name(m: Message, state: FSMContext):
    name = m.text.strip()[:80]
    if db.execute("SELECT 1 FROM products WHERE key=?", (norm(name),)).fetchone():
        return await m.answer("Такое название уже есть, напиши другое.")
    await state.update_data(dish={"name": name, "parts": []})
    await state.set_state(S.search)
    await m.answer("Напиши первый ингредиент (или пришли фото штрихкода):")


@dp.message(S.dish_weight, F.text)
async def dish_weight(m: Message, state: FSMContext):
    dish = (await state.get_data())["dish"]
    try:
        weight = number(m.text)
        if weight == 0:
            raise ValueError
        per100 = [sum(x[i] for x in dish["parts"]) * 100 / weight for i in range(2, 6)]
        if per100[0] > 900 or sum(per100[1:]) > 100.5:
            raise ValueError
    except ValueError:
        return await m.answer("Проверь вес и напиши его числом в граммах.")
    per100 = [round(v, 1) for v in per100]
    save_product(dish["name"], *per100)
    mark_mine(dish["name"])
    await state.clear()
    pid = db.execute("SELECT id FROM products WHERE key=?", (norm(dish["name"]),)).fetchone()[0]
    await m.answer("Блюдо сохранено ✅\n\n" + card(dish["name"], *per100), reply_markup=product_kb(pid))


@dp.message(Command("goal"))
async def goal_cmd(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(S.goal)
    await m.answer(GOAL_PROMPT)


@dp.message(Command("backup"))
async def backup_cmd(m: Message, bot: Bot):
    await send_backup(bot)


@dp.message(S.goal, F.text)
async def goal_save(m: Message, state: FSMContext):
    try:
        values = [number(x) for x in m.text.split()]
        if len(values) not in (1, 4):
            raise ValueError
    except ValueError:
        return await m.answer(GOAL_PROMPT)
    if not 1200 <= values[0] <= 5000:
        return await m.answer("Я принимаю цель от 1200 до 5000 ккал. Если врач назначил другую, "
                              "лучше вести её под его контролем.")
    set_setting("kcal_goal", " ".join(f"{v:g}" for v in values))
    await state.clear()
    await m.answer("Цель сохранила ✅", reply_markup=MENU)


@dp.callback_query(F.data.startswith("again:"))
async def again(cb: CallbackQuery):
    row = db.execute("SELECT name,grams,kcal,p,f,c FROM diary WHERE id=?",
                     (int(cb.data.split(":")[1]),)).fetchone()
    if not row:
        return await cb.answer("Записи уже нет", show_alert=True)
    name, g, *vals = row
    with db:
        db.execute("INSERT INTO diary(day,name,grams,kcal,p,f,c) VALUES(?,?,?,?,?,?,?)",
                   (today_str(), name, g, *vals))
    await cb.answer()
    await cb.message.answer(f"Записала ✅ {html.escape(name)}, {g:g} г: {vals[0]:.0f} ккал")


@dp.callback_query(F.data == "entries")
async def entries(cb: CallbackQuery):
    await cb.answer()
    await cb.message.answer("Нажми на запись, чтобы удалить:", reply_markup=entries_kb())


@dp.callback_query(F.data.startswith("rm:"))
async def remove_entry(cb: CallbackQuery):
    with db:
        db.execute("DELETE FROM diary WHERE id=?", (int(cb.data.split(":")[1]),))
    await cb.answer("Удалено")
    await cb.message.edit_reply_markup(reply_markup=entries_kb())


@dp.message(F.text == ADD)
async def add(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(S.name)
    await m.answer("Название нового продукта?")


@dp.message(F.text == STATS)
async def stats(m: Message, state: FSMContext):
    await state.clear()
    today = datetime.now(TZ).date()
    rows = db.execute("SELECT name,grams,kcal,p,f,c FROM diary WHERE day=? ORDER BY id",
                      (today.isoformat(),)).fetchall()
    lines = ["<b>Сегодня</b>"]
    lines += [f"• {html.escape(r[0])}, {r[1]:g} г: {r[2]:.0f} ккал" for r in rows] or ["Пока пусто"]
    total = [sum(r[i] for r in rows) for i in range(2, 6)]
    lines.append("\n<b>Итого:</b> {:.0f} ккал\nБ {:.1f} · Ж {:.1f} · У {:.1f}".format(*total))
    lines.append(goal_text(total))
    lines.append(water_text())
    week = db.execute("SELECT day, SUM(kcal) FROM diary WHERE day>=? GROUP BY day ORDER BY day",
                      ((today - timedelta(days=6)).isoformat(),)).fetchall()
    if week:
        lines.append("\n<b>За 7 дней</b>")
        lines += [f"{d[8:]}.{d[5:7]}: {k:.0f} ккал" for d, k in week]
        lines.append(f"Среднее за записанные дни: {sum(k for _, k in week) / len(week):.0f} ккал")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✏️ Удалить записи за сегодня", callback_data="entries")]]) if rows else None
    await m.answer("\n".join(lines)[-4000:] if len(rows) > 60 else "\n".join(lines), reply_markup=kb)


@dp.callback_query(F.data == "undo")
async def undo(cb: CallbackQuery):
    with db:
        cur = db.execute("DELETE FROM diary WHERE id=(SELECT MAX(id) FROM diary WHERE day=?)",
                         (datetime.now(TZ).date().isoformat(),))
    await cb.answer("Удалено" if cur.rowcount else "Нечего удалять")
    await cb.message.edit_reply_markup(reply_markup=None)


@dp.callback_query(F.data == "online")
async def online(cb: CallbackQuery, state: FSMContext):
    await cb.answer("Ищу…")
    query = (await state.get_data()).get("query")
    if query:
        await show_results(cb.message, state, query, online=True)


@dp.callback_query(F.data == "manual")
async def manual(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(S.name)
    await cb.message.answer("Название нового продукта?")


@dp.callback_query(F.data.startswith("pick:"))
async def pick(cb: CallbackQuery, state: FSMContext):
    items = (await state.get_data()).get("items", [])
    i = int(cb.data.split(":")[1])
    if i >= len(items):
        return await cb.answer("Список устарел, поищи заново", show_alert=True)
    name, kcal, p, f, c = items[i]
    await cb.answer()
    await state.update_data(product=items[i])
    await state.set_state(S.grams)
    await cb.message.answer(f"<b>{html.escape(name)}</b>\nНа 100 г: {kcal:.0f} ккал, "
                            f"Б {p:g} · Ж {f:g} · У {c:g}\n\nСколько граммов?")


@dp.message(F.photo)
async def photo(m: Message, state: FSMContext, bot: Bot):
    buf = await bot.download(m.photo[-1])
    codes = [r.text for r in zxingcpp.read_barcodes(Image.open(buf))
             if r.text.isdigit() and len(r.text) >= 8]
    if not codes:
        return await m.answer("Не вижу штрихкод. Сфотографируй ближе, ровно и без бликов "
                              "или пришли цифры под ним.")
    if not (await state.get_data()).get("dish"):
        await state.clear()
    await state.set_state(S.search)
    await m.answer(f"Штрихкод: {codes[0]}")
    await show_results(m, state, codes[0], online=False)


@dp.message(S.search, F.text)
async def do_search(m: Message, state: FSMContext):
    await show_results(m, state, m.text.strip()[:100], online=False)


@dp.message(S.grams, F.text)
async def grams(m: Message, state: FSMContext):
    try:
        g = number(m.text)
        if g == 0:
            raise ValueError
    except ValueError:
        return await m.answer("Напиши вес в граммах числом, например 150")
    name, *per100 = (await state.get_data())["product"]
    kcal, p, f, c = (v * g / 100 for v in per100)
    save_product(name, *per100, overwrite=False)  # запоминаем найденное
    dish = (await state.get_data()).get("dish")
    if dish:  # это ингредиент блюда, в дневник не пишем
        dish["parts"].append([name, g, kcal, p, f, c])
        await state.update_data(dish=dish)
        await state.set_state(S.search)
        lines = [f"• {html.escape(x[0])}: {x[1]:g} г" for x in dish["parts"]]
        return await m.answer("\n".join(lines) + "\n\nНапиши следующий ингредиент или нажми «Готово».",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                  [btn("✅ Готово", "dish:done"), btn("✖️ Отмена", "dish:cancel")]]))
    mark_mine(name)
    with db:
        db.execute("INSERT INTO diary(day,name,grams,kcal,p,f,c) VALUES(?,?,?,?,?,?,?)",
                   (datetime.now(TZ).date().isoformat(), name, g, kcal, p, f, c))
    await state.set_state(S.search)
    await m.answer(f"Записала ✅ {kcal:.0f} ккал\nБ {p:.1f} · Ж {f:.1f} · У {c:.1f}\n\n"
                   "Напиши следующий продукт или нажми кнопку меню.", reply_markup=MENU)


@dp.message(S.name, F.text)
async def new_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:80])
    await state.set_state(S.bju)
    await m.answer("Теперь на 100 г через пробел: ккал белки жиры углеводы\n"
                   "Например: 120 17 5 2")


@dp.message(S.bju, F.text)
async def new_bju(m: Message, state: FSMContext):
    try:
        kcal, p, f, c = map(number, m.text.split())
        if kcal > 900 or p + f + c > 100.5:
            raise ValueError
    except ValueError:
        return await m.answer("Нужно 4 числа на 100 г: ккал белки жиры углеводы")
    name = (await state.get_data())["name"]
    save_product(name, kcal, p, f, c)
    mark_mine(name)
    await state.update_data(product=[name, kcal, p, f, c])
    await state.set_state(S.grams)
    await m.answer("Сохранила ✅ Напиши граммы, если нужно записать. Если нет, нажми кнопку меню.")


async def reminders(bot: Bot):
    sent = None
    while True:
        now = datetime.now(TZ)
        slot = (now.date(), now.hour)
        if now.hour in REMIND_HOURS and now.minute < 5 and slot != sent:
            sent = slot
            if water_total() < water_goal():
                try:
                    await bot.send_message(
                        ALLOWED_ID, f"Выпей воды 💧 За день выпито {water_total()}/{water_goal()} мл от нормы",
                        reply_markup=water_kb())
                except Exception:
                    logging.exception("Не удалось отправить напоминание")
        last = setting("backup")
        if now.hour >= 12 and (not last or (now.date() - datetime.fromisoformat(last).date()).days >= 7):
            try:
                await send_backup(bot)
            except Exception:
                logging.exception("Не удалось отправить копию")
        await asyncio.sleep(30)


async def main():
    logging.basicConfig(level=logging.INFO)
    for food in FOODS:
        save_product(*food, overwrite=False)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    if not setting("kcal_goal"):
        try:
            await dp.fsm.get_context(bot=bot, chat_id=ALLOWED_ID, user_id=ALLOWED_ID).set_state(S.goal)
            await bot.send_message(ALLOWED_ID, GOAL_PROMPT)
        except Exception:
            logging.exception("Не удалось спросить цель")
    task = asyncio.create_task(reminders(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
