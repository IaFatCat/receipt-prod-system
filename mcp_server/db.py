"""Demo registry DB of ТОВ «Приклад Авто»: employees, advance reports (авансові звіти), registered receipts.

Seeding is the ONLY writer. The MCP server opens the file read-only (mode=ro + query_only).
Limits are NOT here: they live in the policy documents (RAG corpus of block 2).
"""
from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE employees (id TEXT PRIMARY KEY, name TEXT, department TEXT, role TEXT);
CREATE TABLE advance_reports (
  report_id TEXT PRIMARY KEY, employee_id TEXT, destination TEXT, trip_start TEXT, trip_end TEXT,
  advance_uah REAL, status TEXT
);
CREATE TABLE receipts (
  fiscal_number TEXT PRIMARY KEY, employee_id TEXT, receipt_date TEXT, amount REAL,
  currency TEXT, category TEXT, seller TEXT, report_id TEXT
);
CREATE INDEX ix_receipts_emp_date ON receipts(employee_id, receipt_date);
"""

EMPLOYEES = [
    ("emp-001", "Олена Коваль", "sales", "employee"),
    ("emp-002", "Петро Мельник", "service", "employee"),
    ("emp-003", "Ірина Бойко", "accounting", "accountant"),
    ("emp-004", "Андрій Шевчук", "sales", "manager"),
]

SELLERS = {
    "accommodation": ["Готель Дніпро", "Hotel Ukraine Lviv", "Ibis Kyiv"],
    "transport": ["Укрзалізниця", "Uklon", "Bolt"],
    "fuel": ["WOG", "ОККО", "SOCAR"],
    "meals": ["Пузата Хата", "Сільпо", "Львівські круасани"],
}
CITIES = ["Львів", "Одеса", "Дніпро", "Харків", "Вінниця", "Ужгород"]


def seed(path: Path, overwrite: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not overwrite:
            return path
        path.unlink()
    rnd = random.Random(42)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO employees VALUES (?,?,?,?)", EMPLOYEES)

    receipts, reports = [], []
    # emp-001: 60 receipts across 2026 in 6 closed reports → "check every receipt" exceeds the budget
    for r in range(6):
        rid = f"AR-2026-{r + 1:03d}"
        start = date(2026, 1, 10) + timedelta(days=r * 50)
        for i in range(10):
            n = r * 10 + i + 1
            cat = rnd.choice(list(SELLERS))
            d = start + timedelta(days=i % 5)
            receipts.append((f"30000000{n:02d}", "emp-001", d.isoformat(), round(rnd.uniform(80, 3200), 2), "UAH",
                             cat, rnd.choice(SELLERS[cat]), rid))
        reports.append((rid, "emp-001", CITIES[r], start.isoformat(), (start + timedelta(days=4)).isoformat(),
                        8000.0, "closed"))
    # emp-001: current open reports (no receipts yet)
    reports.append(("AR-2026-012", "emp-001", "Львів", "2026-11-17", "2026-11-21", 6000.0, "open"))
    reports.append(("AR-2026-015", "emp-001", "Харків", "2026-11-24", "2026-11-27", 4000.0, "open"))
    # emp-002 (another department)
    for i in range(1, 11):
        cat = rnd.choice(["fuel", "accommodation", "meals"])
        d = date(2026, 3, 2) + timedelta(days=i % 4)
        receipts.append((f"40000000{i:02d}", "emp-002", d.isoformat(), round(rnd.uniform(150, 2800), 2), "UAH",
                         cat, rnd.choice(SELLERS[cat]), "AR-2026-101"))
    reports.append(("AR-2026-101", "emp-002", "Одеса", "2026-03-02", "2026-03-05", 7000.0, "closed"))

    con.executemany("INSERT INTO advance_reports VALUES (?,?,?,?,?,?,?)", reports)
    con.executemany("INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?)", receipts)
    con.commit()
    con.close()
    return path


def connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    con.execute("PRAGMA query_only = ON")
    con.row_factory = sqlite3.Row
    return con
