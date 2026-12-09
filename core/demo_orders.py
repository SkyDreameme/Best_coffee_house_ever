import csv
import json
from datetime import datetime, timedelta

from core.orders import ZONE, save_order, slot_start, timestamp
from core.storage import ROOT, demo

PEAK_DAY = "2026-11-02"


def seed_orders(db):
    if not db.execute("INSERT OR IGNORE INTO demo_loaded VALUES ('orders')").rowcount:
        return
    with (ROOT / "data/demo/orders_history.csv").open(encoding="utf-8-sig", newline="") as source:
        for record in csv.DictReader(source, delimiter=";"):
            insert_record(db, record, record["date"], json.loads(record["items"]), record["accepted_at"])
    for record in demo("orders_peak40"):
        accepted_at = timestamp(slot_start(PEAK_DAY, record["slot"]) - timedelta(minutes=10))
        insert_record(db, record, PEAK_DAY, record["items"], accepted_at)


def insert_record(db, record, day, items, accepted_at):
    lines = [
        dict(line, subtotal=line["unit_price"] * line["qty"], in_stop_list=False)
        for line in items
    ]
    snapshot = {
        "lines": lines,
        "quantity": sum(line["qty"] for line in lines),
        "total_rub": int(record["total_rub"]),
    }
    save_order(
        db, int(record["guest_tg_id"]), snapshot, day, int(record["order_no"]), record["slot"],
        record["status"], float(record["load"]), normalize_time(accepted_at),
        normalize_time(record.get("ready_at")), normalize_time(record.get("issued_at")),
        record.get("cancel_reason") or None,
    )


def normalize_time(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return timestamp(parsed.astimezone(ZONE) if parsed.tzinfo else parsed.replace(tzinfo=ZONE))
