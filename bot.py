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
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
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
UA = {"User-Agent": "PersonalCalorieBot/1.0"}

CALC, ADD, STATS = "🍽 Посчитать калории", "➕ Добавить продукт", "📊 Статистика"
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text=CALC), KeyboardButton(text=WATER)],
    [KeyboardButton(text=ADD), KeyboardButton(text=STATS)]])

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


class S(StatesGroup):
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
    lines.append(water_text())
    week = db.execute("SELECT day, SUM(kcal) FROM diary WHERE day>=? GROUP BY day ORDER BY day",
                      ((today - timedelta(days=6)).isoformat(),)).fetchall()
    if week:
        lines.append("\n<b>За 7 дней</b>")
        lines += [f"{d[8:]}.{d[5:7]}: {k:.0f} ккал" for d, k in week]
        lines.append(f"Среднее за записанные дни: {sum(k for _, k in week) / len(week):.0f} ккал")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="↩️ Удалить последнюю запись", callback_data="undo")]]) if rows else None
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
    await state.update_data(product=[name, kcal, p, f, c])
    await state.set_state(S.grams)
    await m.answer("Сохранила ✅ Если съела сейчас, напиши граммы. Если нет, нажми кнопку меню.")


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
        await asyncio.sleep(30)


async def main():
    logging.basicConfig(level=logging.INFO)
    for food in FOODS:
        save_product(*food, overwrite=False)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    task = asyncio.create_task(reminders(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
