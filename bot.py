# bot.py
# Telegram-бот учёта финансов: расходы/доходы/баланс/долги(частичная/полная оплата)/цель/сброс с паролем
#
# Пункт 6 (исправление/удаление введённых данных) реализован в 2 слоя:
# 6A) Быстро: "↩️ Отменить последнее" / "✏️ Изменить сумму" сразу после добавления.
# 6B) Полноценно: "🛠️ Управление расходами/доходами" → выбор записи → удалить/изменить сумму.

import os
import re
import sqlite3
import hashlib
import secrets
from datetime import datetime, date

from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup


DB_PATH = os.getenv("DB_PATH", "finance_bot.sqlite3")
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN в переменных окружения.")


# -------------------- БАЗА ДАННЫХ --------------------

def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    cur = con.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        name TEXT,
        pass_salt TEXT,
        pass_hash TEXT,
        created_at TEXT NOT NULL
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        category TEXT NOT NULL,
        note TEXT,
        amount REAL NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS incomes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        source TEXT NOT NULL,
        note TEXT,
        amount REAL NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS debts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        person TEXT NOT NULL,
        amount REAL NOT NULL,
        due_date TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS goals (
        user_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        amount REAL NOT NULL,
        deadline TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    """)

    # --- МИГРАЦИЯ ДОЛГОВ ---
    for stmt in (
        "ALTER TABLE debts ADD COLUMN paid_amount REAL NOT NULL DEFAULT 0",
        "ALTER TABLE debts ADD COLUMN is_closed INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE debts ADD COLUMN closed_at TEXT",
    ):
        try:
            cur.execute(stmt)
        except sqlite3.OperationalError:
            pass

    con.commit()
    con.close()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_user(user_id: int):
    con = db()
    cur = con.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            "INSERT INTO users (user_id, name, pass_salt, pass_hash, created_at) VALUES (?, NULL, NULL, NULL, ?)",
            (user_id, now_iso())
        )
        con.commit()
    con.close()


def get_user(user_id: int) -> sqlite3.Row | None:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
    row = cur.fetchone()
    con.close()
    return row


def set_user_name(user_id: int, name: str):
    con = db()
    cur = con.cursor()
    cur.execute("UPDATE users SET name=? WHERE user_id=?", (name, user_id))
    con.commit()
    con.close()


def hash_password(password: str, salt_hex: str) -> str:
    h = hashlib.sha256()
    h.update(bytes.fromhex(salt_hex))
    h.update(password.encode("utf-8"))
    return h.hexdigest()


def set_password(user_id: int, password: str):
    salt = secrets.token_hex(16)
    ph = hash_password(password, salt)
    con = db()
    cur = con.cursor()
    cur.execute("UPDATE users SET pass_salt=?, pass_hash=? WHERE user_id=?", (salt, ph, user_id))
    con.commit()
    con.close()


def verify_password(user_id: int, password: str) -> bool:
    u = get_user(user_id)
    if not u or not u["pass_salt"] or not u["pass_hash"]:
        return False
    return hash_password(password, u["pass_salt"]) == u["pass_hash"]


def reset_all_user_data(user_id: int):
    con = db()
    cur = con.cursor()
    cur.execute("DELETE FROM expenses WHERE user_id=?", (user_id,))
    cur.execute("DELETE FROM incomes WHERE user_id=?", (user_id,))
    cur.execute("DELETE FROM debts WHERE user_id=?", (user_id,))
    cur.execute("DELETE FROM goals WHERE user_id=?", (user_id,))
    cur.execute("DELETE FROM users WHERE user_id=?", (user_id,))
    con.commit()
    con.close()


# ---- EXPENSE / INCOME CRUD (для пункта 6) ----

def add_expense(user_id: int, category: str, amount: float, note: str | None = None) -> int:
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO expenses (user_id, category, note, amount, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, category, note, amount, now_iso())
    )
    new_id = int(cur.lastrowid)
    con.commit()
    con.close()
    return new_id


def add_income(user_id: int, source: str, amount: float, note: str | None = None) -> int:
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO incomes (user_id, source, note, amount, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, source, note, amount, now_iso())
    )
    new_id = int(cur.lastrowid)
    con.commit()
    con.close()
    return new_id


def delete_expense(user_id: int, expense_id: int) -> bool:
    con = db()
    cur = con.cursor()
    cur.execute("DELETE FROM expenses WHERE user_id=? AND id=?", (user_id, expense_id))
    ok = cur.rowcount > 0
    con.commit()
    con.close()
    return ok


def delete_income(user_id: int, income_id: int) -> bool:
    con = db()
    cur = con.cursor()
    cur.execute("DELETE FROM incomes WHERE user_id=? AND id=?", (user_id, income_id))
    ok = cur.rowcount > 0
    con.commit()
    con.close()
    return ok


def update_expense_amount(user_id: int, expense_id: int, new_amount: float) -> bool:
    con = db()
    cur = con.cursor()
    cur.execute("UPDATE expenses SET amount=? WHERE user_id=? AND id=?", (new_amount, user_id, expense_id))
    ok = cur.rowcount > 0
    con.commit()
    con.close()
    return ok


def update_income_amount(user_id: int, income_id: int, new_amount: float) -> bool:
    con = db()
    cur = con.cursor()
    cur.execute("UPDATE incomes SET amount=? WHERE user_id=? AND id=?", (new_amount, user_id, income_id))
    ok = cur.rowcount > 0
    con.commit()
    con.close()
    return ok


def list_recent_expenses(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT category, note, amount, created_at
        FROM expenses
        WHERE user_id=?
        ORDER BY id DESC
        LIMIT ?
    """, (user_id, limit))
    rows = cur.fetchall()
    con.close()
    return rows


def list_recent_incomes(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT source, note, amount, created_at
        FROM incomes
        WHERE user_id=?
        ORDER BY id DESC
        LIMIT ?
    """, (user_id, limit))
    rows = cur.fetchall()
    con.close()
    return rows


def list_recent_expenses_with_id(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT id, category, note, amount, created_at
        FROM expenses
        WHERE user_id=?
        ORDER BY id DESC
        LIMIT ?
    """, (user_id, limit))
    rows = cur.fetchall()
    con.close()
    return rows


def list_recent_incomes_with_id(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT id, source, note, amount, created_at
        FROM incomes
        WHERE user_id=?
        ORDER BY id DESC
        LIMIT ?
    """, (user_id, limit))
    rows = cur.fetchall()
    con.close()
    return rows


def count_expenses(user_id: int) -> int:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) AS c FROM expenses WHERE user_id=?", (user_id,))
    c = int(cur.fetchone()["c"])
    con.close()
    return c


def count_incomes(user_id: int) -> int:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) AS c FROM incomes WHERE user_id=?", (user_id,))
    c = int(cur.fetchone()["c"])
    con.close()
    return c


def add_debt(user_id: int, person: str, amount: float, due_date: str):
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO debts (user_id, person, amount, due_date, created_at, paid_amount, is_closed, closed_at) "
        "VALUES (?, ?, ?, ?, ?, 0, 0, NULL)",
        (user_id, person, amount, due_date, now_iso())
    )
    con.commit()
    con.close()


def upsert_goal(user_id: int, title: str, amount: float, deadline: str):
    con = db()
    cur = con.cursor()
    cur.execute("""
        INSERT INTO goals (user_id, title, amount, deadline, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            title=excluded.title,
            amount=excluded.amount,
            deadline=excluded.deadline
    """, (user_id, title, amount, deadline, now_iso()))
    con.commit()
    con.close()


def sum_incomes(user_id: int) -> float:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM incomes WHERE user_id=?", (user_id,))
    s = float(cur.fetchone()["s"])
    con.close()
    return s


def sum_expenses(user_id: int) -> float:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE user_id=?", (user_id,))
    s = float(cur.fetchone()["s"])
    con.close()
    return s


def list_expense_totals_by_category(user_id: int) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT category, COALESCE(SUM(amount), 0) AS total
        FROM expenses
        WHERE user_id=?
        GROUP BY category
        ORDER BY total DESC
    """, (user_id,))
    rows = cur.fetchall()
    con.close()
    return rows


def list_open_debts(user_id: int) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT id, person, amount, due_date, paid_amount, created_at
        FROM debts
        WHERE user_id=? AND is_closed=0
        ORDER BY due_date ASC, id DESC
    """, (user_id,))
    rows = cur.fetchall()
    con.close()
    return rows


def list_closed_debts(user_id: int, limit: int = 30) -> list[sqlite3.Row]:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT id, person, amount, due_date, paid_amount, created_at, closed_at
        FROM debts
        WHERE user_id=? AND is_closed=1
        ORDER BY closed_at DESC, id DESC
        LIMIT ?
    """, (user_id, limit))
    rows = cur.fetchall()
    con.close()
    return rows


def get_debt_by_id(user_id: int, debt_id: int) -> sqlite3.Row | None:
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT id, person, amount, due_date, paid_amount, is_closed, created_at, closed_at
        FROM debts
        WHERE user_id=? AND id=?
    """, (user_id, debt_id))
    row = cur.fetchone()
    con.close()
    return row


def apply_debt_payment(user_id: int, debt_id: int, pay: float) -> tuple[float, float, bool]:
    con = db()
    cur = con.cursor()

    cur.execute("""
        SELECT amount, paid_amount, is_closed
        FROM debts
        WHERE user_id=? AND id=?
    """, (user_id, debt_id))
    row = cur.fetchone()
    if not row:
        con.close()
        raise ValueError("Долг не найден")
    if int(row["is_closed"]) == 1:
        con.close()
        raise ValueError("Долг уже закрыт")

    total = float(row["amount"])
    paid_old = float(row["paid_amount"])
    paid_new = paid_old + pay

    if paid_new >= total - 1e-9:
        paid_new = total
        cur.execute("""
            UPDATE debts
            SET paid_amount=?, is_closed=1, closed_at=?
            WHERE user_id=? AND id=?
        """, (paid_new, now_iso(), user_id, debt_id))
        con.commit()
        con.close()
        return paid_new, 0.0, True

    remaining = total - paid_new
    cur.execute("""
        UPDATE debts
        SET paid_amount=?
        WHERE user_id=? AND id=?
    """, (paid_new, user_id, debt_id))
    con.commit()
    con.close()
    return paid_new, remaining, False


def close_debt_full(user_id: int, debt_id: int):
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT amount, paid_amount, is_closed
        FROM debts
        WHERE user_id=? AND id=?
    """, (user_id, debt_id))
    row = cur.fetchone()
    if not row:
        con.close()
        raise ValueError("Долг не найден")
    if int(row["is_closed"]) == 1:
        con.close()
        return

    total = float(row["amount"])
    cur.execute("""
        UPDATE debts
        SET paid_amount=?, is_closed=1, closed_at=?
        WHERE user_id=? AND id=?
    """, (total, now_iso(), user_id, debt_id))
    con.commit()
    con.close()


def get_goal(user_id: int) -> sqlite3.Row | None:
    con = db()
    cur = con.cursor()
    cur.execute("SELECT * FROM goals WHERE user_id=?", (user_id,))
    row = cur.fetchone()
    con.close()
    return row


# -------------------- UI / КНОПКИ --------------------

PRESET_CATEGORIES = ["🥦 Продукты", "🏠 Коммунальные", "🚌 Транспорт"]

BTN_EXPENSE = "💸 Расходы"
BTN_INCOME = "💰 Доходы"
BTN_BALANCE = "📊 Баланс"
BTN_GOAL = "🎯 Цель"
BTN_RESET = "⚙️ Настройки / Сброс"

BTN_DEBTS = "📌 Долги"  # доступ из расходов
BTN_HOME = "🏠 Главное меню"
BTN_OTHER = "➕ Другое"
BTN_BACK = "⬅️ Назад"
BTN_HISTORY = "🧾 История"
BTN_HIST_EXP = "📉 История расходов"
BTN_HIST_INC = "📈 История доходов"

BTN_SALARY = "👔 Зарплата"
BTN_EXTRA_INCOME = "✨ Доп. доходы"

BTN_DEBT_PAID_LIST = "📜 Выплаченные долги"
BTN_DEBT_ADD = "➕ Добавить долг"

BTN_GOAL_ADD = "➕ Добавить/изменить цель"

BTN_RESET_DATA = "🗑️ Стереть ВСЕ данные"
BTN_RESET_PASSWORD = "🔑 Сменить пароль"

BTN_CANCEL = "❌ Отмена"
BTN_CONFIRM_DELETE = "✅ ДА, удалить"

BTN_DEBT_PAY_FULL = "✅ Полностью оплачен"
BTN_DEBT_PAY_PART = "✍️ Ввести сумму оплаты"

BTN_DUE_CHANGE = "✍️ Изменить дату"

# Стартовое ознакомление
BTN_INTRO_OK = "✅ Ознакомлен"

# ---- Пункт 6 ----
BTN_LAST_UNDO = "↩️ Отменить последнее"
BTN_LAST_EDIT = "✏️ Изменить сумму"
BTN_MGMT_EXP = "🛠️ Управление расходами"
BTN_MGMT_INC = "🛠️ Управление доходами"
BTN_REC_DELETE = "🗑 Удалить"
BTN_REC_EDIT = "✏️ Изменить сумму"
BTN_REC_CONFIRM_DEL = "✅ Удалить"
BTN_REC_CANCEL_DEL = "❌ Не удалять"


# -------------------- ФОРМАТ --------------------

RU_MONTHS = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
    7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

RU_MONTHS_PARSE = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5,
    "июн": 6, "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}


def format_dt(dt_str: str) -> str:
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", ""))
        m = RU_MONTHS.get(dt.month, str(dt.month))
        return f"{dt.day} {m} {dt.year} {dt.hour:02d}:{dt.minute:02d}"
    except Exception:
        return dt_str


def group_thousands(num_str: str) -> str:
    out = []
    for i, ch in enumerate(reversed(num_str)):
        if i and i % 3 == 0:
            out.append(" ")
        out.append(ch)
    return "".join(reversed(out))


def fmt_money(x: float) -> str:
    if abs(x - int(x)) < 1e-9:
        s = f"{int(x)}"
    else:
        s = f"{x:.2f}".rstrip("0").rstrip(".")
    neg = s.startswith("-")
    s2 = s[1:] if neg else s
    if "." in s2:
        a, b = s2.split(".", 1)
        a = group_thousands(a)
        s2 = f"{a}.{b}"
    else:
        s2 = group_thousands(s2)
    return ("-" if neg else "") + s2


def parse_amount(text: str) -> float | None:
    t = text.strip().replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"-?\d+(\.\d+)?", t):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _add_months(y: int, m: int, add: int) -> tuple[int, int]:
    nm = m + add
    y2 = y + (nm - 1) // 12
    m2 = (nm - 1) % 12 + 1
    return y2, m2


def _month_from_word(word: str) -> int | None:
    w = word.strip().lower()
    w = re.sub(r"[^\wа-яё]+", "", w)
    for k, v in RU_MONTHS_PARSE.items():
        if w.startswith(k):
            return v
    return None


def parse_due_date_flexible(text: str, today: date) -> tuple[str | None, bool, str | None]:
    t = (text or "").strip().lower()

    m1 = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", t)
    if m1:
        y, mo, d = map(int, m1.groups())
        try:
            dd = date(y, mo, d)
        except ValueError:
            return None, False, None
        if dd < today:
            return None, False, "Дата уже прошла. Введите дату сегодня или позже."
        return dd.strftime("%Y-%m-%d"), False, None

    m2 = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})", t)
    if m2:
        d, mo, y = m2.groups()
        d = int(d); mo = int(mo); y = int(y)
        if y < 100:
            y += 2000
        try:
            dd = date(y, mo, d)
        except ValueError:
            return None, False, None
        if dd < today:
            return None, False, "Дата уже прошла. Введите дату сегодня или позже."
        return dd.strftime("%Y-%m-%d"), False, None

    if re.fullmatch(r"(в\s+)?следующ(ем|ий)\s+месяц(е)?", t) or re.fullmatch(r"следующ(ий|ем)\s+месяц", t):
        y, mo = _add_months(today.year, today.month, 1)
        dd = date(y, mo, 1)
        return dd.strftime("%Y-%m-%d"), True, "Распознано как «следующий месяц»."

    mrel = re.fullmatch(r"через\s+(\d+)\s+месяц(а|ев)?", t)
    if mrel:
        n = int(mrel.group(1))
        if n <= 0:
            return None, False, None
        y, mo = _add_months(today.year, today.month, n)
        dd = date(y, mo, 1)
        return dd.strftime("%Y-%m-%d"), True, f"Распознано как «через {n} месяц(а)»."

    mtxt = re.fullmatch(r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{2}|\d{4}))?", t)
    if mtxt:
        d = int(mtxt.group(1))
        mo_word = mtxt.group(2)
        y_part = mtxt.group(3)

        mo = _month_from_word(mo_word)
        if not mo:
            return None, False, None

        explicit_year = False
        if y_part:
            y = int(y_part)
            if y < 100:
                y += 2000
            explicit_year = True
        else:
            y = today.year

        try:
            dd = date(y, mo, d)
        except ValueError:
            return None, False, None

        if dd < today:
            if explicit_year:
                return None, False, "Дата уже прошла. Введите дату сегодня или позже."
            dd2 = date(y + 1, mo, d)
            return dd2.strftime("%Y-%m-%d"), False, f"Год не был указан, поэтому установлено {dd2.strftime('%d.%m.%Y')}."

        return dd.strftime("%Y-%m-%d"), False, None

    mmon = re.fullmatch(r"(?:в\s+)?([а-яё]+)(?:\s+(\d{2}|\d{4}))?", t)
    if mmon:
        mo_word = mmon.group(1)
        y_part = mmon.group(2)

        mo = _month_from_word(mo_word)
        if not mo:
            return None, False, None

        explicit_year = False
        if y_part:
            y = int(y_part)
            if y < 100:
                y += 2000
            explicit_year = True
        else:
            y = today.year

        dd = date(y, mo, 1)
        if dd < today:
            if explicit_year:
                return None, False, "Дата уже прошла. Введите дату сегодня или позже."
            dd = date(y + 1, mo, 1)
            return dd.strftime("%Y-%m-%d"), True, "Месяц уже прошёл в текущем году, поэтому установлен следующий год."

        return dd.strftime("%Y-%m-%d"), True, "Установлено 1-е число выбранного месяца."

    return None, False, None


# -------------------- КЛАВИАТУРЫ --------------------

def kb_intro() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_INTRO_OK)]],
        resize_keyboard=True
    )


def kb_main() -> ReplyKeyboardMarkup:
    # Долги убраны из главного меню
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_EXPENSE), KeyboardButton(text=BTN_INCOME)],
            [KeyboardButton(text=BTN_BALANCE), KeyboardButton(text=BTN_GOAL)],
            [KeyboardButton(text=BTN_RESET)],
        ],
        resize_keyboard=True
    )


def kb_cancel() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL), KeyboardButton(text=BTN_HOME)]],
        resize_keyboard=True
    )


def kb_quick_fix() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_LAST_UNDO), KeyboardButton(text=BTN_LAST_EDIT)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_expense_menu() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=PRESET_CATEGORIES[0]), KeyboardButton(text=PRESET_CATEGORIES[1])],
        [KeyboardButton(text=PRESET_CATEGORIES[2]), KeyboardButton(text=BTN_OTHER)],
        [KeyboardButton(text=BTN_MGMT_EXP)],
        [KeyboardButton(text=BTN_DEBTS), KeyboardButton(text=BTN_BACK)],
        [KeyboardButton(text=BTN_HOME)],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def kb_income_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SALARY), KeyboardButton(text=BTN_EXTRA_INCOME)],
            [KeyboardButton(text=BTN_MGMT_INC)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_balance_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_HISTORY)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_history_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_HIST_EXP), KeyboardButton(text=BTN_HIST_INC)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_goal_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_GOAL_ADD)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_reset_menu(has_password: bool) -> ReplyKeyboardMarkup:
    if not has_password:
        return ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=BTN_BACK)], [KeyboardButton(text=BTN_HOME)]],
            resize_keyboard=True
        )
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_RESET_DATA), KeyboardButton(text=BTN_RESET_PASSWORD)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_confirm_delete() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_CONFIRM_DELETE)],
            [KeyboardButton(text=BTN_CANCEL), KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_manage_actions() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_REC_EDIT), KeyboardButton(text=BTN_REC_DELETE)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_manage_delete_confirm() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_REC_CONFIRM_DEL), KeyboardButton(text=BTN_REC_CANCEL_DEL)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_debt_actions() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_DEBT_PAY_PART), KeyboardButton(text=BTN_DEBT_PAY_FULL)],
            [KeyboardButton(text=BTN_BACK)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


def kb_due_confirm(due_iso: str) -> ReplyKeyboardMarkup:
    keep_btn = f"✅ Оставить {due_iso}"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=keep_btn)],
            [KeyboardButton(text=BTN_DUE_CHANGE), KeyboardButton(text=BTN_CANCEL)],
            [KeyboardButton(text=BTN_HOME)],
        ],
        resize_keyboard=True
    )


KEEP_DUE_RE = re.compile(r"^✅\s*Оставить\s+(\d{4}-\d{2}-\d{2})$")


def user_name_or_empty(user_id: int) -> str:
    u = get_user(user_id)
    return (u["name"] or "").strip() if u else ""


# -------------------- FSM --------------------

class Flow(StatesGroup):
    IntroAck = State()
    WaitingName = State()

    ExpenseAmount = State()
    ExpenseCustomReason = State()
    ExpenseCustomAmount = State()

    IncomeSalaryAmount = State()
    IncomeExtraSource = State()
    IncomeExtraAmount = State()

    DebtAddPerson = State()
    DebtAddAmount = State()
    DebtAddDueDate = State()
    DebtAddDueConfirm = State()
    DebtPayAmount = State()

    GoalAddAmount = State()
    GoalAddTitle = State()
    GoalAddDeadline = State()

    PasswordSet1 = State()
    PasswordSet2 = State()

    ResetDataPassword = State()
    ResetDataConfirm = State()

    ResetPwdOldPassword = State()
    ResetPwdNew1 = State()
    ResetPwdNew2 = State()

    # ---- Пункт 6 ----
    LastOpEditAmount = State()

    ManageExpensePick = State()
    ManageExpenseAction = State()
    ManageExpenseEditAmount = State()
    ManageExpenseDeleteConfirm = State()

    ManageIncomePick = State()
    ManageIncomeAction = State()
    ManageIncomeEditAmount = State()
    ManageIncomeDeleteConfirm = State()


# -------------------- НАВИГАЦИЯ --------------------

async def nav_set_return_to(state: FSMContext, tag: str):
    await state.update_data(return_to=tag)


async def nav_go(message: Message, state: FSMContext, tag: str):
    if tag == "main":
        await show_main(message, state); return
    if tag == "expense_menu":
        await show_expense_menu(message, state); return
    if tag == "income_menu":
        await show_income_menu(message, state); return
    if tag == "balance_menu":
        await show_balance(message, state); return
    if tag == "history_menu":
        await message.answer("Выберите историю:", reply_markup=kb_history_menu()); return
    if tag == "debts_menu":
        await show_debts_menu(message, state); return
    if tag == "goal_menu":
        await show_goal_menu(message, state); return
    if tag == "reset_menu":
        await show_reset_menu(message, state); return
    await show_main(message, state)


async def nav_back(message: Message, state: FSMContext):
    data = await state.get_data()
    tag = data.get("return_to") or "main"
    await nav_go(message, state, tag)


# -------------------- ЛОГИКА --------------------

INTRO_TEXT = (
    "Этот бот помогает вести личные финансы:\n"
    "• 💸 Расходы — добавляйте траты по категориям.\n"
    "• 💰 Доходы — фиксируйте поступления.\n"
    "• 📊 Баланс — смотрите итог и переходите к 🧾 Истории.\n"
    "• 🎯 Цель — задайте цель и срок.\n"
    "• ⚙️ Настройки/Сброс — пароль, смена пароля, удаление данных.\n\n"
    "Кнопки находятся снизу (меню Telegram)."
)


async def show_intro_then_name(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.IntroAck)
    await message.answer(INTRO_TEXT, reply_markup=kb_intro())


async def guard_ensure_name(message: Message, state: FSMContext) -> bool:
    ensure_user(message.from_user.id)
    u = get_user(message.from_user.id)
    name = (u["name"] or "").strip() if u else ""
    if name:
        return True
    st = await state.get_state()
    if st in {Flow.IntroAck.state, Flow.WaitingName.state}:
        return False
    await show_intro_then_name(message, state)
    return False


async def show_main(message: Message, state: FSMContext):
    await state.clear()
    name = user_name_or_empty(message.from_user.id)
    if name:
        await message.answer(f"{name}, выберите действие:", reply_markup=kb_main())
        return
    await show_intro_then_name(message, state)


async def show_expense_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "main")

    totals = list_expense_totals_by_category(uid)
    recent = list_recent_expenses(uid, limit=5)
    total_count = count_expenses(uid)

    inc_total = sum_incomes(uid)
    exp_total = sum_expenses(uid)
    remaining = inc_total - exp_total

    parts = [f"{name}, раздел «{BTN_EXPENSE}».\n"]

    if totals:
        parts.append("Итого по категориям:")
        for r in totals[:8]:
            parts.append(f"• {r['category']}: {fmt_money(float(r['total']))}")
        parts.append("")
    else:
        parts.append("Пока нет записанных расходов.\n")

    if recent:
        parts.append("Последние расходы (5):")
        for r in recent:
            dt = format_dt(r["created_at"])
            note = f" — {r['note']}" if r["note"] else ""
            parts.append(f"• {dt} | {r['category']}{note}: {fmt_money(float(r['amount']))}")
        if total_count > 5:
            parts.append("")
            parts.append("Полный список: «📊 Баланс» → «🧾 История» → «📉 История расходов».")
        parts.append("")

    parts.append("Сводка:")
    parts.append(f"• Общая сумма доходов: {fmt_money(inc_total)}")
    parts.append(f"• Общая сумма расходов: {fmt_money(exp_total)}")
    parts.append(f"• Оставшаяся сумма: {fmt_money(remaining)}")

    await message.answer("\n".join(parts).strip(), reply_markup=kb_expense_menu())


async def show_income_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "main")

    recent = list_recent_incomes(uid, limit=5)
    total_count = count_incomes(uid)

    inc_total = sum_incomes(uid)
    exp_total = sum_expenses(uid)
    remaining = inc_total - exp_total

    parts = [f"{name}, раздел «{BTN_INCOME}».\n"]

    if recent:
        parts.append("Последние доходы (5):")
        for r in recent:
            dt = format_dt(r["created_at"])
            note = f" — {r['note']}" if r["note"] else ""
            parts.append(f"• {dt} | {r['source']}{note}: {fmt_money(float(r['amount']))}")
        if total_count > 5:
            parts.append("")
            parts.append("Полный список: «📊 Баланс» → «🧾 История» → «📈 История доходов».")
        parts.append("")
    else:
        parts.append("Пока нет записанных доходов.\n")

    parts.append("Сводка:")
    parts.append(f"• Общая сумма доходов: {fmt_money(inc_total)}")
    parts.append(f"• Общая сумма расходов: {fmt_money(exp_total)}")
    parts.append(f"• Оставшаяся сумма: {fmt_money(remaining)}")

    await message.answer("\n".join(parts).strip(), reply_markup=kb_income_menu())


async def show_balance(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "main")

    inc = sum_incomes(uid)
    exp = sum_expenses(uid)
    bal = inc - exp

    debts = list_open_debts(uid)
    remaining_sum = 0.0
    for d in debts:
        remaining_sum += max(0.0, float(d["amount"]) - float(d["paid_amount"]))

    status = "✅" if bal >= 0 else "⚠️"
    lines = [
        "📊 Баланс",
        "",
        f"💰 Доходы: {fmt_money(inc)}",
        f"💸 Расходы: {fmt_money(exp)}",
        "────────────────",
        f"{status} Итог: {fmt_money(bal)}",
    ]
    if debts:
        lines += ["", f"📌 Долги (остаток): {fmt_money(remaining_sum)}"]

    await message.answer("\n".join(lines), reply_markup=kb_balance_menu())


async def show_history_expenses(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "history_menu")

    rows = list_recent_expenses(uid, limit=25)
    if not rows:
        await message.answer(f"{name}, история расходов пуста.", reply_markup=kb_history_menu())
        return

    parts = [f"{name}, история расходов (последние 25):"]
    for r in rows:
        dt = format_dt(r["created_at"])
        note = f" — {r['note']}" if r["note"] else ""
        parts.append(f"• {dt} | {r['category']}{note}: {fmt_money(float(r['amount']))}")

    total_exp = sum_expenses(uid)
    parts.append("")
    parts.append(f"Общая сумма расходов: {fmt_money(total_exp)}")

    await message.answer("\n".join(parts), reply_markup=kb_history_menu())


async def show_history_incomes(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "history_menu")

    rows = list_recent_incomes(uid, limit=25)
    if not rows:
        await message.answer(f"{name}, история доходов пуста.", reply_markup=kb_history_menu())
        return

    parts = [f"{name}, история доходов (последние 25):"]
    for r in rows:
        dt = format_dt(r["created_at"])
        note = f" — {r['note']}" if r["note"] else ""
        parts.append(f"• {dt} | {r['source']}{note}: {fmt_money(float(r['amount']))}")

    total_inc = sum_incomes(uid)
    parts.append("")
    parts.append(f"Общая сумма доходов: {fmt_money(total_inc)}")

    await message.answer("\n".join(parts), reply_markup=kb_history_menu())


def kb_debts_dynamic(open_debts: list[sqlite3.Row]) -> ReplyKeyboardMarkup:
    keyboard = []
    for i, d in enumerate(open_debts, start=1):
        label = f"💳 Долг#{i} — {d['person']}"
        keyboard.append([KeyboardButton(text=label)])

    keyboard.append([KeyboardButton(text=BTN_DEBT_ADD)])
    keyboard.append([KeyboardButton(text=BTN_DEBT_PAID_LIST), KeyboardButton(text=BTN_BACK)])
    keyboard.append([KeyboardButton(text=BTN_HOME)])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


async def show_debts_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "expense_menu")

    open_debts = list_open_debts(uid)
    mapping = {str(i): int(d["id"]) for i, d in enumerate(open_debts, start=1)}
    await state.update_data(debt_map=mapping)

    if not open_debts:
        text = f"{name}, активных долгов нет.\n\nМожно добавить новый долг."
        kb = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text=BTN_DEBT_ADD)],
                [KeyboardButton(text=BTN_DEBT_PAID_LIST), KeyboardButton(text=BTN_BACK)],
                [KeyboardButton(text=BTN_HOME)],
            ],
            resize_keyboard=True
        )
        await message.answer(text, reply_markup=kb)
        return

    parts = [f"{name}, активные долги:"]
    for i, d in enumerate(open_debts, start=1):
        total = float(d["amount"])
        paid = float(d["paid_amount"])
        remaining = max(0.0, total - paid)
        parts.append(
            f"• Долг#{i}: {d['person']} — осталось {fmt_money(remaining)} (из {fmt_money(total)}) — до {d['due_date']}"
        )

    await message.answer("\n".join(parts), reply_markup=kb_debts_dynamic(open_debts))


async def show_closed_debts(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "debts_menu")

    rows = list_closed_debts(uid, limit=30)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_DEBTS)], [KeyboardButton(text=BTN_BACK)], [KeyboardButton(text=BTN_HOME)]],
        resize_keyboard=True
    )

    if not rows:
        await message.answer(f"{name}, выплаченных долгов пока нет.", reply_markup=kb)
        return

    parts = [f"{name}, выплаченные долги (последние 30):"]
    for r in rows:
        total = float(r["amount"])
        closed_at = r["closed_at"] or ""
        closed_str = format_dt(closed_at) if closed_at else "-"
        parts.append(f"• {r['person']} — {fmt_money(total)} — закрыт: {closed_str}")

    await message.answer("\n".join(parts), reply_markup=kb)


async def show_goal_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = user_name_or_empty(uid)
    await nav_set_return_to(state, "main")

    g = get_goal(uid)
    if not g:
        await message.answer(f"{name}, у вас нет цели. Давайте добавим.", reply_markup=kb_goal_menu())
        return

    text = (
        f"{name}, ваша цель:\n"
        f"• Название: {g['title']}\n"
        f"• Сумма: {fmt_money(float(g['amount']))}\n"
        f"• Срок: {g['deadline']}\n\n"
        f"Чтобы изменить — нажмите «{BTN_GOAL_ADD}»."
    )
    await message.answer(text, reply_markup=kb_goal_menu())


async def show_reset_menu(message: Message, state: FSMContext):
    uid = message.from_user.id
    u = get_user(uid)
    has_pwd = bool(u and u["pass_hash"])
    name = user_name_or_empty(uid) or "Вы"
    await nav_set_return_to(state, "main")

    if not has_pwd:
        await state.set_state(Flow.PasswordSet1)
        await nav_set_return_to(state, "reset_menu")
        await message.answer(
            f"{name} выбрали «{BTN_RESET}», но пароль ещё не установлен.\n"
            f"Придумайте пароль (минимум 4 символа):",
            reply_markup=kb_cancel()
        )
        return

    await message.answer(f"{name}, выберите действие:", reply_markup=kb_reset_menu(has_password=True))


# -------------------- ПУНКТ 6: клавиатуры выбора записей --------------------

EXP_PICK_RE = re.compile(r"^🧾\s*R#(\d+)\s+—\s+(.+)$")  # расход
INC_PICK_RE = re.compile(r"^🧾\s*D#(\d+)\s+—\s+(.+)$")  # доход


def kb_manage_exp_pick(rows: list[sqlite3.Row]) -> ReplyKeyboardMarkup:
    kb = []
    for i, r in enumerate(rows, start=1):
        dt = format_dt(r["created_at"])
        kb.append([KeyboardButton(text=f"🧾 R#{i} — {r['category']} | {fmt_money(float(r['amount']))} | {dt}")])
    kb.append([KeyboardButton(text=BTN_BACK)])
    kb.append([KeyboardButton(text=BTN_HOME)])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def kb_manage_inc_pick(rows: list[sqlite3.Row]) -> ReplyKeyboardMarkup:
    kb = []
    for i, r in enumerate(rows, start=1):
        dt = format_dt(r["created_at"])
        kb.append([KeyboardButton(text=f"🧾 D#{i} — {r['source']} | {fmt_money(float(r['amount']))} | {dt}")])
    kb.append([KeyboardButton(text=BTN_BACK)])
    kb.append([KeyboardButton(text=BTN_HOME)])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


# -------------------- ХЕНДЛЕРЫ --------------------

dp = Dispatcher()


@dp.message(CommandStart())
async def on_start(message: Message, state: FSMContext):
    ensure_user(message.from_user.id)
    await show_main(message, state)


@dp.message(Flow.IntroAck)
async def on_intro_ack(message: Message, state: FSMContext):
    if (message.text or "").strip() != BTN_INTRO_OK:
        await message.answer("Нажмите «✅ Ознакомлен».", reply_markup=kb_intro())
        return
    await state.clear()
    await state.set_state(Flow.WaitingName)
    await message.answer("Давайте познакомимся. Как вас зовут?", reply_markup=ReplyKeyboardRemove())


@dp.message(Flow.WaitingName)
async def on_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name or len(name) < 2:
        await message.answer("Введите имя (минимум 2 символа).", reply_markup=ReplyKeyboardRemove())
        return
    set_user_name(message.from_user.id, name)
    await show_main(message, state)


@dp.message(F.text == BTN_HOME)
async def on_home(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await show_main(message, state)


@dp.message(F.text == BTN_CANCEL)
async def on_cancel(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await state.set_state(None)
    await nav_back(message, state)


@dp.message(F.text.in_([BTN_EXPENSE, BTN_INCOME, BTN_BALANCE, BTN_GOAL, BTN_RESET]))
async def on_main_buttons(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return

    txt = message.text
    if txt == BTN_EXPENSE:
        await show_expense_menu(message, state)
    elif txt == BTN_INCOME:
        await show_income_menu(message, state)
    elif txt == BTN_BALANCE:
        await show_balance(message, state)
    elif txt == BTN_GOAL:
        await show_goal_menu(message, state)
    elif txt == BTN_RESET:
        await show_reset_menu(message, state)


@dp.message(F.text == BTN_BACK)
async def on_back(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await state.set_state(None)
    await nav_back(message, state)


# -------------------- РАСХОДЫ --------------------

@dp.message(F.text.in_(PRESET_CATEGORIES))
async def on_expense_category(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "expense_menu")
    await state.set_state(Flow.ExpenseAmount)
    await state.update_data(exp_category=message.text, exp_note=None)
    await message.answer(f"Категория: {message.text}\nВведите сумму расхода:", reply_markup=kb_cancel())


@dp.message(F.text == BTN_OTHER)
async def on_expense_other(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "expense_menu")
    await state.set_state(Flow.ExpenseCustomReason)
    await message.answer("Введите причину затрат (название):", reply_markup=kb_cancel())


@dp.message(Flow.ExpenseCustomReason)
async def on_expense_custom_reason(message: Message, state: FSMContext):
    reason = (message.text or "").strip()
    if not reason:
        await message.answer("Введите причину затрат (не пусто).", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "expense_menu")
    await state.update_data(custom_reason=reason)
    await state.set_state(Flow.ExpenseCustomAmount)
    await message.answer(f"Причина: {reason}\nВведите сумму:", reply_markup=kb_cancel())


async def _after_added_lastop(
    message: Message,
    state: FSMContext,
    op_type: str,
    op_id: int,
    title_line: str,
    return_menu: str,
):
    # Сохраняем last_op, остаёмся в меню раздела
    await state.set_state(None)
    await state.update_data(last_op={"type": op_type, "id": op_id}, return_to=return_menu)
    await message.answer(title_line, reply_markup=kb_quick_fix())
    # Показываем раздел сразу (чтобы можно было продолжать добавлять)
    if return_menu == "expense_menu":
        await show_expense_menu(message, state)
    elif return_menu == "income_menu":
        await show_income_menu(message, state)
    else:
        await nav_go(message, state, return_menu)


@dp.message(Flow.ExpenseCustomAmount)
async def on_expense_custom_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 15000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    reason = data.get("custom_reason", "Другое")
    new_id = add_expense(message.from_user.id, category=reason, amount=amt, note=None)

    await _after_added_lastop(
        message, state,
        op_type="expense", op_id=new_id,
        title_line=f"Записано: {reason} — {fmt_money(amt)}",
        return_menu="expense_menu"
    )


@dp.message(Flow.ExpenseAmount)
async def on_expense_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 15000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    cat = data.get("exp_category", "Расход")
    note = data.get("exp_note")
    new_id = add_expense(message.from_user.id, category=cat, amount=amt, note=note)

    await _after_added_lastop(
        message, state,
        op_type="expense", op_id=new_id,
        title_line=f"Записано: {cat} — {fmt_money(amt)}",
        return_menu="expense_menu"
    )


# -------------------- ДОХОДЫ --------------------

@dp.message(F.text == BTN_SALARY)
async def on_income_salary(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "income_menu")
    await state.set_state(Flow.IncomeSalaryAmount)
    await message.answer("Введите сумму зарплаты:", reply_markup=kb_cancel())


@dp.message(Flow.IncomeSalaryAmount)
async def on_income_salary_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 2000000", reply_markup=kb_cancel())
        return

    new_id = add_income(message.from_user.id, source="👔 Зарплата", amount=amt, note=None)

    await _after_added_lastop(
        message, state,
        op_type="income", op_id=new_id,
        title_line=f"Записано: 👔 Зарплата — {fmt_money(amt)}",
        return_menu="income_menu"
    )


@dp.message(F.text == BTN_EXTRA_INCOME)
async def on_income_extra(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "income_menu")
    await state.set_state(Flow.IncomeExtraSource)
    await message.answer("Введите источник дохода (название):", reply_markup=kb_cancel())


@dp.message(Flow.IncomeExtraSource)
async def on_income_extra_source(message: Message, state: FSMContext):
    src = (message.text or "").strip()
    if not src:
        await message.answer("Введите источник (не пусто).", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "income_menu")
    await state.update_data(income_src=src)
    await state.set_state(Flow.IncomeExtraAmount)
    await message.answer(f"Источник: {src}\nВведите сумму:", reply_markup=kb_cancel())


@dp.message(Flow.IncomeExtraAmount)
async def on_income_extra_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 50000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    src = data.get("income_src", "✨ Доп. доход")
    new_id = add_income(message.from_user.id, source=src, amount=amt, note=None)

    await _after_added_lastop(
        message, state,
        op_type="income", op_id=new_id,
        title_line=f"Записано: {src} — {fmt_money(amt)}",
        return_menu="income_menu"
    )


# -------------------- ПУНКТ 6A: быстрые кнопки "последнее" --------------------

@dp.message(F.text.in_([BTN_LAST_UNDO, BTN_LAST_EDIT]))
async def on_lastop_buttons(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return

    data = await state.get_data()
    last_op = data.get("last_op")
    if not last_op or not isinstance(last_op, dict):
        await message.answer("Нет данных о последней операции для исправления.")
        await show_main(message, state)
        return

    op_type = last_op.get("type")
    op_id = last_op.get("id")
    if op_type not in {"expense", "income"} or not isinstance(op_id, int):
        await message.answer("Не удалось определить последнюю операцию.")
        await show_main(message, state)
        return

    if message.text == BTN_LAST_UNDO:
        if op_type == "expense":
            ok = delete_expense(message.from_user.id, op_id)
            await message.answer("✅ Последний расход удалён." if ok else "⚠️ Не удалось удалить (запись не найдена).")
            await state.update_data(last_op=None)
            await show_expense_menu(message, state)
            return

        ok = delete_income(message.from_user.id, op_id)
        await message.answer("✅ Последний доход удалён." if ok else "⚠️ Не удалось удалить (запись не найдена).")
        await state.update_data(last_op=None)
        await show_income_menu(message, state)
        return

    # BTN_LAST_EDIT
    await state.set_state(Flow.LastOpEditAmount)
    await state.update_data(edit_op_type=op_type, edit_op_id=op_id)
    await message.answer("Введите новую сумму:", reply_markup=kb_cancel())


@dp.message(Flow.LastOpEditAmount)
async def on_lastop_edit_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 15000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    op_type = data.get("edit_op_type")
    op_id = data.get("edit_op_id")

    if op_type == "expense":
        ok = update_expense_amount(message.from_user.id, int(op_id), float(amt))
        await state.set_state(None)
        await state.update_data(last_op=None, edit_op_type=None, edit_op_id=None)
        await message.answer("✅ Сумма расхода изменена." if ok else "⚠️ Не удалось изменить (запись не найдена).")
        await show_expense_menu(message, state)
        return

    if op_type == "income":
        ok = update_income_amount(message.from_user.id, int(op_id), float(amt))
        await state.set_state(None)
        await state.update_data(last_op=None, edit_op_type=None, edit_op_id=None)
        await message.answer("✅ Сумма дохода изменена." if ok else "⚠️ Не удалось изменить (запись не найдена).")
        await show_income_menu(message, state)
        return

    await state.set_state(None)
    await message.answer("⚠️ Не удалось определить тип операции.")
    await show_main(message, state)


# -------------------- ПУНКТ 6B: управление списком --------------------

@dp.message(F.text == BTN_MGMT_EXP)
async def on_manage_exp_open(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return

    await nav_set_return_to(state, "expense_menu")
    rows = list_recent_expenses_with_id(message.from_user.id, limit=10)
    if not rows:
        await message.answer("Расходов пока нет.", reply_markup=kb_expense_menu())
        return

    mapping = {str(i): int(r["id"]) for i, r in enumerate(rows, start=1)}
    await state.update_data(mgmt_exp_map=mapping)
    await state.set_state(Flow.ManageExpensePick)
    await message.answer("Выберите расход для изменения/удаления:", reply_markup=kb_manage_exp_pick(rows))


@dp.message(Flow.ManageExpensePick)
async def on_manage_exp_pick(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    m = EXP_PICK_RE.match(txt)
    if not m:
        await message.answer("Выберите расход кнопкой из списка, либо нажмите «⬅️ Назад».")
        return

    idx = m.group(1)
    data = await state.get_data()
    mp = data.get("mgmt_exp_map") or {}
    rec_id = mp.get(idx)
    if not rec_id:
        await message.answer("Не удалось найти выбранную запись. Откройте список заново.")
        await state.set_state(None)
        await show_expense_menu(message, state)
        return

    await state.update_data(mgmt_selected_type="expense", mgmt_selected_id=int(rec_id))
    await state.set_state(Flow.ManageExpenseAction)
    await message.answer("Выберите действие:", reply_markup=kb_manage_actions())


@dp.message(Flow.ManageExpenseAction)
async def on_manage_exp_action(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    data = await state.get_data()
    rec_id = data.get("mgmt_selected_id")

    if txt == BTN_REC_EDIT:
        await state.set_state(Flow.ManageExpenseEditAmount)
        await message.answer("Введите новую сумму:", reply_markup=kb_cancel())
        return

    if txt == BTN_REC_DELETE:
        await state.set_state(Flow.ManageExpenseDeleteConfirm)
        await message.answer("Удалить выбранный расход? Это действие нельзя отменить.", reply_markup=kb_manage_delete_confirm())
        return

    await message.answer("Выберите действие кнопкой.")


@dp.message(Flow.ManageExpenseEditAmount)
async def on_manage_exp_edit_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 15000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    rec_id = int(data.get("mgmt_selected_id"))
    ok = update_expense_amount(message.from_user.id, rec_id, float(amt))

    await state.set_state(None)
    await state.update_data(mgmt_selected_id=None, mgmt_selected_type=None)
    await message.answer("✅ Расход обновлён." if ok else "⚠️ Не удалось обновить (запись не найдена).")
    await show_expense_menu(message, state)


@dp.message(Flow.ManageExpenseDeleteConfirm)
async def on_manage_exp_delete_confirm(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    data = await state.get_data()
    rec_id = int(data.get("mgmt_selected_id"))

    if txt == BTN_REC_CONFIRM_DEL:
        ok = delete_expense(message.from_user.id, rec_id)
        await state.set_state(None)
        await state.update_data(mgmt_selected_id=None, mgmt_selected_type=None)
        await message.answer("✅ Расход удалён." if ok else "⚠️ Не удалось удалить (запись не найдена).")
        await show_expense_menu(message, state)
        return

    if txt == BTN_REC_CANCEL_DEL:
        await state.set_state(Flow.ManageExpenseAction)
        await message.answer("Удаление отменено. Выберите действие:", reply_markup=kb_manage_actions())
        return

    await message.answer("Выберите «✅ Удалить» или «❌ Не удалять».")


@dp.message(F.text == BTN_MGMT_INC)
async def on_manage_inc_open(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return

    await nav_set_return_to(state, "income_menu")
    rows = list_recent_incomes_with_id(message.from_user.id, limit=10)
    if not rows:
        await message.answer("Доходов пока нет.", reply_markup=kb_income_menu())
        return

    mapping = {str(i): int(r["id"]) for i, r in enumerate(rows, start=1)}
    await state.update_data(mgmt_inc_map=mapping)
    await state.set_state(Flow.ManageIncomePick)
    await message.answer("Выберите доход для изменения/удаления:", reply_markup=kb_manage_inc_pick(rows))


@dp.message(Flow.ManageIncomePick)
async def on_manage_inc_pick(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    m = INC_PICK_RE.match(txt)
    if not m:
        await message.answer("Выберите доход кнопкой из списка, либо нажмите «⬅️ Назад».")
        return

    idx = m.group(1)
    data = await state.get_data()
    mp = data.get("mgmt_inc_map") or {}
    rec_id = mp.get(idx)
    if not rec_id:
        await message.answer("Не удалось найти выбранную запись. Откройте список заново.")
        await state.set_state(None)
        await show_income_menu(message, state)
        return

    await state.update_data(mgmt_selected_type="income", mgmt_selected_id=int(rec_id))
    await state.set_state(Flow.ManageIncomeAction)
    await message.answer("Выберите действие:", reply_markup=kb_manage_actions())


@dp.message(Flow.ManageIncomeAction)
async def on_manage_inc_action(message: Message, state: FSMContext):
    txt = (message.text or "").strip()

    if txt == BTN_REC_EDIT:
        await state.set_state(Flow.ManageIncomeEditAmount)
        await message.answer("Введите новую сумму:", reply_markup=kb_cancel())
        return

    if txt == BTN_REC_DELETE:
        await state.set_state(Flow.ManageIncomeDeleteConfirm)
        await message.answer("Удалить выбранный доход? Это действие нельзя отменить.", reply_markup=kb_manage_delete_confirm())
        return

    await message.answer("Выберите действие кнопкой.")


@dp.message(Flow.ManageIncomeEditAmount)
async def on_manage_inc_edit_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 15000", reply_markup=kb_cancel())
        return

    data = await state.get_data()
    rec_id = int(data.get("mgmt_selected_id"))
    ok = update_income_amount(message.from_user.id, rec_id, float(amt))

    await state.set_state(None)
    await state.update_data(mgmt_selected_id=None, mgmt_selected_type=None)
    await message.answer("✅ Доход обновлён." if ok else "⚠️ Не удалось обновить (запись не найдена).")
    await show_income_menu(message, state)


@dp.message(Flow.ManageIncomeDeleteConfirm)
async def on_manage_inc_delete_confirm(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    data = await state.get_data()
    rec_id = int(data.get("mgmt_selected_id"))

    if txt == BTN_REC_CONFIRM_DEL:
        ok = delete_income(message.from_user.id, rec_id)
        await state.set_state(None)
        await state.update_data(mgmt_selected_id=None, mgmt_selected_type=None)
        await message.answer("✅ Доход удалён." if ok else "⚠️ Не удалось удалить (запись не найдена).")
        await show_income_menu(message, state)
        return

    if txt == BTN_REC_CANCEL_DEL:
        await state.set_state(Flow.ManageIncomeAction)
        await message.answer("Удаление отменено. Выберите действие:", reply_markup=kb_manage_actions())
        return

    await message.answer("Выберите «✅ Удалить» или «❌ Не удалять».")


# -------------------- БАЛАНС / ИСТОРИЯ --------------------

@dp.message(F.text == BTN_HISTORY)
async def on_history(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "balance_menu")
    await message.answer("Выберите историю:", reply_markup=kb_history_menu())


@dp.message(F.text == BTN_HIST_EXP)
async def on_hist_exp(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await show_history_expenses(message, state)


@dp.message(F.text == BTN_HIST_INC)
async def on_hist_inc(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await show_history_incomes(message, state)


# -------------------- ДОЛГИ --------------------

@dp.message(F.text == BTN_DEBTS)
async def on_debts_open(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await show_debts_menu(message, state)


@dp.message(F.text == BTN_DEBT_PAID_LIST)
async def on_debt_paid_list(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await show_closed_debts(message, state)


@dp.message(F.text == BTN_DEBT_ADD)
async def on_debt_add(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "debts_menu")
    await state.set_state(Flow.DebtAddPerson)
    await message.answer("Введите имя (кому должны):", reply_markup=kb_cancel())


@dp.message(Flow.DebtAddPerson)
async def on_debt_add_person(message: Message, state: FSMContext):
    person = (message.text or "").strip()
    if not person:
        await message.answer("Введите имя (не пусто).", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "debts_menu")
    await state.update_data(debt_person=person)
    await state.set_state(Flow.DebtAddAmount)
    await message.answer(f"Имя: {person}\nВведите сумму долга:", reply_markup=kb_cancel())


@dp.message(Flow.DebtAddAmount)
async def on_debt_add_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 100000", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "debts_menu")
    await state.update_data(debt_amount=amt)
    await state.set_state(Flow.DebtAddDueDate)
    await message.answer(
        "Введите дату возврата.\n"
        "Форматы: 2026-03-15, 15.03.26, 5 марта 2026.\n"
        "Можно проще: «в марте», «в следующем месяце», «через 2 месяца».",
        reply_markup=kb_cancel()
    )


@dp.message(Flow.DebtAddDueDate)
async def on_debt_add_due(message: Message, state: FSMContext):
    tday = datetime.now().date()
    due, inferred, note = parse_due_date_flexible(message.text or "", tday)

    if not due:
        await message.answer(
            "Дата некорректна или уже прошла.\n"
            "Примеры: 2026-03-15, 15.03.26, 5 марта 2026, «в марте», «в следующем месяце».",
            reply_markup=kb_cancel()
        )
        return

    if inferred:
        await nav_set_return_to(state, "debts_menu")
        await state.update_data(proposed_due=due)
        await state.set_state(Flow.DebtAddDueConfirm)

        extra = f"\nПояснение: {note}" if note else ""
        await message.answer(
            f"Для выплаты данного долга будет установлена дата {due}.{extra}\n"
            f"Оставить данную дату или изменить?\n"
            f"Чтобы изменить — можно написать: 05.03.26 или 5 марта 2026 (можно просто 5 марта).",
            reply_markup=kb_due_confirm(due)
        )
        return

    data = await state.get_data()
    person = data.get("debt_person", "Без имени")
    amt = float(data.get("debt_amount", 0))

    add_debt(message.from_user.id, person=person, amount=amt, due_date=due)

    await state.clear()
    await message.answer(f"Долг добавлен: {person} — {fmt_money(amt)} — до {due}")
    await show_debts_menu(message, state)


@dp.message(Flow.DebtAddDueConfirm)
async def on_debt_due_confirm(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    data = await state.get_data()
    proposed_due = data.get("proposed_due")

    m = KEEP_DUE_RE.match(txt)
    if m:
        due = m.group(1)
        person = data.get("debt_person", "Без имени")
        amt = float(data.get("debt_amount", 0))
        add_debt(message.from_user.id, person=person, amount=amt, due_date=due)

        await state.clear()
        await message.answer(f"Долг добавлен: {person} — {fmt_money(amt)} — до {due}")
        await show_debts_menu(message, state)
        return

    if txt == BTN_DUE_CHANGE:
        await nav_set_return_to(state, "debts_menu")
        await state.set_state(Flow.DebtAddDueDate)
        await message.answer(
            "Введите новую дату.\n"
            "Примеры: 2026-03-15, 15.03.26, 5 марта 2026.\n"
            "Можно проще: «в апреле», «в следующем месяце», «через 2 месяца».",
            reply_markup=kb_cancel()
        )
        return

    if txt == BTN_CANCEL:
        await state.clear()
        await message.answer("Отменено.")
        await show_debts_menu(message, state)
        return

    tday = datetime.now().date()
    due, inferred, _ = parse_due_date_flexible(txt, tday)
    if not due:
        await message.answer(
            "Не понял. Нажмите кнопку «Оставить …» или «Изменить дату», либо введите дату корректно.",
            reply_markup=kb_due_confirm(proposed_due or "YYYY-MM-DD")
        )
        return

    if inferred:
        await state.update_data(proposed_due=due)
        await message.answer(
            f"Для выплаты данного долга будет установлена дата {due}.\n"
            f"Оставить данную дату или изменить?",
            reply_markup=kb_due_confirm(due)
        )
        return

    person = data.get("debt_person", "Без имени")
    amt = float(data.get("debt_amount", 0))
    add_debt(message.from_user.id, person=person, amount=amt, due_date=due)

    await state.clear()
    await message.answer(f"Долг добавлен: {person} — {fmt_money(amt)} — до {due}")
    await show_debts_menu(message, state)


DEBT_BTN_RE = re.compile(r"^💳\s*Долг#(\d+)\s*—\s*(.+)$")


@dp.message(F.text == BTN_DEBT_PAY_PART)
async def on_debt_pay_part(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "debts_menu")

    data = await state.get_data()
    debt_id = data.get("selected_debt_id")
    if not debt_id:
        await show_debts_menu(message, state)
        return

    d = get_debt_by_id(message.from_user.id, int(debt_id))
    if not d or int(d["is_closed"]) == 1:
        await show_debts_menu(message, state)
        return

    total = float(d["amount"])
    paid = float(d["paid_amount"])
    remaining = max(0.0, total - paid)

    await state.set_state(Flow.DebtPayAmount)
    await message.answer(f"Введите сумму оплаты (остаток: {fmt_money(remaining)}):", reply_markup=kb_cancel())


@dp.message(Flow.DebtPayAmount)
async def on_debt_pay_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Введите число больше 0. Пример: 50000", reply_markup=kb_cancel())
        return

    uid = message.from_user.id
    data = await state.get_data()
    debt_id = data.get("selected_debt_id")
    if not debt_id:
        await state.clear()
        await show_debts_menu(message, state)
        return

    d = get_debt_by_id(uid, int(debt_id))
    if not d or int(d["is_closed"]) == 1:
        await state.clear()
        await show_debts_menu(message, state)
        return

    total = float(d["amount"])
    paid = float(d["paid_amount"])
    remaining = max(0.0, total - paid)

    if amt > remaining:
        await message.answer(
            f"Сумма больше остатка ({fmt_money(remaining)}). Введите меньше или равно остатку.",
            reply_markup=kb_cancel()
        )
        return

    try:
        paid_new, remaining_new, closed = apply_debt_payment(uid, int(debt_id), amt)
    except Exception as e:
        await state.clear()
        await message.answer(f"Ошибка оплаты: {e}")
        await show_debts_menu(message, state)
        return

    await state.clear()
    if closed:
        await message.answer(f"✅ Долг закрыт.\n{d['person']} — {fmt_money(total)}")
    else:
        await message.answer(
            f"Оплата принята.\n"
            f"• {d['person']}\n"
            f"• Оплачено всего: {fmt_money(paid_new)}\n"
            f"• Осталось: {fmt_money(remaining_new)}"
        )

    await show_debts_menu(message, state)


@dp.message(F.text == BTN_DEBT_PAY_FULL)
async def on_debt_pay_full(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return

    uid = message.from_user.id
    data = await state.get_data()
    debt_id = data.get("selected_debt_id")
    if not debt_id:
        await show_debts_menu(message, state)
        return

    d = get_debt_by_id(uid, int(debt_id))
    if not d or int(d["is_closed"]) == 1:
        await show_debts_menu(message, state)
        return

    try:
        close_debt_full(uid, int(debt_id))
    except Exception as e:
        await state.clear()
        await message.answer(f"Ошибка закрытия долга: {e}")
        await show_debts_menu(message, state)
        return

    await state.clear()
    await message.answer(f"✅ Долг полностью закрыт: {d['person']} — {fmt_money(float(d['amount']))}")
    await show_debts_menu(message, state)


# -------------------- ЦЕЛЬ --------------------

@dp.message(F.text == BTN_GOAL_ADD)
async def on_goal_add(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    await nav_set_return_to(state, "goal_menu")
    await state.set_state(Flow.GoalAddAmount)
    await message.answer("Введите сумму цели:", reply_markup=kb_cancel())


@dp.message(Flow.GoalAddAmount)
async def on_goal_amount(message: Message, state: FSMContext):
    amt = parse_amount(message.text or "")
    if amt is None or amt <= 0:
        await message.answer("Сумма должна быть числом больше 0. Пример: 5000000", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "goal_menu")
    await state.update_data(goal_amount=amt)
    await state.set_state(Flow.GoalAddTitle)
    await message.answer("Введите название цели:", reply_markup=kb_cancel())


@dp.message(Flow.GoalAddTitle)
async def on_goal_title(message: Message, state: FSMContext):
    title = (message.text or "").strip()
    if not title:
        await message.answer("Название не должно быть пустым.", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "goal_menu")
    await state.update_data(goal_title=title)
    await state.set_state(Flow.GoalAddDeadline)
    await message.answer("Введите срок (например: «До лета»):", reply_markup=kb_cancel())


@dp.message(Flow.GoalAddDeadline)
async def on_goal_deadline(message: Message, state: FSMContext):
    deadline = (message.text or "").strip()
    if not deadline:
        await message.answer("Срок не должен быть пустым.", reply_markup=kb_cancel())
        return
    data = await state.get_data()
    amt = float(data.get("goal_amount", 0))
    title = data.get("goal_title", "Цель")

    upsert_goal(message.from_user.id, title=title, amount=amt, deadline=deadline)
    await state.clear()
    await message.answer(f"Цель сохранена: {title} — {fmt_money(amt)} — {deadline}")
    await show_goal_menu(message, state)


# -------------------- НАСТРОЙКИ / СБРОС / ПАРОЛЬ --------------------

@dp.message(Flow.PasswordSet1)
async def on_pwd_set_1(message: Message, state: FSMContext):
    pwd = (message.text or "").strip()
    if len(pwd) < 4:
        await message.answer("Пароль слишком короткий. Минимум 4 символа.", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "reset_menu")
    await state.update_data(pwd1=pwd)
    await state.set_state(Flow.PasswordSet2)
    await message.answer("Повторите пароль:", reply_markup=kb_cancel())


@dp.message(Flow.PasswordSet2)
async def on_pwd_set_2(message: Message, state: FSMContext):
    pwd2 = (message.text or "").strip()
    data = await state.get_data()
    pwd1 = data.get("pwd1", "")
    if pwd2 != pwd1:
        await message.answer("Пароли не совпали. Введите пароль заново:", reply_markup=kb_cancel())
        await state.set_state(Flow.PasswordSet1)
        return

    set_password(message.from_user.id, pwd1)
    await state.clear()
    await message.answer("Пароль установлен.")
    await show_reset_menu(message, state)


@dp.message(F.text == BTN_RESET_DATA)
async def on_reset_data_start(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    uid = message.from_user.id
    u = get_user(uid)
    if not u or not u["pass_hash"]:
        await show_reset_menu(message, state)
        return

    await nav_set_return_to(state, "reset_menu")
    await state.set_state(Flow.ResetDataPassword)
    await message.answer("Введите пароль для подтверждения удаления:", reply_markup=kb_cancel())


@dp.message(Flow.ResetDataPassword)
async def on_reset_data_password(message: Message, state: FSMContext):
    pwd = (message.text or "").strip()
    if not verify_password(message.from_user.id, pwd):
        await message.answer("Неверный пароль. Попробуйте ещё раз.", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "reset_menu")
    await state.set_state(Flow.ResetDataConfirm)
    await message.answer(
        "Подтвердите удаление ВСЕХ данных (включая имя и пароль).\nНажмите «✅ ДА, удалить» или «❌ Отмена».",
        reply_markup=kb_confirm_delete()
    )


@dp.message(Flow.ResetDataConfirm)
async def on_reset_data_confirm(message: Message, state: FSMContext):
    if message.text != BTN_CONFIRM_DELETE:
        await message.answer("Отменено.")
        await state.clear()
        await show_reset_menu(message, state)
        return

    uid = message.from_user.id
    reset_all_user_data(uid)
    ensure_user(uid)

    await state.clear()
    await show_intro_then_name(message, state)


@dp.message(F.text == BTN_RESET_PASSWORD)
async def on_reset_password_start(message: Message, state: FSMContext):
    if not await guard_ensure_name(message, state):
        return
    uid = message.from_user.id
    u = get_user(uid)
    if not u or not u["pass_hash"]:
        await show_reset_menu(message, state)
        return

    await nav_set_return_to(state, "reset_menu")
    await state.set_state(Flow.ResetPwdOldPassword)
    await message.answer("Введите текущий пароль:", reply_markup=kb_cancel())


@dp.message(Flow.ResetPwdOldPassword)
async def on_reset_pwd_old(message: Message, state: FSMContext):
    pwd = (message.text or "").strip()
    if not verify_password(message.from_user.id, pwd):
        await message.answer("Неверный пароль. Попробуйте ещё раз.", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "reset_menu")
    await state.set_state(Flow.ResetPwdNew1)
    await message.answer("Введите новый пароль (минимум 4 символа):", reply_markup=kb_cancel())


@dp.message(Flow.ResetPwdNew1)
async def on_reset_pwd_new1(message: Message, state: FSMContext):
    pwd = (message.text or "").strip()
    if len(pwd) < 4:
        await message.answer("Пароль слишком короткий. Минимум 4 символа.", reply_markup=kb_cancel())
        return
    await nav_set_return_to(state, "reset_menu")
    await state.update_data(newpwd1=pwd)
    await state.set_state(Flow.ResetPwdNew2)
    await message.answer("Повторите новый пароль:", reply_markup=kb_cancel())


@dp.message(Flow.ResetPwdNew2)
async def on_reset_pwd_new2(message: Message, state: FSMContext):
    pwd2 = (message.text or "").strip()
    data = await state.get_data()
    pwd1 = data.get("newpwd1", "")
    if pwd1 != pwd2:
        await message.answer("Пароли не совпали. Введите новый пароль заново:", reply_markup=kb_cancel())
        await state.set_state(Flow.ResetPwdNew1)
        return

    set_password(message.from_user.id, pwd1)
    await state.clear()
    await message.answer("Пароль изменён.")
    await show_reset_menu(message, state)


# -------------------- FALLBACK (в самом конце) --------------------

@dp.message()
async def on_debt_choose_or_fallback(message: Message, state: FSMContext):
    st = await state.get_state()
    # Если мы в FSM-сценарии — не мешаем специализированным обработчикам
    if st is not None:
        return

    txt = (message.text or "").strip()
    m = DEBT_BTN_RE.match(txt)
    if m:
        if not await guard_ensure_name(message, state):
            return

        num = m.group(1)
        data = await state.get_data()
        mapping = data.get("debt_map", {}) or {}
        debt_id = mapping.get(num)
        if not debt_id:
            await show_debts_menu(message, state)
            return

        d = get_debt_by_id(message.from_user.id, int(debt_id))
        if not d or int(d["is_closed"]) == 1:
            await show_debts_menu(message, state)
            return

        total = float(d["amount"])
        paid = float(d["paid_amount"])
        remaining = max(0.0, total - paid)

        await nav_set_return_to(state, "debts_menu")
        await state.update_data(selected_debt_id=int(debt_id))
        await message.answer(
            f"Вы выбрали долг:\n"
            f"• {d['person']}\n"
            f"• Сумма: {fmt_money(total)}\n"
            f"• Уже оплачено: {fmt_money(paid)}\n"
            f"• Осталось: {fmt_money(remaining)}\n"
            f"• До: {d['due_date']}\n\n"
            f"Выберите действие:",
            reply_markup=kb_debt_actions()
        )
        return

    if not await guard_ensure_name(message, state):
        return
    name = user_name_or_empty(message.from_user.id)
    await message.answer(f"{name}, используйте кнопки меню.", reply_markup=kb_main())


# -------------------- RUN --------------------

async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN)

    me = await bot.get_me()
    print("========================================")
    print("Бот успешно запущен")
    print(f"Имя: {me.full_name}")
    print(f"Username: @{me.username}")
    print("Ожидание сообщений...")
    print("========================================")

    await dp.start_polling(bot)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())