# main.py
import asyncio
import json
import logging
import os
import re
from datetime import datetime, date, timezone, timedelta
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, BotCommand
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ========= CONFIG =========
BOT_TOKEN = ""
DB_PATH = os.getenv("DB_PATH", "fopbot.db")


# ========= TIME HELPERS (один раз!) =========
def _get_kyiv_tz():
    try:
        return ZoneInfo("Europe/Kyiv")
    except Exception:
        try:
            return ZoneInfo("Europe/Kiev")
        except Exception:
            return timezone(timedelta(hours=3))


TZ_KYIV = _get_kyiv_tz()


def now_kyiv() -> datetime:
    return datetime.now(TZ_KYIV)


def current_year_month():
    n = now_kyiv()
    return n.year, n.month


def month_name_ua(y: int, m: int) -> str:
    return f"{MONTHS_UA[m]} {y}"


def month_to_quarter(month: int) -> int:
    return (month - 1) // 3 + 1


def quarter_to_months(q: int):
    return [(q - 1) * 3 + i for i in range(1, 4)]


# Курсы НБУ кэшируем в памяти на сутки
NBU_CACHE = {"date": None, "USD": None}

# Ставки по умолчанию (2025) — можно менять через /settings -> /setjson
DEFAULT_SETTINGS = {
    "min_wage": 8000.0,  # МЗП
    "esv_rate": 0.22,  # 22% от базы
    "esv_min_per_month": 1760.0,  # минимум ЄСВ = 8000 * 0.22
    "group1_ep_per_month": 302.80,  # ЄП група 1 (можно править)
    "group2_ep_per_month": 1600.00,  # ЄП група 2 (можно править)
    "group3_ep_rate_no_vat": 0.05,  # ЄП гр.3 5% (без ПДВ)
    "group3_ep_rate_with_vat": 0.03,  # ЄП гр.3 3% (з ПДВ)
    "military_group12_per_month": 800.0,  # ВЗ для 1–2 груп, UAH/міс
    "military_group3_rate": 0.01,  # ВЗ для 3 групи, % від доходу
    "default_currency": "UAH",  # Валюта по умолчанию
    "max_month_income_uah": 100_000_000.0,  # sanity-лимит на мес
}

MONTHS_UA = [
    "", "січень", "лютий", "березень", "квітень", "травень", "червень",
    "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"
]

# ========= SQL =========
CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS users (
  user_id INTEGER PRIMARY KEY,
  fop_group INTEGER NOT NULL DEFAULT 3,      -- 1,2,3
  group3_with_vat INTEGER NOT NULL DEFAULT 0,-- 0=5% без ПДВ, 1=3% з ПДВ
  default_currency TEXT NOT NULL DEFAULT 'UAH'
);

CREATE TABLE IF NOT EXISTS settings (
  user_id INTEGER PRIMARY KEY,
  json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incomes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  year INTEGER NOT NULL,
  month INTEGER NOT NULL,
  amount_uah REAL NOT NULL,      -- конвертированный доход
  raw_amount REAL NOT NULL,
  raw_currency TEXT NOT NULL,    -- UAH или USD
  nbu_usd_rate REAL,             -- курс НБУ, если USD
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  year INTEGER NOT NULL,
  quarter INTEGER NOT NULL,      -- 1..4
  tax_type TEXT NOT NULL,        -- 'military' | 'ep' | 'esv'
  amount_due REAL NOT NULL,
  paid INTEGER NOT NULL DEFAULT 0,
  paid_at TEXT
);
"""


async def open_db():
    db = await aiosqlite.connect(DB_PATH)
    await db.executescript(CREATE_TABLES_SQL)
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA synchronous=NORMAL;")
    await db.commit()
    return db


# ========= SETTINGS =========
async def get_user_settings(db, user_id: int) -> dict:
    async with db.execute("SELECT json FROM settings WHERE user_id = ?", (user_id,)) as cur:
        row = await cur.fetchone()
    base = DEFAULT_SETTINGS.copy()
    if row:
        try:
            override = json.loads(row[0])
            base.update(override)
        except Exception:
            pass
    return base


async def set_user_settings(db, user_id: int, new_settings: dict):
    js = json.dumps(new_settings, ensure_ascii=False)
    await db.execute(
        "INSERT INTO settings (user_id, json) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET json=excluded.json",
        (user_id, js),
    )
    await db.commit()


# ========= USERS =========
async def ensure_user(db, user_id: int):
    await db.execute(
        "INSERT INTO users (user_id) VALUES (?) "
        "ON CONFLICT(user_id) DO NOTHING",
        (user_id,),
    )
    await db.commit()


async def set_user_group(db, user_id: int, grp: int):
    await db.execute("UPDATE users SET fop_group=? WHERE user_id=?", (grp, user_id))
    await db.commit()


async def set_user_group3_mode(db, user_id: int, with_vat: bool):
    await db.execute("UPDATE users SET group3_with_vat=? WHERE user_id=?", (1 if with_vat else 0, user_id))
    await db.commit()


async def set_user_currency(db, user_id: int, cur: str):
    await db.execute("UPDATE users SET default_currency=? WHERE user_id=?", (cur, user_id))
    await db.commit()


async def get_user_profile(db, user_id: int):
    async with db.execute(
            "SELECT fop_group, group3_with_vat, default_currency FROM users WHERE user_id=?",
            (user_id,)
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return None
    return {"group": row[0], "group3_with_vat": bool(row[1]), "currency": row[2]}


async def get_profile_safe(db, user_id: int) -> dict:
    """Гарантовано повертає профіль з дефолтами (створює користувача, якщо його ще нема)."""
    await ensure_user(db, user_id)
    prof = await get_user_profile(db, user_id)
    if not prof:
        prof = {
            "group": 3,
            "group3_with_vat": False,
            "currency": DEFAULT_SETTINGS["default_currency"],
        }
    return prof


# ========= NBU RATE (with cache) =========
async def get_nbu_usd_rate() -> float:
    today = date.today()
    if NBU_CACHE["date"] == today and NBU_CACHE["USD"]:
        return NBU_CACHE["USD"]
    url = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?valcode=USD&json"
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(url)
        r.raise_for_status()
        data = r.json()
        rate = float(data[0]["rate"])
        NBU_CACHE["date"] = today
        NBU_CACHE["USD"] = rate
        return rate


# ========= INCOMES =========
async def add_income(db, user_id: int, amount: float, currency: str, nbu_rate: float | None, when: datetime):
    amount_uah = amount if currency.upper() == "UAH" else round(amount * (nbu_rate or 0), 2)
    await db.execute(
        "INSERT INTO incomes (user_id, year, month, amount_uah, raw_amount, raw_currency, nbu_usd_rate, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, when.year, when.month, amount_uah, amount, currency.upper(), nbu_rate, when.isoformat()),
    )
    await db.commit()
    return amount_uah


async def get_month_income_uah(db, user_id: int, year: int, month: int) -> float:
    async with db.execute(
            "SELECT COALESCE(SUM(amount_uah),0) "
            "FROM incomes WHERE user_id=? AND year=? AND month=?",
            (user_id, year, month)
    ) as cur:
        row = await cur.fetchone()
    return float(row[0] or 0.0)


async def delete_last_income_in_month(db, user_id: int, year: int, month: int) -> bool:
    async with db.execute(
            "SELECT id FROM incomes WHERE user_id=? AND year=? AND month=? ORDER BY id DESC LIMIT 1",
            (user_id, year, month)
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return False
    await db.execute("DELETE FROM incomes WHERE id=?", (row[0],))
    await db.commit()
    return True


async def get_quarter_income_uah(db, user_id: int, year: int, quarter: int) -> float:
    months = quarter_to_months(quarter)
    qmarks = ",".join("?" * len(months))
    async with db.execute(
            f"SELECT COALESCE(SUM(amount_uah),0) FROM incomes "
            f"WHERE user_id=? AND year=? AND month IN ({qmarks})",
            (user_id, year, *months)
    ) as cur:
        row = await cur.fetchone()
    return float(row[0] or 0.0)


# ========= PAYMENTS (CHECKLIST) =========
async def upsert_payment(db, user_id: int, year: int, quarter: int, tax_type: str, amount_due: float):
    async with db.execute(
            "SELECT id, paid FROM payments WHERE user_id=? AND year=? AND quarter=? AND tax_type=?",
            (user_id, year, quarter, tax_type)
    ) as cur:
        row = await cur.fetchone()
    if row:
        await db.execute("UPDATE payments SET amount_due=? WHERE id=?", (amount_due, row[0]))
    else:
        await db.execute(
            "INSERT INTO payments (user_id, year, quarter, tax_type, amount_due, paid) VALUES (?,?,?,?,?,0)",
            (user_id, year, quarter, tax_type, amount_due)
        )
    await db.commit()


async def mark_paid(db, user_id: int, year: int, quarter: int, tax_type: str, paid: bool):
    await db.execute(
        "UPDATE payments SET paid=?, paid_at=? WHERE user_id=? AND year=? AND quarter=? AND tax_type=?",
        (1 if paid else 0, now_kyiv().isoformat() if paid else None, user_id, year, quarter, tax_type),
    )
    await db.commit()


async def get_quarter_payments(db, user_id: int, year: int, quarter: int):
    res = {}
    async with db.execute(
            "SELECT tax_type, amount_due, paid FROM payments WHERE user_id=? AND year=? AND quarter=?",
            (user_id, year, quarter)
    ) as cur:
        async for tax_type, amount_due, paid in cur:
            res[tax_type] = {"amount_due": float(amount_due), "paid": bool(paid)}
    return res


async def reset_quarter_paid(db, user_id: int, year: int, quarter: int):
    await db.execute(
        "UPDATE payments SET paid=0, paid_at=NULL WHERE user_id=? AND year=? AND quarter=?",
        (user_id, year, quarter)
    )
    await db.commit()


# ========= TAX LOGIC =========
def calc_month_taxes(settings: dict, user_profile: dict, month_income_uah: float):
    # Безпечний профіль за замовчуванням
    profile = user_profile or {"group": 3, "group3_with_vat": False}
    grp = profile["group"]

    # ЄП
    if grp == 1:
        ep = settings["group1_ep_per_month"]
    elif grp == 2:
        ep = settings["group2_ep_per_month"]
    else:
        rate = settings["group3_ep_rate_with_vat"] if profile["group3_with_vat"] else settings["group3_ep_rate_no_vat"]
        ep = round(month_income_uah * rate, 2)

    # ЄСВ (мінімум)
    esv = settings["esv_min_per_month"]

    # Військовий збір
    if grp in (1, 2):
        military = settings["military_group12_per_month"]
    else:
        military = round(month_income_uah * settings["military_group3_rate"], 2)

    return {"ep": ep, "esv": esv, "military": military, "total": round(ep + esv + military, 2)}


async def recompute_quarter_checklist(
        db, user_id: int, settings: dict, user_profile: dict,
        year: int, quarter: int, to_date: bool = True
):
    """
    Якщо to_date=True і це поточний квартал — беремо лише місяці, що вже настали.
    Інакше — повні 3 місяці.
    """
    months = quarter_to_months(quarter)
    now = now_kyiv()
    if to_date and (year == now.year) and (quarter == month_to_quarter(now.month)):
        months = [m for m in months if m <= now.month]

    ep_sum = mil_sum = esv_sum = 0.0
    for m in months:
        inc = await get_month_income_uah(db, user_id, year, m)
        taxes = calc_month_taxes(settings, user_profile, inc)
        ep_sum += taxes["ep"]
        mil_sum += taxes["military"]
        esv_sum += taxes["esv"]

    await upsert_payment(db, user_id, year, quarter, "ep", round(ep_sum, 2))
    await upsert_payment(db, user_id, year, quarter, "military", round(mil_sum, 2))
    await upsert_payment(db, user_id, year, quarter, "esv", round(esv_sum, 2))


# ========= FSM =========
class AddIncome(StatesGroup):
    waiting_amount = State()


# ========= UI (Keyboards) =========
def main_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Додати дохід", callback_data="add_income:start")
    kb.button(text="📅 Підсумок місяця", callback_data="menu:summary")
    kb.button(text="📋 Чек-лист кварталу", callback_data="menu:quarter")
    kb.button(text="🧩 Група", callback_data="menu:group")
    kb.button(text="💱 Валюта", callback_data="menu:currency")
    kb.button(text="⚙️ Налаштування", callback_data="menu:settings")
    kb.button(text="↩️ Скасувати останнє", callback_data="menu:undo")
    kb.button(text="🧹 Очистити дані", callback_data="menu:clear")
    kb.button(text="❤️ Донат", callback_data="menu:donate")
    kb.adjust(2, 2, 2, 2, 1)
    return kb.as_markup()


def quarter_keyboard(year: int, q: int, payments: dict) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    for t, label in (("military", "Військовий збір"), ("esv", "ЄСВ"), ("ep", "ЄП")):
        paid = payments.get(t, {}).get("paid", False)
        txt = f"{'✅' if paid else '⬜️'} {label}"
        kb.button(text=txt, callback_data=f"toggle:{year}:{q}:{t}")
    kb.adjust(1)
    return kb


# ========= ROUTER =========
router = Router()


@router.message(Command("debug_month"))
async def cmd_debug_month(m: Message):
    y, mo = current_year_month()
    db = await open_db()
    async with db.execute(
            "SELECT id, year, month, amount_uah, created_at "
            "FROM incomes WHERE user_id=? AND year=? AND month=? "
            "ORDER BY id DESC",
            (m.from_user.id, y, mo)
    ) as cur:
        rows = await cur.fetchall()
    await db.close()
    if not rows:
        await m.answer("Нема записів за поточний місяць.")
    else:
        txt = "\n".join(f"#{r[0]}  {r[1]}-{r[2]:02d}  {r[3]} UAH  {r[4]}" for r in rows[:25])
        await m.answer("Останні записи за місяць:\n" + txt)


@router.message(Command("start"))
async def cmd_start(m: Message):
    db = await open_db()
    await ensure_user(db, m.from_user.id)
    await set_user_currency(db, m.from_user.id, DEFAULT_SETTINGS["default_currency"])
    await db.close()

    kb = InlineKeyboardBuilder()
    kb.button(text="Група 1", callback_data="set_group:1")
    kb.button(text="Група 2", callback_data="set_group:2")
    kb.button(text="Група 3 (5%)", callback_data="set_group:3_no_vat")
    kb.button(text="Група 3 (3% + ПДВ)", callback_data="set_group:3_vat")
    kb.button(text="Валюта за замовч.: UAH", callback_data="set_cur:UAH")
    kb.button(text="Валюта за замовч.: USD", callback_data="set_cur:USD")
    kb.adjust(2, 2, 2)

    await m.answer(
        "Привіт! Я допоможу рахувати податки ФОП (1/2/3 група).\n\n"
        "Оберіть групу й валюту за замовчуванням, а потім користуйтеся меню (покажу після вибору).",
        reply_markup=kb.as_markup()
    )


@router.callback_query(F.data.startswith("set_group:"))
async def cb_set_group(cq: CallbackQuery):
    db = await open_db()
    payload = cq.data.split(":")[1]
    if payload == "1":
        await set_user_group(db, cq.from_user.id, 1)
        await set_user_group3_mode(db, cq.from_user.id, False)
        txt = "Встановлено: група 1"
    elif payload == "2":
        await set_user_group(db, cq.from_user.id, 2)
        await set_user_group3_mode(db, cq.from_user.id, False)
        txt = "Встановлено: група 2"
    elif payload == "3_no_vat":
        await set_user_group(db, cq.from_user.id, 3)
        await set_user_group3_mode(db, cq.from_user.id, False)
        txt = "Встановлено: група 3 — 5% (без ПДВ)"
    else:
        await set_user_group(db, cq.from_user.id, 3)
        await set_user_group3_mode(db, cq.from_user.id, True)
        txt = "Встановлено: група 3 — 3% (з ПДВ)"
    await db.close()
    await cq.message.edit_text(f"{txt}\nТепер додай дохід або відкрий меню нижче.")
    await cq.message.answer("Головне меню:", reply_markup=main_menu_kb())
    await cq.answer()


@router.callback_query(F.data.startswith("set_cur:"))
async def cb_set_cur(cq: CallbackQuery):
    cur = cq.data.split(":")[1].upper()
    db = await open_db()
    await set_user_currency(db, cq.from_user.id, cur)
    await db.close()
    await cq.message.edit_text(f"Валюта за замовчуванням: {cur}\nТепер додай дохід або відкрий меню нижче.")
    await cq.message.answer("Головне меню:", reply_markup=main_menu_kb())
    await cq.answer()


@router.message(Command("menu"))
async def cmd_menu(m: Message):
    await m.answer("Головне меню:", reply_markup=main_menu_kb())


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        "Команди:\n"
        "/menu — головне меню з кнопками\n"
        "/group — вибір групи (1/2/3)\n"
        "/currency — вибір валюти (UAH/USD)\n"
        "/add <сума> [валюта] — додати дохід вручну (альтернатива кнопці)\n"
        "/summary — податки за поточний місяць\n"
        "/quarter — чек-лист кварталу\n"
        "/settings — ставки\n"
        "/setjson {json} — оновити ставки\n"
        "/undo_last — скасувати останній дохід\n"
        "/donate — подякувати автору ❤️"
    )


@router.message(Command("donate"))
async def cmd_donate(m: Message):
    kb = InlineKeyboardBuilder()
    kb.button(text="🪙 PayPal/Monobank", url="https://send.monobank.ua/jar/YLmKLgDnY")
    kb.adjust(1)
    await m.answer("Підтримати розвиток бота — велике дякую! ❤️", reply_markup=kb.as_markup())


@router.message(Command("group"))
async def cmd_group(m: Message):
    kb = InlineKeyboardBuilder()
    kb.button(text="Група 1", callback_data="set_group:1")
    kb.button(text="Група 2", callback_data="set_group:2")
    kb.button(text="Група 3 (5%)", callback_data="set_group:3_no_vat")
    kb.button(text="Група 3 (3% + ПДВ)", callback_data="set_group:3_vat")
    kb.adjust(2, 2)
    await m.answer("Оберіть групу:", reply_markup=kb.as_markup())


@router.message(Command("currency"))
async def cmd_currency(m: Message):
    kb = InlineKeyboardBuilder()
    kb.button(text="UAH", callback_data="set_cur:UAH")
    kb.button(text="USD", callback_data="set_cur:USD")
    await m.answer("Оберіть валюту за замовчуванням:", reply_markup=kb.as_markup())


@router.message(Command("settings"))
async def cmd_settings(m: Message, uid: int | None = None):
    user_id = uid or m.from_user.id
    db = await open_db()
    s = await get_user_settings(db, user_id)
    await db.close()
    pretty = "\n".join([f"{k}: {v}" for k, v in s.items()])
    await m.answer(
        "Поточні ставки (можна змінити JSON-ом через /setjson):\n"
        "```\n"
        "{\n"
        "  \"group1_ep_per_month\": 300.0,\n"
        "  \"group2_ep_per_month\": 1600.0,\n"
        "  \"military_group12_per_month\": 800.0,\n"
        "  \"military_group3_rate\": 0.01\n"
        "}\n"
        "```\n"
        f"Зараз:\n```\n{pretty}\n```",
        parse_mode="Markdown"
    )


@router.message(Command("setjson"))
async def cmd_setjson(m: Message):
    db = await open_db()
    s = await get_user_settings(db, m.from_user.id)
    try:
        payload_text = m.text.partition(" ")[2].strip()
        payload = json.loads(payload_text)
        s.update(payload)
        await set_user_settings(db, m.from_user.id, s)
        await m.answer("Збережено ✅")
    except Exception as e:
        await m.answer(f"Помилка парсингу JSON: {e}\nНадішли як `/setjson {{...}}`", parse_mode="Markdown")
    finally:
        await db.close()


# ==== QUICK INPUT VIA BUTTON (FSM) ====
CURRENCY_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(UAH|USD)?\s*$", re.IGNORECASE)


@router.callback_query(F.data == "add_income:start")
async def cb_add_income_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(AddIncome.waiting_amount)
    await cq.message.answer(
        "Введи суму одним рядком, напр.: `2000 USD` або `90000 UAH`.\n"
        "_Підказка: валюту можна опустити — візьму валюту за замовчуванням._",
        parse_mode="Markdown"
    )
    await cq.answer()


@router.message(AddIncome.waiting_amount)
async def add_income_from_input(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    match = CURRENCY_RE.match(txt)
    if not match:
        return await m.answer("Приклад: `2000 USD` або `90000 UAH`", parse_mode="Markdown")

    amount = float(match.group(1).replace(",", "."))
    db = await open_db()
    await ensure_user(db, m.from_user.id)
    profile = await get_profile_safe(db, m.from_user.id)
    settings = await get_user_settings(db, m.from_user.id)

    if amount <= 0:
        await db.close()
        return await m.answer("Сума має бути більшою за 0.")

    cur = (match.group(2) or profile["currency"]).upper()

    nbu_rate = None
    if cur == "USD":
        try:
            nbu_rate = await get_nbu_usd_rate()
        except Exception as e:
            await db.close()
            return await m.answer(f"Не вдалося отримати курс НБУ: {e}")

    now = now_kyiv()
    uah_guess = amount if cur == "UAH" else amount * (nbu_rate or 0)
    if uah_guess > settings.get("max_month_income_uah", 1e8):
        await db.close()
        return await m.answer("Сума занадто велика для одного місяця. Перевір, будь ласка.")

    amount_uah = await add_income(db, m.from_user.id, amount, cur, nbu_rate, now)

    # авто-перерахунок чек-листа та скидання позначок «paid»
    y, mo = now.year, now.month
    q = month_to_quarter(mo)
    await recompute_quarter_checklist(db, m.from_user.id, settings, profile, y, q, to_date=True)
    await reset_quarter_paid(db, m.from_user.id, y, q)

    month_inc = await get_month_income_uah(db, m.from_user.id, y, mo)
    taxes = calc_month_taxes(settings, profile, month_inc)
    await db.close()
    await state.clear()

    lines = [
        f"Дохід за {month_name_ua(y, mo)}: {round(amount_uah, 2)} UAH",
        f"ЄП: {taxes['ep']:.2f} UAH",
        f"ЄСВ: {taxes['esv']:.2f} UAH",
        f"Військовий збір: {taxes['military']:.2f} UAH",
        f"Разом за місяць: **{taxes['total']:.2f} UAH**"
    ]
    await m.answer("\n".join(lines), parse_mode="Markdown")
    await m.answer("Головне меню:", reply_markup=main_menu_kb())


# ==== /add вручную ====
@router.message(Command("add"))
async def cmd_add(m: Message):
    args = m.text.partition(" ")[2]
    match = CURRENCY_RE.match(args)
    if not match:
        return await m.answer("Приклад: `/add 2000 USD` або `/add 90000 UAH`", parse_mode="Markdown")

    amount = float(match.group(1).replace(",", "."))
    db = await open_db()
    await ensure_user(db, m.from_user.id)
    profile = await get_profile_safe(db, m.from_user.id)
    settings = await get_user_settings(db, m.from_user.id)

    if amount <= 0:
        await db.close()
        return await m.answer("Сума має бути більшою за 0.")

    cur = (match.group(2) or profile["currency"]).upper()
    nbu_rate = None
    if cur == "USD":
        try:
            nbu_rate = await get_nbu_usd_rate()
        except Exception as e:
            await db.close()
            return await m.answer(f"Не вдалося отримати курс НБУ: {e}")

    now = now_kyiv()
    uah_guess = amount if cur == "UAH" else amount * (nbu_rate or 0)
    if uah_guess > settings.get("max_month_income_uah", 1e8):
        await db.close()
        return await m.answer("Сума занадто велика для одного місяця. Перевір, будь ласка.")

    amount_uah = await add_income(db, m.from_user.id, amount, cur, nbu_rate, now)

    # авто-перерахунок чек-листа та скидання позначок «paid»
    y, mo = now.year, now.month
    q = month_to_quarter(mo)
    await recompute_quarter_checklist(db, m.from_user.id, settings, profile, y, q, to_date=True)
    await reset_quarter_paid(db, m.from_user.id, y, q)

    taxes = calc_month_taxes(
        settings, profile,
        await get_month_income_uah(db, m.from_user.id, y, mo)
    )
    await db.close()

    lines = [
        f"Дохід за {month_name_ua(y, mo)}: {round(amount_uah, 2)} UAH",
        f"ЄП: {taxes['ep']:.2f} UAH",
        f"ЄСВ: {taxes['esv']:.2f} UAH",
        f"Військовий збір: {taxes['military']:.2f} UAH",
        f"Разом за місяць: **{taxes['total']:.2f} UAH**"
    ]
    await m.answer("\n".join(lines), parse_mode="Markdown")
    await m.answer("Головне меню:", reply_markup=main_menu_kb())


# ==== SUMMARY ====
@router.message(Command("summary"))
async def cmd_summary(m: Message, uid: int | None = None):
    user_id = uid or m.from_user.id
    db = await open_db()
    profile = await get_profile_safe(db, user_id)
    settings = await get_user_settings(db, user_id)
    y, mo = current_year_month()
    inc = await get_month_income_uah(db, user_id, y, mo)
    taxes = calc_month_taxes(settings, profile, inc)
    await db.close()
    await m.answer(
        f"Місяць {month_name_ua(y, mo)}\n"
        f"Дохід: {inc:.2f} UAH\n"
        f"ЄП: {taxes['ep']:.2f} UAH\n"
        f"ЄСВ: {taxes['esv']:.2f} UAH\n"
        f"Військовий: {taxes['military']:.2f} UAH\n"
        f"Разом: **{taxes['total']:.2f} UAH**",
        parse_mode="Markdown"
    )


# ==== QUARTER ====
@router.message(Command("quarter"))
async def cmd_quarter(m: Message, uid: int | None = None):
    user_id = uid or m.from_user.id
    db = await open_db()
    profile = await get_profile_safe(db, user_id)
    settings = await get_user_settings(db, user_id)
    y, mo = current_year_month()
    q = month_to_quarter(mo)

    await recompute_quarter_checklist(db, user_id, settings, profile, y, q, to_date=True)
    payments = await get_quarter_payments(db, user_id, y, q)

    suffix = f" (станом на {month_name_ua(y, mo)})"
    lines = [f"Квартал {q} {y}{suffix}"]
    total_due = 0.0
    for key, label in (("military", "Військовий збір"), ("esv", "ЄСВ"), ("ep", "ЄП")):
        amt = payments.get(key, {}).get("amount_due", 0.0)
        pd = payments.get(key, {}).get("paid", False)
        total_due += amt
        lines.append(f"{'✅' if pd else '⬜️'} {label}: {amt:.2f} UAH")
    all_paid = all(payments.get(k, {}).get("paid", False) for k in ("military", "esv", "ep"))

    if all_paid:
        lines.append("\n**Ви розрахувалися ✅**")
    else:
        lines.append(f"\nДо сплати разом: **{total_due:.2f} UAH**")

    kb = quarter_keyboard(y, q, payments)
    await db.close()
    await m.answer("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="Markdown")


@router.callback_query(F.data.startswith("toggle:"))
async def cb_toggle(cq: CallbackQuery):
    _, y, q, t = cq.data.split(":")
    y = int(y)
    q = int(q)
    db = await open_db()

    settings = await get_user_settings(db, cq.from_user.id)
    profile = await get_profile_safe(db, cq.from_user.id)
    await recompute_quarter_checklist(db, cq.from_user.id, settings, profile, y, q, to_date=True)

    payments = await get_quarter_payments(db, cq.from_user.id, y, q)
    cur = payments.get(t, {"paid": False})
    await mark_paid(db, cq.from_user.id, y, q, t, not cur.get("paid", False))
    payments = await get_quarter_payments(db, cq.from_user.id, y, q)
    kb = quarter_keyboard(y, q, payments)

    mo = current_year_month()[1]
    lines = [f"Квартал {q} {y} (станом на {month_name_ua(y, mo)})"]
    total_due = 0.0
    for key, label in (("military", "Військовий збір"), ("esv", "ЄСВ"), ("ep", "ЄП")):
        amt = payments.get(key, {}).get("amount_due", 0.0)
        pd = payments.get(key, {}).get("paid", False)
        total_due += amt
        lines.append(f"{'✅' if pd else '⬜️'} {label}: {amt:.2f} UAH")
    all_paid = all(payments.get(k, {}).get("paid", False) for k in ("military", "esv", "ep"))
    lines.append("\n**Ви розрахувалися ✅**" if all_paid else f"\nДо сплати разом: **{total_due:.2f} UAH**")

    await db.close()
    try:
        await cq.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="Markdown")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    finally:
        await cq.answer()


# ==== MENU: delegate to commands ====
@router.callback_query(F.data == "menu:summary")
async def cb_menu_summary(cq: CallbackQuery):
    # важливо: беремо саме cq.from_user.id, а не message.from_user
    await cmd_summary(cq.message, uid=cq.from_user.id)
    await cq.answer()


@router.callback_query(F.data == "menu:quarter")
async def cb_menu_quarter(cq: CallbackQuery):
    await cmd_quarter(cq.message, uid=cq.from_user.id)
    await cq.answer()


@router.callback_query(F.data == "menu:group")
async def cb_menu_group(cq: CallbackQuery):
    await cmd_group(cq.message)
    await cq.answer()


@router.callback_query(F.data == "menu:currency")
async def cb_menu_currency(cq: CallbackQuery):
    await cmd_currency(cq.message)
    await cq.answer()


@router.callback_query(F.data == "menu:settings")
async def cb_menu_settings(cq: CallbackQuery):
    await cmd_settings(cq.message, uid=cq.from_user.id)
    await cq.answer()


@router.callback_query(F.data == "menu:donate")
async def cb_menu_donate(cq: CallbackQuery):
    await cmd_donate(cq.message)
    await cq.answer()


# ==== MENU: очистка данных ====
async def wipe_incomes(db, user_id: int):
    await db.execute("DELETE FROM incomes WHERE user_id=?", (user_id,))
    await db.commit()


async def wipe_payments(db, user_id: int):
    await db.execute("DELETE FROM payments WHERE user_id=?", (user_id,))
    await db.commit()


async def wipe_settings(db, user_id: int):
    await db.execute("DELETE FROM settings WHERE user_id=?", (user_id,))
    await db.commit()


async def wipe_profile(db, user_id: int):
    await db.execute(
        "UPDATE users SET fop_group=3, group3_with_vat=0, default_currency=? WHERE user_id=?",
        (DEFAULT_SETTINGS["default_currency"], user_id)
    )
    await db.commit()


@router.callback_query(F.data == "menu:clear")
async def cb_menu_clear(cq: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="Очистити доходи", callback_data="clear:incomes")
    kb.button(text="Очистити чек-лист", callback_data="clear:payments")
    kb.button(text="Скинути налаштування", callback_data="clear:settings")
    kb.button(text="Скинути профіль", callback_data="clear:profile")
    kb.button(text="🧨 Очистити ВСЕ", callback_data="clear:all")
    kb.adjust(1, 1, 1, 1, 1)
    await cq.message.answer("Що саме очистити?", reply_markup=kb.as_markup())
    await cq.answer()


@router.callback_query(F.data.startswith("clear:"))
async def cb_clear(cq: CallbackQuery):
    action = cq.data.split(":")[1]
    db = await open_db()
    uid = cq.from_user.id

    if action in ("incomes", "all"):
        await wipe_incomes(db, uid)
    if action in ("payments", "all"):
        await wipe_payments(db, uid)
    if action in ("settings", "all"):
        await wipe_settings(db, uid)
    if action in ("profile", "all"):
        await wipe_profile(db, uid)

    await db.close()
    await cq.message.answer("✅ Готово. Дані очищено.")
    await cq.answer()


# ========= EXTRA COMMANDS =========
@router.message(Command("undo_last"))
async def cmd_undo_last(m: Message):
    y, mo = current_year_month()
    db = await open_db()
    ok = await delete_last_income_in_month(db, m.from_user.id, y, mo)
    await db.close()
    if ok:
        await m.answer("Останній запис за поточний місяць видалено ↩️")
    else:
        await m.answer("Немає записів за цей місяць.")


# ========= MAIN =========
async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN env var")

    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Почати / головне меню"),
        BotCommand(command="menu", description="Головне меню з кнопками"),
        BotCommand(command="group", description="Обрати групу ФОП"),
        BotCommand(command="currency", description="Обрати валюту за замовч."),
        BotCommand(command="summary", description="Підсумок за місяць"),
        BotCommand(command="quarter", description="Чек-лист кварталу"),
        BotCommand(command="settings", description="Ставки та налаштування"),
        BotCommand(command="setjson", description="Оновити ставки JSON"),
        BotCommand(command="add", description="Додати дохід вручну"),
        BotCommand(command="undo_last", description="Скасувати останній дохід"),
        BotCommand(command="donate", description="Підтримати автора ❤️"),
        BotCommand(command="help", description="Довідка"),
    ])

    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Starting polling…")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
