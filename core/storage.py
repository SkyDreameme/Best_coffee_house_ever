import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def demo(name):
    return json.loads((ROOT / "data/demo" / f"{name}.json").read_text(encoding="utf8"))


@contextmanager
def transaction(write=False):
    path = Path(os.environ.get("DATABASE_PATH") or "data/app.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def _ensure_column(db, table, column, ddl):
    cols = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def initialize():
    statements = (ROOT / "core/schema.sql").read_text(encoding="utf-8").split(";")
    with transaction(True) as db:
        for statement in statements:
            if statement.strip():
                db.execute(statement)
        _ensure_column(db, "order_flow", "slot_closed_at", "TEXT")
        _ensure_column(db, "order_flow", "reminded_at", "TEXT")


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)


def seed(reset=False):
    from core.demo_orders import seed_orders

    users = demo("users")
    if not os.environ.get("MANAGER_PASSWORD"):
        raise SystemExit("Задайте MANAGER_PASSWORD в .env")
    descriptions = json.loads((ROOT / "core/descriptions.json").read_text(encoding="utf8"))
    initialize()
    with transaction(True) as db:
        if reset:
            for table in ("guest_events", "order_flow", "orders", "cart", "sessions", "guests",
                          "staff", "menu", "audit_log", "demo_loaded", "slot_config", "closed_slots"):
                db.execute(f"DELETE FROM {table}")
        settings = demo("settings")
        db.execute(
            """INSERT OR IGNORE INTO slot_config(id,window_start,window_end,step_min,slot_capacity,preorder_share)
               VALUES (1,?,?,?,?,?)""",
            (settings["window_start"], settings["window_end"], settings["step_min"],
             settings["slot_capacity"], settings["preorder_share"]),
        )
        for card in demo("menu"):
            card.setdefault("description", descriptions[str(card["id"])])
            db.execute("INSERT OR IGNORE INTO menu VALUES (?,?)", (card["id"], json.dumps(card)))
        if db.execute("INSERT OR IGNORE INTO demo_loaded VALUES ('guests')").rowcount:
            for guest in users["guests"]:
                db.execute("INSERT OR IGNORE INTO guests(id,name) VALUES (?,?)", (guest["tg_id"], guest["name"]))
        for staff in users["staff"]:
            password = os.environ.get(staff["password_env"])
            if not password:
                continue
            row = db.execute("SELECT * FROM staff WHERE login=?", (staff["login"],)).fetchone()
            if row and row["role"] == staff["role"] and secrets.compare_digest(
                password_hash(password, row["salt"]), row["digest"]
            ):
                continue
            salt = secrets.token_bytes(16)
            db.execute(
                """INSERT INTO staff VALUES (?,?,?,?) ON CONFLICT(login) DO UPDATE SET
                   role=excluded.role, salt=excluded.salt,digest=excluded.digest""",
                (staff["login"], staff["role"], salt, password_hash(password, salt)),
            )
            db.execute("DELETE FROM sessions WHERE login=?", (staff["login"],))
        seed_orders(db)
