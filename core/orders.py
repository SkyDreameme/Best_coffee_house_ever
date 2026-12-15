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


def get_slot_config(db=None):
    """Получить текущую конфигурацию слотов из БД или демо."""
    if db is not None:
        row = db.execute("SELECT * FROM slot_config WHERE id=1").fetchone()
        if row:
            return dict(row)
    return demo("settings")


def capacity(db=None):
    """Максимальная нагрузка для предзаказов в слоте."""
    config = get_slot_config(db)
    return Decimal(str(config["slot_capacity"])) * Decimal(str(config["preorder_share"]))


def slot_window(day, config=None, db=None):
    """Генератор доступных слотов для дня."""
    config = config or get_slot_config(db)
    if config.get("is_closed"):
        return
    slot = datetime.combine(day, time.fromisoformat(config["window_start"]), ZONE)
    end = datetime.combine(day, time.fromisoformat(config["window_end"]), ZONE)
    while slot <= end:
        yield slot
        slot += timedelta(minutes=config["step_min"])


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


def slot_load(db, day, slot):
    loads = db.execute(
        "SELECT load FROM order_flow WHERE service_date=? AND slot=? AND status NOT IN (?,?)",
        (day, slot, *CANCELLED),
    )
    return sum((Decimal(str(row["load"])) for row in loads), Decimal(0))


def is_slot_closed(db, day, slot):
    return db.execute(
        "SELECT 1 FROM closed_slots WHERE service_date=? AND slot=?", (day, slot)
    ).fetchone() is not None


def available_slots(db, day, order_load, at=None, config=None):
    at = at or now()
    config = config or get_slot_config(db)
    day_str = day.isoformat() if hasattr(day, "isoformat") else str(day)
    day_obj = day if hasattr(day, "year") else datetime.fromisoformat(day_str).date()
    if day_obj.weekday() >= 5 or at.time() < time.fromisoformat(config["order_from"]):
        return []
    earliest = at + timedelta(minutes=config["min_lead_min"])
    limit = Decimal(str(config["slot_capacity"])) * Decimal(str(config["preorder_share"]))
    order_load = Decimal(str(order_load))
    if order_load > limit:
        return []
    result = []
    for dt in slot_window(day_obj, config, db):
        if dt < earliest:
            continue
        s = dt.strftime("%H:%M")
        if is_slot_closed(db, day_str, s):
            continue
        if slot_load(db, day_str, s) + order_load <= limit:
            result.append(s)
    return result


def set_status(db, row, status, actor, at, reason=None):
    stamp = timestamp(at)
    db.execute(
        """UPDATE order_flow SET status=?, cancel_reason=?,
           ready_at=COALESCE(?, ready_at), issued_at=COALESCE(?, issued_at),
           slot_closed_at=NULL WHERE order_id=?""",
        (status, reason, stamp if status == READY else None, stamp if status == ISSUED else None, row["id"]),
    )
    changes = {"before": row["status"], "after": status}
    if status in CANCELLED:
        changes["refund_rub"] = json.loads(row["snapshot"])["total_rub"]
    audit(db, at, actor, "order.status", row["id"], changes)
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
    config = get_slot_config(db)
    keep = timedelta(minutes=config["ready_keep_min"])
    rows = db.execute(
        ORDER_SELECT + " WHERE order_flow.status=? AND order_flow.ready_at<=?",
        (READY, timestamp(at - keep)),
    ).fetchall()
    for row in rows:
        expired_at = datetime.fromisoformat(row["ready_at"]) + keep
        set_status(db, row, EXPIRED, "system", expired_at)


def process_scheduled_events(db, at):
    """Обрабатывает автоотмену по закрытым слотам (BR-14) и напоминания за 5 минут (FR-G12)."""
    config = get_slot_config(db)
    cancel_lead = timedelta(minutes=config["cancel_before_min"])
    day_str = at.date().isoformat()
    rows = db.execute(
        ORDER_SELECT + " WHERE order_flow.status=? AND order_flow.service_date<=?",
        (ACCEPTED, day_str),
    ).fetchall()
    for row in rows:
        start_dt = slot_start(row["service_date"], row["slot"])
        # BR-14: если слот закрыт, а гость не перенёс заказ, за 5 минут до слота отменяем автоматически
        if row["slot_closed_at"] and at >= start_dt - cancel_lead:
            reason = row["cancel_reason"] or "Слот закрыт, альтернатива не выбрана"
            set_status(db, row, CANCELLED_BY_BAR, "system", at, reason=reason)
            continue
        # FR-G12: напоминание за 5 минут до начала слота
        if not row["reminded_at"] and not row["slot_closed_at"] and (start_dt - cancel_lead) <= at < start_dt:
            stamp = timestamp(at)
            db.execute("UPDATE order_flow SET reminded_at=? WHERE order_id=?", (stamp, row["id"]))
            if row["guest"] != ANONYMOUS_GUEST:
                number = f'{row["number"]:03d}'
                db.execute(
                    "INSERT INTO guest_events(guest,order_id,at,kind,message) VALUES (?,?,?,?,?)",
                    (row["guest"], row["id"], stamp, "order.reminder",
                     f"Напоминание: ваш заказ № {number} запланирован на слот {row['slot']}."),
                )
