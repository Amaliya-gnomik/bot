# database.py - всё, что связано с базой данных SQLite (один файл schedule.db).

import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "schedule.db")

ROLES = ("boss", "employee")
PLATFORMS = ("Ozon", "WB", "Yandex", "OzonYandex")   # OzonYandex = два ПВЗ в одном комплексе (одна кнопка)
ADJUSTMENT_TYPES = ("fine", "bonus")

# Пункты выдачи (ПВЗ): (площадка, адрес). Чтобы добавить или убрать адрес - правьте этот список.
# OzonYandex - это Ozon и Яндекс вместе в одном комплексе: одна кнопка, одна смена.
POINTS = [
    ("OzonYandex", "Логинова 1к2"),
    ("WB", "Остафьевское шоссе 14 к1"),
    ("Ozon", "Остафьевское шоссе 14 к1"),
    ("Ozon", "Логинова 5 к1"),
    ("WB", "Тропарево"),
    ("WB", "Бутово"),
    ("WB", "Черт 202"),
    ("WB", "Новомосковская"),
]


@contextmanager
def get_db():
    """Открывает базу, сохраняет изменения и закрывает."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Создаёт таблицы, если их ещё нет."""
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                telegram_id INTEGER PRIMARY KEY,
                name        TEXT NOT NULL,
                role        TEXT NOT NULL DEFAULT 'employee'
                            CHECK (role IN ('boss', 'employee')),
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )""")
        old = db.execute("SELECT sql FROM sqlite_master WHERE name = 'availability'").fetchone()
        if old and "OzonYandex" not in old["sql"]:
            db.execute("DROP TABLE availability")   # старая версия таблицы (были только тестовые данные)
        db.execute("""
            CREATE TABLE IF NOT EXISTS availability (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL,
                date        TEXT NOT NULL,
                platform    TEXT NOT NULL CHECK (platform IN ('Ozon', 'WB', 'Yandex', 'OzonYandex')),
                address     TEXT NOT NULL DEFAULT '',
                start_h     INTEGER NOT NULL DEFAULT 9,
                end_h       INTEGER NOT NULL DEFAULT 21,
                is_assigned INTEGER NOT NULL DEFAULT 0,
                checkin     TEXT,
                checkout    TEXT,
                review      TEXT NOT NULL DEFAULT '',   -- '' / pending (в обработке) / approved / rejected
                FOREIGN KEY (employee_id) REFERENCES employees (telegram_id),
                UNIQUE (employee_id, date, platform, address)
            )""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS adjustments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL,
                type        TEXT NOT NULL CHECK (type IN ('fine', 'bonus')),
                amount      REAL NOT NULL CHECK (amount > 0),
                comment     TEXT,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (employee_id) REFERENCES employees (telegram_id)
            )""")


# ---------------- СОТРУДНИКИ ----------------

def add_employee(telegram_id: int, name: str, role: str = "employee"):
    """Добавляет сотрудника; если он уже есть - обновляет имя и роль."""
    if role not in ROLES:
        raise ValueError(f"Роль должна быть одной из {ROLES}")
    with get_db() as db:
        db.execute("""
            INSERT INTO employees (telegram_id, name, role) VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET name = excluded.name, role = excluded.role
        """, (telegram_id, name, role))


def get_employee(telegram_id: int):
    with get_db() as db:
        row = db.execute("SELECT * FROM employees WHERE telegram_id = ?", (telegram_id,)).fetchone()
        return dict(row) if row else None


def get_all_employees():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM employees ORDER BY name").fetchall()]


# ---------------- ДОСТУПНОСТЬ ----------------

def save_days(employee_id, dates, points, start_h=9, end_h=21):
    """Отметки сотрудника: каждая дата x каждый ПВЗ, с часами.
    points=[] - снять отметки (смены, уже поставленные в график, не трогаем).
    points = [{"platform": "Ozon", "address": "Логинова 1к2"}, ...]"""
    with get_db() as db:
        for d in dates:
            db.execute("DELETE FROM availability WHERE employee_id = ? AND date = ? AND is_assigned = 0",
                       (employee_id, d))
            for p in points:
                db.execute("INSERT OR IGNORE INTO availability (employee_id, date, platform, address, start_h, end_h) "
                           "VALUES (?, ?, ?, ?, ?, ?)", (employee_id, d, p["platform"], p["address"], start_h, end_h))


def get_availability(date_from: str = None, date_to: str = None, employee_id: int = None):
    """Доступность (с именами). Все параметры необязательны."""
    query = """
        SELECT a.id, a.date, a.platform, a.address, a.is_assigned, a.checkin, a.checkout, a.review,
               e.telegram_id, e.name, e.photo, a.start_h, a.end_h
        FROM availability a JOIN employees e ON e.telegram_id = a.employee_id
        WHERE 1 = 1
    """
    params = []
    if date_from:
        query += " AND a.date >= ?"; params.append(date_from)
    if date_to:
        query += " AND a.date <= ?"; params.append(date_to)
    if employee_id:
        query += " AND a.employee_id = ?"; params.append(employee_id)
    query += " ORDER BY a.date, e.name"
    with get_db() as db:
        return [dict(r) for r in db.execute(query, params).fetchall()]


def set_assigned(employee_id, date, assigned=True, platform=None):
    """Начальник ставит сотрудника в график / снимает (по площадке или на весь день)."""
    q = "UPDATE availability SET is_assigned = ? WHERE employee_id = ? AND date = ?"
    params = [1 if assigned else 0, employee_id, date]
    if platform:
        q += " AND platform = ?"; params.append(platform)
    with get_db() as db:
        db.execute(q, params)


def get_shifts(employee_id, approved_only=False):
    """Смены, на которые сотрудника поставили в график (approved_only - только одобренные начальником)."""
    q = ("SELECT date, platform, address, start_h, end_h, review, checkin, checkout FROM availability "
         "WHERE employee_id = ? AND is_assigned = 1")
    if approved_only:
        q += " AND review = 'approved'"
    with get_db() as db:
        return [dict(r) for r in db.execute(q + " ORDER BY date", (employee_id,)).fetchall()]


def get_row(rid):
    with get_db() as db:
        r = db.execute("SELECT * FROM availability WHERE id = ?", (rid,)).fetchone()
        return dict(r) if r else None


def set_checkin(rid, ts):
    with get_db() as db:
        db.execute("UPDATE availability SET checkin = ? WHERE id = ?", (ts, rid))


def set_checkout(rid, ts):
    """Ушёл со смены -> смена уходит начальнику на проверку (в обработке)."""
    with get_db() as db:
        db.execute("UPDATE availability SET checkout = ?, review = 'pending' WHERE id = ?", (ts, rid))


def set_review(rid, status):
    with get_db() as db:
        db.execute("UPDATE availability SET review = ? WHERE id = ?", (status, rid))


def get_reviews():
    """Смены, ожидающие проверки начальником."""
    with get_db() as db:
        rows = db.execute("""SELECT a.*, e.name, e.photo FROM availability a
            JOIN employees e ON e.telegram_id = a.employee_id
            WHERE a.review = 'pending' ORDER BY a.date""").fetchall()
        return [dict(r) for r in rows]


# ---------------- РЕКВИЗИТЫ ----------------

def get_requisites(employee_id):
    with get_db() as db:
        r = db.execute("SELECT inn, snils, passport, card FROM requisites WHERE employee_id = ?",
                       (employee_id,)).fetchone()
        return dict(r) if r else {"inn": "", "snils": "", "passport": "", "card": ""}


def save_requisites(employee_id, inn, snils, passport, card):
    with get_db() as db:
        db.execute("""INSERT INTO requisites (employee_id, inn, snils, passport, card) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(employee_id) DO UPDATE SET inn = excluded.inn, snils = excluded.snils,
            passport = excluded.passport, card = excluded.card""", (employee_id, inn, snils, passport, card))


# ---------------- ШТРАФЫ И БОНУСЫ ----------------

def add_adjustment(employee_id: int, type_: str, amount: float, comment: str = ""):
    if type_ not in ADJUSTMENT_TYPES:
        raise ValueError(f"Тип должен быть одним из {ADJUSTMENT_TYPES}")
    with get_db() as db:
        db.execute("INSERT INTO adjustments (employee_id, type, amount, comment) VALUES (?, ?, ?, ?)",
                   (employee_id, type_, amount, comment))


def get_adjustments(employee_id: int):
    with get_db() as db:
        rows = db.execute("SELECT * FROM adjustments WHERE employee_id = ? ORDER BY id DESC",
                          (employee_id,)).fetchall()
        return [dict(r) for r in rows]


# ---------------- ЗАЯВКИ (Обмен / Выходной / На выход) ----------------

def init_extra():
    init_db()
    with get_db() as db:
        db.execute("CREATE TABLE IF NOT EXISTS requisites (employee_id INTEGER PRIMARY KEY, "
                   "inn TEXT, snils TEXT, passport TEXT, card TEXT)")
        try:
            db.execute("ALTER TABLE employees ADD COLUMN photo TEXT")
        except sqlite3.OperationalError:
            pass  # колонка уже есть
        for col in ("partner_id INTEGER", "platform TEXT"):
            try:
                db.execute("ALTER TABLE requests ADD COLUMN " + col)
            except sqlite3.OperationalError:
                pass
        db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER NOT NULL,
            type TEXT NOT NULL, date TEXT NOT NULL, comment TEXT, partner_id INTEGER, platform TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (employee_id) REFERENCES employees (telegram_id))""")


def add_request(employee_id, date, platform, comment=""):
    """Заявка на обмен смены."""
    with get_db() as db:
        db.execute("INSERT INTO requests (employee_id, type, date, platform, comment) VALUES (?, 'Обмен', ?, ?, ?)",
                   (employee_id, date, platform, comment))


def get_request(rid):
    with get_db() as db:
        r = db.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        return dict(r) if r else None


def get_requests(employee_id=None):
    """Начальнику - все заявки; сотруднику - свои и те, где его просят заменить."""
    q = ("SELECT r.*, e.name, e.photo, p.name AS partner_name FROM requests r "
         "JOIN employees e ON e.telegram_id = r.employee_id "
         "LEFT JOIN employees p ON p.telegram_id = r.partner_id")
    params = []
    if employee_id:
        q += " WHERE r.employee_id = ? OR r.partner_id = ?"; params = [employee_id, employee_id]
    with get_db() as db:
        return [dict(r) for r in db.execute(q + " ORDER BY r.id DESC LIMIT 100", params).fetchall()]


def update_request(rid, status, partner_id=None):
    with get_db() as db:
        db.execute("UPDATE requests SET status = ?, partner_id = ? WHERE id = ?", (status, partner_id, rid))


def do_swap(from_id, to_id, date, platform):
    """Смена переходит от одного сотрудника к другому (после согласия второго)."""
    with get_db() as db:
        row = db.execute("SELECT id, address, start_h, end_h FROM availability "
                         "WHERE employee_id = ? AND date = ? AND platform = ? LIMIT 1",
                         (from_id, date, platform)).fetchone()
        if not row:
            return
        db.execute("DELETE FROM availability WHERE id = ?", (row["id"],))
        db.execute("""INSERT INTO availability (employee_id, date, platform, address, start_h, end_h, is_assigned)
                      VALUES (?, ?, ?, ?, ?, ?, 1)
                      ON CONFLICT(employee_id, date, platform, address)
                      DO UPDATE SET is_assigned = 1, start_h = excluded.start_h, end_h = excluded.end_h""",
                   (to_id, date, platform, row["address"], row["start_h"], row["end_h"]))


def get_all_adjustments():
    with get_db() as db:
        rows = db.execute("""SELECT a.*, e.name, e.photo FROM adjustments a
            JOIN employees e ON e.telegram_id = a.employee_id ORDER BY a.id DESC LIMIT 100""").fetchall()
        return [dict(r) for r in rows]


def set_photo(telegram_id, url):
    """Запоминает аватарку сотрудника из Telegram."""
    if url:
        with get_db() as db:
            db.execute("UPDATE employees SET photo = ? WHERE telegram_id = ?", (url, telegram_id))
