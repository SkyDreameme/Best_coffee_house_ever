import json
import os
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from core.storage import demo

SETTINGS = demo("settings")
ZONE = ZoneInfo(SETTINGS["timezone"])
ACCEPTED = "Принят"
PREPARING = "Готовится"
READY = "Готов"
ISSUED = "Выдан"
CANCELLED_BY_GUEST = "Отменён гостем"
CANCELLED_BY_BAR = "Отменён баром"
EXPIRED = "Просрочен"
CANCELLED = (CANCELLED_BY_GUEST, CANCELLED_BY_BAR)
NEXT_STATUS = {ACCEPTED: PREPARING, PREPARING: READY, READY: ISSUED}
ANONYMOUS_GUEST = 0

ORDER_SELECT = """
    SELECT orders.id, orders.guest, orders.snapshot, guests.name AS guest_name,
           order_flow.*
    FROM orders JOIN guests ON guests.id=orders.guest
    LEFT JOIN order_flow ON order_flow.order_id=orders.id
"""


def now():
    current = datetime.now(ZONE)
    override = os.environ.get("DEMO_TIME", "").strip()
    if not override:
        return current
    if len(override) <= 8:
        return datetime.combine(current.date(), time.fromisoformat(override), ZONE)
    value = datetime.fromisoformat(override)
    return value.replace(tzinfo=ZONE) if value.tzinfo is None else value.astimezone(ZONE)


def timestamp(value):
    return value.isoformat(timespec="seconds")


def slot_window(day):
    slot = datetime.combine(day, time.fromisoformat(SETTINGS["window_start"]), ZONE)
    end = datetime.combine(day, time.fromisoformat(SETTINGS["window_end"]), ZONE)
    while slot <= end:
        yield slot
        slot += timedelta(minutes=SETTINGS["step_min"])


def slot_start(day, slot):
    return datetime.fromisoformat(f"{day}T{slot}").replace(tzinfo=ZONE)


def order_view(row):
    snapshot = json.loads(row["snapshot"])
    if row["service_date"] is None:
        return {"id": row["id"], **snapshot}
    return {
        "id": row["id"], **snapshot,
        "date": row["service_date"], "number": f'{row["number"]:03d}', "slot": row["slot"],
        "status": row["status"], "load": row["load"], "accepted_at": row["accepted_at"],
        "ready_at": row["ready_at"], "issued_at": row["issued_at"], "cancel_reason": row["cancel_reason"],
    }


def audit(db, at, actor, action, entity_id, changes):
    db.execute(
        "INSERT INTO audit_log(at,actor,action,entity_id,changes) VALUES (?,?,?,?,?)",
        (timestamp(at), actor, action, entity_id, json.dumps(changes, ensure_ascii=False)),
    )


def save_order(db, guest, snapshot, day, number, slot, status, load, accepted_at,
               ready_at=None, issued_at=None, cancel_reason=None):
    order_id = db.execute(
        "INSERT INTO orders(guest,snapshot) VALUES (?,?)", (guest, json.dumps(snapshot))
    ).lastrowid
    db.execute(
        """INSERT INTO order_flow
           (order_id,service_date,number,slot,status,load,accepted_at,ready_at,issued_at,cancel_reason)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (order_id, day, number, slot, status, load, accepted_at, ready_at, issued_at, cancel_reason),
    )
    return order_id


def get_order(db, order_id):
    return db.execute(ORDER_SELECT + " WHERE orders.id=?", (order_id,)).fetchone()


def capacity():
    return Decimal(str(SETTINGS["slot_capacity"])) * Decimal(str(SETTINGS["preorder_share"]))


def slot_load(db, day, slot):
    loads = db.execute(
        "SELECT load FROM order_flow WHERE service_date=? AND slot=? AND status NOT IN (?,?)",
        (day, slot, *CANCELLED),
    )
    return sum((Decimal(str(row["load"])) for row in loads), Decimal(0))


def set_status(db, row, status, actor, at, reason=None):
    stamp = timestamp(at)
    db.execute(
        """UPDATE order_flow SET status=?, cancel_reason=?,
           ready_at=COALESCE(?, ready_at), issued_at=COALESCE(?, issued_at) WHERE order_id=?""",
        (status, reason, stamp if status == READY else None, stamp if status == ISSUED else None, row["id"]),
    )
    audit(db, at, actor, "order.status", row["id"], {"before": row["status"], "after": status})
    number = f'{row["number"]:03d}'
    messages = {
        READY: ("order.ready", f"Заказ № {number} готов. Заберите его у бариста."),
        CANCELLED_BY_BAR: ("order.cancelled", f"Заказ № {number} отменён баром. Причина: {reason}. Возврат выполнен (заглушка)."),
        EXPIRED: ("order.expired", f"Срок хранения заказа № {number} истёк. Возврат не предусмотрен."),
    }
    if status in messages and row["guest"] != ANONYMOUS_GUEST:
        kind, message = messages[status]
        db.execute(
            "INSERT INTO guest_events(guest,order_id,at,kind,message) VALUES (?,?,?,?,?)",
            (row["guest"], row["id"], stamp, kind, message),
        )


def expire_orders(db, at):
    keep = timedelta(minutes=SETTINGS["ready_keep_min"])
    rows = db.execute(
        ORDER_SELECT + " WHERE order_flow.status=? AND order_flow.ready_at<=?",
        (READY, timestamp(at - keep)),
    ).fetchall()
    for row in rows:
        expired_at = datetime.fromisoformat(row["ready_at"]) + keep
        set_status(db, row, EXPIRED, "system", expired_at)
