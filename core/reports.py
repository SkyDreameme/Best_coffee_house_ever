import csv
import io
import json
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal

from core.orders import CANCELLED, EXPIRED, capacity, slot_window


def daily_summary(db, day):
    rows = db.execute(
        """SELECT order_flow.*, orders.snapshot FROM order_flow JOIN orders ON orders.id=order_id
           WHERE service_date=? ORDER BY accepted_at, number""",
        (day.isoformat(),),
    ).fetchall()
    durations = []
    quantities = Counter()
    names = {}
    counts = Counter()
    loads = defaultdict(Decimal)
    statuses = Counter(row["status"] for row in rows)
    for row in rows:
        if row["ready_at"]:
            accepted = datetime.fromisoformat(row["accepted_at"])
            ready = datetime.fromisoformat(row["ready_at"])
            durations.append((ready - accepted).total_seconds())
        if row["status"] in CANCELLED:
            continue
        slot = row["slot"]
        counts[slot] += 1
        loads[slot] += Decimal(str(row["load"]))
        for line in json.loads(row["snapshot"])["lines"]:
            quantities[line["item_id"]] += line["qty"]
            names[line["item_id"]] = line["name"]
    total = len(rows)
    cancelled = sum(statuses[status] for status in CANCELLED)
    expired = statuses[EXPIRED]
    limit = capacity(db)
    slots = []
    for value in slot_window(day, db=db):
        slot = value.strftime("%H:%M")
        slots.append(dict(slot=slot, order_count=counts[slot], load=float(loads[slot]), capacity=float(limit)))
    top = sorted(quantities, key=lambda item: (-quantities[item], item))[:5]
    return {
        "date": day.isoformat(),
        "order_count": total,
        "avg_ready_seconds": round(sum(durations) / len(durations), 2) if durations else None,
        "cancelled_count": cancelled,
        "cancelled_share": cancelled / total if total else 0,
        "expired_count": expired,
        "expired_share": expired / total if total else 0,
        "top_items": [dict(item_id=item, name=names[item], quantity=quantities[item]) for item in top],
        "slots": slots,
    }


def excel_csv(summary):
    def number(value):
        return str(value).replace(".", ",") if value is not None else ""

    def cell(value):
        if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
            return "'" + value
        return value

    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerows([
        ("Дата", summary["date"]),
        ("Число заказов", summary["order_count"]),
        ("Среднее время от принятия до готовности, с", number(summary["avg_ready_seconds"])),
        ("Отменено", summary["cancelled_count"]),
        ("Доля отмен, %", number(round(100 * summary["cancelled_share"], 2))),
        ("Просрочено", summary["expired_count"]),
        ("Доля просрочек, %", number(round(100 * summary["expired_share"], 2))),
        (),
        ("Код позиции", "Название", "Количество"),
    ])
    for item in summary["top_items"]:
        writer.writerow((item["item_id"], cell(item["name"]), item["quantity"]))
    writer.writerow(())
    writer.writerow(("Слот", "Число заказов", "Нагрузка, барист-мин", "Лимит, барист-мин"))
    for slot in summary["slots"]:
        writer.writerow((slot["slot"], slot["order_count"], number(slot["load"]), number(slot["capacity"])))
    return stream.getvalue().encode("utf-8-sig")
