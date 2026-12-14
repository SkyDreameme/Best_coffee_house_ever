import asyncio
import hashlib
import json
import os
import secrets
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import date, time as wall_time, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from core import orders
from core.reports import daily_summary, excel_csv
from core.storage import ROOT, demo, initialize, password_hash, transaction
from core.telegram import delivery_worker


@asynccontextmanager
async def lifespan(app):
    initialize()
    stop = asyncio.Event()
    workers = [asyncio.create_task(expiration_worker(stop))]
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:
        workers.append(asyncio.create_task(delivery_worker(stop, token)))
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*workers)


def sweep_expired(at=None):
    at = at or orders.now()
    cutoff = orders.timestamp(at - timedelta(minutes=orders.SETTINGS["ready_keep_min"]))
    with transaction() as db:
        due = db.execute(
            "SELECT 1 FROM order_flow WHERE status=? AND ready_at<=? LIMIT 1", (orders.READY, cutoff)
        ).fetchone()
        pending = db.execute(
            "SELECT 1 FROM order_flow WHERE status=? AND service_date<=? LIMIT 1",
            (orders.ACCEPTED, at.date().isoformat()),
        ).fetchone()
    if due or pending:
        with transaction(True) as db:
            if due:
                orders.expire_orders(db, at)
            if pending:
                orders.process_scheduled_events(db, at)


async def expiration_worker(stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            await asyncio.to_thread(sweep_expired)


app = FastAPI(title="Первый глоток · И2", lifespan=lifespan)
mods = demo("modifiers")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Login(Body):
    login: str
    password: str


class Checkout(Body):
    slot: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    payment_success: bool
    cart_version: str | None = None


class RescheduleSlot(Body):
    slot: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class GuestProfile(Body):
    name: str = Field(min_length=1, max_length=128)


class StopList(Body):
    in_stop_list: bool


class StatusChange(Body):
    status: str
    reason: str | None = Field(default=None, max_length=300)


class Consent(Body):
    accepted: bool


class Quantity(Body):
    qty: int = Field(ge=1, le=5)


class Line(Quantity):
    item_id: int
    size: str = "M"
    milk: str | None = None
    syrup: bool = False
    extra_shot: int = Field(default=0, ge=0)


class Edit(Body):
    name: str | None = Field(None, min_length=1)
    price_m: int | None = Field(None, gt=0)
    description: str | None = Field(None, min_length=1)
    allergens: list[str] | None = None
    load: float | None = Field(None, gt=0)
    in_stop_list: bool | None = None


class SlotConfigPatch(Body):
    window_start: str | None = Field(None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    window_end: str | None = Field(None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    step_min: int | None = Field(None, ge=1, le=60)
    slot_capacity: float | None = Field(None, gt=0)
    preorder_share: float | None = Field(None, gt=0, le=1)


class CloseSlots(Body):
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    start_slot: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end_slot: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    reason: str = Field(min_length=1, max_length=300)
    immediate_cancel: bool = True


def guest(x_bot_key: Annotated[str, Header()], x_guest_id: Annotated[int, Header()]):
    secret = os.environ.get("SECRET_KEY")
    if not secret or not secrets.compare_digest(x_bot_key.encode(), secret.encode()):
        raise HTTPException(403, "Требуется доверенный клиент бота")
    if not 0 < x_guest_id < 2**63:
        raise HTTPException(404, "Гость не найден")
    return x_guest_id


@contextmanager
def guest_transaction(user, write=False):
    with transaction(write) as db:
        if not db.execute("SELECT 1 FROM guests WHERE id=?", (user,)).fetchone():
            raise HTTPException(404, "Гость не найден")
        yield db


Guest = Annotated[int, Depends(guest)]
bearer = HTTPBearer(auto_error=False)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def staff_member(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if not auth:
        raise HTTPException(401, "Требуется вход")
    with transaction() as db:
        row = db.execute("SELECT login, role FROM sessions JOIN staff USING(login) WHERE token=? AND expires>?",
                         (token_hash(auth.credentials), int(time.time()))).fetchone()
    if not row:
        raise HTTPException(403, "Нет доступа")
    return dict(row)


def manager(staff: Annotated[dict, Depends(staff_member)]):
    if staff["role"] != "manager":
        raise HTTPException(403, "Нет доступа")
    return staff


def barista(staff: Annotated[dict, Depends(staff_member)]):
    if staff["role"] not in ("barista", "manager"):
        raise HTTPException(403, "Нет доступа")
    return staff


Manager = Annotated[dict, Depends(manager)]
Barista = Annotated[dict, Depends(barista)]


@app.post("/manager/login")
def manager_login(body: Login):
    result = login(body, manager_only=True)
    return {key: result[key] for key in ("access_token", "token_type")}


@app.post("/staff/login")
def staff_login(body: Login):
    return login(body)


def login(body, manager_only=False):
    with transaction(True) as db:
        row = db.execute("SELECT * FROM staff WHERE login=?", (body.login,)).fetchone()
        if not row or (manager_only and row["role"] != "manager") or not secrets.compare_digest(
            password_hash(body.password, row["salt"]), row["digest"]
        ):
            raise HTTPException(401, "Неверные учётные данные")
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (token_hash(token), body.login, now + 3600))
        return {"access_token": token, "token_type": "bearer", "role": row["role"]}


def card_by_id(db, item):
    row = db.execute("SELECT card FROM menu WHERE id=?", (item,)).fetchone()
    if not row:
        raise HTTPException(404, "Позиция не найдена")
    return json.loads(row["card"])


@app.get("/menu/categories")
def categories():
    with transaction() as db:
        return [r[0] for r in db.execute("SELECT DISTINCT json_extract(card,'$.category') FROM menu ORDER BY 1")]


@app.get("/menu")
def menu(category: str | None = None, exclude_allergen: str | None = None):
    with transaction() as db:
        cards = [json.loads(r[0]) for r in db.execute("SELECT card FROM menu ORDER BY id")]
        if category is not None:
            cards = [c for c in cards if c["category"] == category]
        if exclude_allergen:
            needle = exclude_allergen.strip().casefold()
            cards = [c for c in cards if all(a.casefold() != needle for a in c.get("allergens", []))]
        return cards


@app.get("/menu/{item}")
def get_card(item: int):
    with transaction() as db:
        return card_by_id(db, item)


@app.get("/manager/menu", dependencies=[Depends(manager)])
def manager_menu():
    return menu()


def update_card(db, item, changes, actor):
    before = card_by_id(db, item)
    card = before | changes
    if any(card["price_m"] + mods["size"][size] <= 0 for size in card["sizes"]):
        raise HTTPException(422, "Цена каждого доступного размера должна быть положительной")
    diff = {key: {"before": before[key], "after": value}
            for key, value in changes.items() if before[key] != value}
    if diff:
        db.execute("UPDATE menu SET card=? WHERE id=?", (json.dumps(card), item))
        orders.audit(db, orders.now(), actor, "menu.update", item, diff)
    return card


@app.patch("/manager/menu/{item}")
def edit(item: int, body: Edit, staff: Manager):
    changes = body.model_dump(exclude_unset=True)
    if not changes or None in changes.values():
        raise HTTPException(422, "Передайте непустые поля")
    with transaction(True) as db:
        return update_card(db, item, changes, staff["login"])


# ---------------------------------------------------------------------------
# Slots configuration  (M-02, M-03, M-04, G-11 — Backend A)
# ---------------------------------------------------------------------------

@app.get("/manager/slots", dependencies=[Depends(manager)])
def get_slots_config():
    """Текущие настройки окна слотов (AC-14)."""
    with transaction() as db:
        row = db.execute("SELECT * FROM slot_config WHERE id=1").fetchone()
        if not row:
            raise HTTPException(500, "Конфигурация слотов не найдена")
        config = dict(row)
        config["preorder_limit"] = round(config["slot_capacity"] * config["preorder_share"], 4)
        return config


@app.patch("/manager/slots")
def patch_slots_config(body: SlotConfigPatch, staff: Manager):
    """Изменить настройки окна слотов (AC-14)."""
    changes = body.model_dump(exclude_unset=True)
    if not changes or None in changes.values():
        raise HTTPException(422, "Заполните настройки слотов")

    with transaction(True) as db:
        row = db.execute("SELECT * FROM slot_config WHERE id=1").fetchone()
        if not row:
            raise HTTPException(500, "Конфигурация слотов не найдена")
        before = dict(row)

        new_capacity = changes.get("slot_capacity", before["slot_capacity"])
        new_share = changes.get("preorder_share", before["preorder_share"])
        new_limit = Decimal(str(new_capacity)) * Decimal(str(new_share))

        new_start = changes.get("window_start", before["window_start"])
        new_end = changes.get("window_end", before["window_end"])
        if new_start >= new_end:
            raise HTTPException(422, "window_start должен быть раньше window_end")

        at = orders.now()
        day = at.date().isoformat()
        slots_today = db.execute(
            "SELECT slot, SUM(load) as total FROM order_flow "
            "WHERE service_date=? AND status NOT IN (?,?) GROUP BY slot",
            (day, *orders.CANCELLED),
        ).fetchall()
        # Разрешаем уменьшить лимит даже если текущая загрузка слота выше нового лимита:
        # существующие заказы остаются, но новые заказы в этот слот не пройдут (AC-14).

        set_parts = ", ".join(f"{k}=?" for k in changes)
        db.execute(f"UPDATE slot_config SET {set_parts} WHERE id=1", list(changes.values()))

        diff = {k: {"before": before[k], "after": v} for k, v in changes.items() if before[k] != v}
        if diff:
            orders.audit(db, at, staff["login"], "slot_config.update", 1, diff)

        updated = db.execute("SELECT * FROM slot_config WHERE id=1").fetchone()
        result = dict(updated)
        result["preorder_limit"] = round(result["slot_capacity"] * result["preorder_share"], 4)
        return result


@app.post("/manager/slots/close")
def close_slots(body: CloseSlots, staff: Manager):
    """Закрыть диапазон слотов, уведомить гостей и предложить альтернативы (AC-22, BR-14)."""
    try:
        interval = date.fromisoformat(body.end_date) - date.fromisoformat(body.start_date)
        if interval.days > 365:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Проверьте даты. Допустимый период — до года")
    if body.start_date > body.end_date:
        raise HTTPException(422, "start_date должна быть не позже end_date")
    if body.start_slot > body.end_slot:
        raise HTTPException(422, "start_slot должен быть не позже end_slot")

    at = orders.now()
    stamp = orders.timestamp(at)
    cancelled_orders = []

    with transaction(True) as db:
        config = orders.get_slot_config(db)
        cur_day = date.fromisoformat(body.start_date)
        last_day = date.fromisoformat(body.end_date)
        while cur_day <= last_day:
            for dt in orders.slot_window(cur_day, config, db):
                s = dt.strftime("%H:%M")
                if body.start_slot <= s <= body.end_slot:
                    db.execute(
                        "INSERT OR REPLACE INTO closed_slots(service_date, slot, reason) VALUES (?,?,?)",
                        (cur_day.isoformat(), s, body.reason),
                    )
            if cur_day == last_day:
                break
            cur_day += timedelta(days=1)

        rows = db.execute(
            orders.ORDER_SELECT + """
            WHERE order_flow.status=?
              AND order_flow.service_date >= ?
              AND order_flow.service_date <= ?
              AND order_flow.slot >= ?
              AND order_flow.slot <= ?
            """,
            (orders.ACCEPTED, body.start_date, body.end_date, body.start_slot, body.end_slot),
        ).fetchall()

        for row in rows:
            cancel_reason = body.reason
            alternatives = orders.available_slots(db, row["service_date"], row["load"], at, config)
            alt_text = f" Доступные слоты: {', '.join(alternatives[:5])}." if alternatives else ""
            if body.immediate_cancel:
                db.execute(
                    "UPDATE order_flow SET status=?, cancel_reason=? WHERE order_id=?",
                    (orders.CANCELLED_BY_BAR, cancel_reason, row["id"]),
                )
                orders.audit(db, at, staff["login"], "order.status", row["id"],
                             {"before": row["status"], "after": orders.CANCELLED_BY_BAR,
                              "reason": cancel_reason})
                number = f'{row["number"]:03d}'
                message = (
                    f"Заказ № {number} на слот {row['slot']} отменён. "
                    f"Причина: {cancel_reason}. "
                    f"Возврат выполнен (заглушка). "
                    f"Пожалуйста, выберите другое время.{alt_text}"
                )
                if row["guest"] != orders.ANONYMOUS_GUEST:
                    db.execute(
                        "INSERT INTO guest_events(guest,order_id,at,kind,message) VALUES (?,?,?,?,?)",
                        (row["guest"], row["id"], stamp, "order.cancelled", message),
                    )
            else:
                db.execute(
                    "UPDATE order_flow SET slot_closed_at=?, cancel_reason=? WHERE order_id=?",
                    (stamp, cancel_reason, row["id"]),
                )
                number = f'{row["number"]:03d}'
                message = (
                    f"Слот {row['slot']} для заказа № {number} закрыт ({cancel_reason}). "
                    f"Выберите другой слот, иначе заказ будет отменён за 5 минут до времени выдачи.{alt_text}"
                )
                if row["guest"] != orders.ANONYMOUS_GUEST:
                    db.execute(
                        "INSERT INTO guest_events(guest,order_id,at,kind,message) VALUES (?,?,?,?,?)",
                        (row["guest"], row["id"], stamp, "slot.closed", message),
                    )

            cancelled_orders.append({
                "order_id": row["id"],
                "number": f'{row["number"]:03d}',
                "guest_name": row["guest_name"],
                "slot": row["slot"],
                "date": row["service_date"],
                "alternatives": alternatives,
            })

        orders.audit(db, at, staff["login"], "slot.close", 0, {
            "start_date": body.start_date,
            "end_date": body.end_date,
            "start_slot": body.start_slot,
            "end_slot": body.end_slot,
            "reason": body.reason,
            "cancelled_count": len(cancelled_orders),
        })

    return {"cancelled": cancelled_orders, "count": len(cancelled_orders)}


# ---------------------------------------------------------------------------
# Guest endpoints
# ---------------------------------------------------------------------------

@app.get("/me/start")
def start(user: Guest):
    with guest_transaction(user) as db:
        row = db.execute("SELECT name, consent FROM guests WHERE id=?", (user,)).fetchone()
        return {"guest_id": user, "name": row["name"], "consent": bool(row["consent"])}


@app.put("/me/consent")
def consent(body: Consent, user: Guest):
    with guest_transaction(user, write=True) as db:
        db.execute("UPDATE guests SET consent=? WHERE id=?", (body.accepted, user))
    return body


def unit_price(card, opts):
    size, milk = opts["size"], opts["milk"]
    if size not in card["sizes"] or (milk is not None and (not card["milk"] or milk not in mods["milk"])):
        raise HTTPException(422, "Недопустимый объём или молоко")
    if (opts["syrup"] and not card["syrup"]) or (opts["extra_shot"] and not card["extra_shot"]):
        raise HTTPException(422, "Добавка недоступна")
    return (card["price_m"] + mods["size"][size] + mods["milk"].get(milk, 0)
            + opts["syrup"] * mods["syrup"] + opts["extra_shot"] * mods["extra_shot"]["price"])


def basket(db, user):
    lines = []
    for row in db.execute("SELECT cart.*,menu.card FROM cart JOIN menu ON item=menu.id WHERE guest=? ORDER BY cart.id", (user,)):
        opts = json.loads(row["options"])
        card = json.loads(row["card"])
        price = unit_price(card, opts)
        lines.append(dict(line_id=row["id"], item_id=row["item"], name=card["name"], qty=row["qty"],
                          unit_price=price, subtotal=price * row["qty"], in_stop_list=card["in_stop_list"], **opts))
    count = sum(line["qty"] for line in lines)
    if count > 5:
        raise HTTPException(409, "В корзине допускается до пяти единиц")
    return dict(lines=lines, quantity=count, total_rub=sum(line["subtotal"] for line in lines))


@app.get("/me/slots")
def guest_slots(user: Guest):
    at = orders.now()
    with guest_transaction(user) as db:
        config = orders.get_slot_config(db)
        cart = basket(db, user)
        shot_load = Decimal(str(mods["extra_shot"]["load"]))
        load = Decimal(0)
        for line in cart["lines"]:
            card = card_by_id(db, line["item_id"])
            load += (Decimal(str(card["load"])) + line["extra_shot"] * shot_load) * line["qty"]
        return {
            "date": at.date().isoformat(),
            "load": float(load), "limit": float(orders.capacity(db)),
            "window": config["window_start"] + "–" + config["window_end"],
            "slots": orders.available_slots(db, at.date(), load, at, config),
        }


@app.get("/me/cart")
def get_cart(user: Guest):
    with guest_transaction(user) as db:
        return basket(db, user)


@app.post("/me/cart/lines")
def add(body: Line, user: Guest):
    with guest_transaction(user, write=True) as db:
        card = card_by_id(db, body.item_id)
        if card["in_stop_list"]:
            raise HTTPException(409, "Позиция в стоп-листе")
        opts = body.model_dump(exclude={"item_id", "qty"})
        if card["milk"] and opts["milk"] is None:
            opts["milk"] = "коровье"
        unit_price(card, opts)
        if basket(db, user)["quantity"] + body.qty > 5:
            raise HTTPException(409, "В корзине допускается до пяти единиц")
        db.execute("INSERT INTO cart(guest,item,options,qty) VALUES (?,?,?,?) "
                   "ON CONFLICT(guest,item,options) DO UPDATE SET qty=qty+excluded.qty",
                   (user, body.item_id, json.dumps(opts), body.qty))
        return basket(db, user)


@app.patch("/me/cart/lines/{line}")
def change(line: int, body: Quantity, user: Guest):
    with guest_transaction(user, write=True) as db:
        current = db.execute("SELECT qty,item FROM cart WHERE id=? AND guest=?", (line, user)).fetchone()
        if not current:
            raise HTTPException(404, "Строка не найдена")
        if body.qty > current["qty"] and card_by_id(db, current["item"])["in_stop_list"]:
            raise HTTPException(409, "Позиция в стоп-листе")
        db.execute("UPDATE cart SET qty=? WHERE id=? AND guest=?", (body.qty, line, user))
        return basket(db, user)


@app.delete("/me/cart/lines/{line}")
def remove(line: int, user: Guest):
    with guest_transaction(user, write=True) as db:
        if not db.execute("DELETE FROM cart WHERE id=? AND guest=?", (line, user)).rowcount:
            raise HTTPException(404, "Строка не найдена")
        return basket(db, user)


@app.post("/me/orders", status_code=201)
def checkout(user: Guest, body: Checkout | None = None):
    with guest_transaction(user, write=True) as db:
        if not db.execute("SELECT consent FROM guests WHERE id=?", (user,)).fetchone()[0]:
            raise HTTPException(403, "Требуется согласие")
        snapshot = basket(db, user)
        if not snapshot["lines"] or any(line["in_stop_list"] for line in snapshot["lines"]):
            raise HTTPException(409, "Корзина пуста или содержит недоступную позицию")

        if body and body.cart_version:
            from core.cart import cart_version
            if cart_version(snapshot) != body.cart_version:
                raise HTTPException(409, "Состав или цена изменились. Проверьте корзину")
        if body is None:
            snapshot["status"] = "Демо"
            order_id = db.execute(
                "INSERT INTO orders(guest,snapshot) VALUES (?,?)", (user, json.dumps(snapshot))
            ).lastrowid
        else:
            order_id = place_preorder(db, user, snapshot, body, orders.now())
        db.execute("DELETE FROM cart WHERE guest=?", (user,))
        return orders.order_view(orders.get_order(db, order_id))


def place_preorder(db, user, snapshot, body, at):
    config = orders.get_slot_config(db)
    day = at.date().isoformat()
    slot = orders.slot_start(day, body.slot)
    earliest = at + timedelta(minutes=config["min_lead_min"])
    if (at.weekday() >= 5
            or at.time() < wall_time.fromisoformat(config["order_from"])
            or slot < earliest
            or orders.is_slot_closed(db, day, body.slot)
            or slot not in orders.slot_window(at.date(), config, db)):
        raise HTTPException(409, "Слот недоступен для предзаказа")
    shot_load = Decimal(str(mods["extra_shot"]["load"]))
    load = Decimal(0)
    for line in snapshot["lines"]:
        card = card_by_id(db, line["item_id"])
        unit_load = Decimal(str(card["load"])) + line["extra_shot"] * shot_load
        line["unit_load"] = float(unit_load)
        load += unit_load * line["qty"]
    limit = Decimal(str(config["slot_capacity"])) * Decimal(str(config["preorder_share"]))
    if load > limit:
        raise HTTPException(409, "Уменьшите корзину: заказ превышает лимит слота")
    if orders.slot_load(db, day, body.slot) + load > limit:
        raise HTTPException(409, "В слоте недостаточно места")
    if not body.payment_success:
        raise HTTPException(409, "Оплата отклонена. Корзина сохранена")
    number = db.execute(
        "SELECT COALESCE(MAX(number), 0) + 1 FROM order_flow WHERE service_date=?", (day,)
    ).fetchone()[0]
    if number > 999:
        raise HTTPException(409, "Достигнут предел номеров заказов на сегодня")
    order_id = orders.save_order(
        db, user, snapshot, day, number, body.slot, orders.ACCEPTED, float(load), orders.timestamp(at)
    )
    orders.audit(db, at, "system", "order.status", order_id, {"before": None, "after": orders.ACCEPTED})
    return order_id


@app.post("/me/orders/{order}/cancel")
def guest_cancel_order(order: int, user: Guest):
    at = orders.now()
    sweep_expired(at)
    with guest_transaction(user, write=True) as db:
        row = orders.get_order(db, order)
        if not row or row["guest"] != user or row["service_date"] is None:
            raise HTTPException(404, "Предзаказ не найден")
        if row["status"] != orders.ACCEPTED:
            raise HTTPException(409, "Заказ уже нельзя отменить")
        config = orders.get_slot_config(db)
        deadline = orders.slot_start(row["service_date"], row["slot"]) - timedelta(minutes=config["cancel_before_min"])
        if at > deadline:
            raise HTTPException(409, "Срок отмены заказа истёк (менее 5 минут до слота)")
        orders.set_status(db, row, orders.CANCELLED_BY_GUEST, f"guest:{user}", at, reason="Отменён гостем")
        return orders.order_view(orders.get_order(db, order))


@app.post("/me/orders/{order}/reschedule")
def guest_reschedule_order(order: int, body: RescheduleSlot, user: Guest):
    at = orders.now()
    sweep_expired(at)
    with guest_transaction(user, write=True) as db:
        row = orders.get_order(db, order)
        if not row or row["guest"] != user or row["service_date"] is None:
            raise HTTPException(404, "Предзаказ не найден")
        if row["status"] != orders.ACCEPTED:
            raise HTTPException(409, "Перенести можно только принятый заказ")
        config = orders.get_slot_config(db)
        day = row["service_date"]
        target = orders.slot_start(day, body.slot)
        earliest = at + timedelta(minutes=config["min_lead_min"])
        if (target < earliest
                or orders.is_slot_closed(db, day, body.slot)
                or target not in orders.slot_window(date.fromisoformat(day), config, db)):
            raise HTTPException(409, "Выбранный слот недоступен")
        limit = Decimal(str(config["slot_capacity"])) * Decimal(str(config["preorder_share"]))
        if orders.slot_load(db, day, body.slot) + Decimal(str(row["load"])) > limit:
            raise HTTPException(409, "В выбранном слоте недостаточно места")
        old_slot = row["slot"]
        db.execute(
            "UPDATE order_flow SET slot=?, slot_closed_at=NULL, reminded_at=NULL, cancel_reason=NULL WHERE order_id=?",
            (body.slot, order),
        )
        orders.audit(db, at, f"guest:{user}", "order.reschedule", order, {"before": old_slot, "after": body.slot})
        return orders.order_view(orders.get_order(db, order))


@app.post("/me/orders/{order}/repeat")
def repeat_order(order: int, user: Guest):
    with guest_transaction(user, write=True) as db:
        row = orders.get_order(db, order)
        if not row or row["guest"] != user:
            raise HTTPException(404, "Заказ не найден")
        snapshot = json.loads(row["snapshot"])
        db.execute("DELETE FROM cart WHERE guest=?", (user,))
        for line in snapshot["lines"]:
            card = card_by_id(db, line["item_id"])
            if card["in_stop_list"]:
                raise HTTPException(409, f"Позиция «{card['name']}» в стоп-листе")
            opts = {
                "size": line["size"],
                "milk": line["milk"],
                "syrup": line["syrup"],
                "extra_shot": line["extra_shot"],
            }
            unit_price(card, opts)
            db.execute(
                "INSERT INTO cart(guest,item,options,qty) VALUES (?,?,?,?) "
                "ON CONFLICT(guest,item,options) DO UPDATE SET qty=qty+excluded.qty",
                (user, line["item_id"], json.dumps(opts), line["qty"]),
            )
        return basket(db, user)


@app.put("/me/profile")
def save_profile(body: GuestProfile, user: Guest):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Передайте имя из Telegram")
    with transaction(True) as db:
        row = db.execute(
            """INSERT INTO guests(id,name) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name
               RETURNING consent""",
            (user, name),
        ).fetchone()
        return {"guest_id": user, "name": name, "consent": bool(row["consent"])}


@app.get("/me/orders")
def order_history(user: Guest):
    at = orders.now()
    sweep_expired(at)
    with guest_transaction(user) as db:
        rows = db.execute(
            orders.ORDER_SELECT + """
            WHERE orders.guest=? AND (order_flow.service_date BETWEEN ? AND ?
                  OR order_flow.status IN (?,?,?) OR order_flow.order_id IS NULL)
            ORDER BY order_flow.service_date DESC, order_flow.accepted_at DESC, orders.id DESC
            """,
            (user, (at.date() - timedelta(days=29)).isoformat(), at.date().isoformat(), *orders.NEXT_STATUS),
        )
        return [orders.order_view(row) for row in rows]


@app.get("/me/orders/{order}")
def get_order(order: int, user: Guest):
    sweep_expired()
    with guest_transaction(user) as db:
        row = orders.get_order(db, order)
        if not row or row["guest"] != user:
            raise HTTPException(404, "Заказ не найден")
        return orders.order_view(row)


@app.get("/me/notifications")
def guest_notifications(user: Guest, after: Annotated[int, Query(ge=0)] = 0):
    sweep_expired()
    with guest_transaction(user) as db:
        return [dict(row) for row in db.execute(
            """SELECT id,order_id,at,kind,message FROM guest_events WHERE guest=? AND id>?
               ORDER BY id LIMIT 100""",
            (user, after),
        )]


@app.delete("/me/data", status_code=204)
def delete_guest_data(user: Guest):
    with guest_transaction(user, write=True) as db:
        db.execute(
            "INSERT OR IGNORE INTO guests(id,name) VALUES (?,?)", (orders.ANONYMOUS_GUEST, "Обезличено")
        )
        db.execute("DELETE FROM cart WHERE guest=?", (user,))
        db.execute("UPDATE order_flow SET cancel_reason=NULL WHERE order_id IN (SELECT id FROM orders WHERE guest=?)",
                   (user,))
        db.execute("UPDATE orders SET guest=? WHERE guest=?", (orders.ANONYMOUS_GUEST, user))
        db.execute("UPDATE audit_log SET actor='Обезличено' WHERE actor=?", (f"guest:{user}",))
        db.execute("DELETE FROM guests WHERE id=?", (user,))


# ---------------------------------------------------------------------------
# Barista endpoints
# ---------------------------------------------------------------------------

@app.get("/barista/orders", dependencies=[Depends(barista)])
def barista_orders(day: Annotated[date | None, Query(alias="date")] = None,
                   q: Annotated[str, Query(max_length=128)] = ""):
    at = orders.now()
    sweep_expired(at)
    day = day or at.date()
    query = q.strip().removeprefix("№").strip().casefold()
    number = int(query) if query.isdecimal() else None
    with transaction() as db:
        stopped = {row["id"] for row in db.execute(
            "SELECT id FROM menu WHERE json_extract(card,'$.in_stop_list')=1"
        )}
        rows = db.execute(
            orders.ORDER_SELECT + """
            WHERE order_flow.service_date=? ORDER BY order_flow.slot, order_flow.accepted_at, orders.id
            """,
            (day.isoformat(),),
        )
        queue = []
        for row in rows:
            if query and row["number"] != number and query not in row["guest_name"].casefold():
                continue
            order = orders.order_view(row)
            active = row["status"] in orders.NEXT_STATUS
            until_slot = orders.slot_start(day, row["slot"]) - at
            order.update(
                awaiting_move=bool(row["slot_closed_at"]),
                guest_name=row["guest_name"],
                stop_list_items=sorted({line["item_id"] for line in order["lines"] if active and line["item_id"] in stopped}),
                due_soon=active and timedelta(0) <= until_slot <= timedelta(minutes=5),
            )
            queue.append(order)
        return queue


@app.patch("/barista/orders/{order}/status")
def change_status(order: int, body: StatusChange, staff: Barista):
    at = orders.now()
    sweep_expired(at)
    with transaction(True) as db:
        row = orders.get_order(db, order)
        if not row or row["service_date"] is None:
            raise HTTPException(404, "Предзаказ не найден")
        reason = None
        if body.status == orders.CANCELLED_BY_BAR and row["status"] in orders.NEXT_STATUS:
            reason = (body.reason or "").strip()
            if not reason:
                raise HTTPException(422, "Укажите причину отмены")
        elif row["slot_closed_at"]:
            raise HTTPException(409, "Дождитесь переноса заказа гостем")
        elif orders.NEXT_STATUS.get(row["status"]) != body.status:
            raise HTTPException(409, "Недопустимый переход статуса")
        last_status_at = row["ready_at"] or row["accepted_at"]
        if orders.timestamp(at) < last_status_at:
            raise HTTPException(409, "Демо-время раньше последней отметки заказа")
        if body.status == orders.READY:
            earliest = orders.slot_start(row["service_date"], row["slot"]) - timedelta(minutes=3)
            if at < earliest:
                raise HTTPException(409, "Заказ можно отметить готовым за три минуты до слота")
        orders.set_status(db, row, body.status, staff["login"], at, reason=reason)
        return orders.order_view(orders.get_order(db, order))


@app.patch("/barista/stop-list/{item}")
def stop_list(item: int, body: StopList, staff: Barista):
    with transaction(True) as db:
        return update_card(db, item, body.model_dump(), staff["login"])


# ---------------------------------------------------------------------------
# Manager summary / audit
# ---------------------------------------------------------------------------

def report_for(day):
    at = orders.now()
    sweep_expired(at)
    with transaction() as db:
        return daily_summary(db, day or at.date())


@app.get("/manager/summary", dependencies=[Depends(manager)])
def summary(day: Annotated[date | None, Query(alias="date")] = None):
    return report_for(day)


@app.get("/manager/summary.csv", dependencies=[Depends(manager)])
def summary_csv(day: Annotated[date | None, Query(alias="date")] = None):
    summary = report_for(day)
    return Response(
        content=excel_csv(summary), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="orders-{summary["date"]}.csv"'},
    )


@app.get("/manager/audit", dependencies=[Depends(manager)])
def audit_log(after: Annotated[int | None, Query(ge=0)] = None,
              limit: Annotated[int, Query(ge=1, le=500)] = 100):
    with transaction() as db:
        if after is None:
            rows = db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = db.execute("SELECT * FROM audit_log WHERE id>? ORDER BY id LIMIT ?", (after, limit))
        return [dict(row) | {"changes": json.loads(row["changes"])} for row in rows]


# Staff interface. The demo bot preview is available only in scripts.preview.

app.mount("/ui", StaticFiles(directory=ROOT / "web/ui"), name="ui")


@app.get("/", include_in_schema=False)
def panel():
    return FileResponse(ROOT / "web/ui/index.html")


@app.post("/staff/logout", status_code=204)
@app.post("/manager/logout", status_code=204)
def logout(staff: Barista, auth: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]):
    with transaction(True) as db:
        db.execute("DELETE FROM sessions WHERE token=?", (token_hash(auth.credentials),))


class Clock(Body):
    value: str = Field(pattern=r"^(?:|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?)$")


@app.get("/staff/clock")
def clock(staff: Barista):
    return {"now": orders.timestamp(orders.now()), "demo": bool(os.getenv("DEMO_TIME"))}


@app.put("/manager/clock")
def set_clock(body: Clock, staff: Manager):
    from datetime import datetime
    if body.value:
        try:
            value = datetime.fromisoformat(body.value)
            if not 2000 <= value.year <= 2099:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Проверьте дату и время")
    # All requests, including the bot, use this single API process.
    os.environ["DEMO_TIME"] = body.value
    sweep_expired()
    return clock(staff)


@app.get("/me/orders/{order}/slots")
def alternatives(order: int, user: Guest):
    at = orders.now()
    sweep_expired(at)
    with guest_transaction(user) as db:
        row = orders.get_order(db, order)
        if not row or row["guest"] != user or row["status"] != orders.ACCEPTED:
            raise HTTPException(409, "Заказ уже нельзя перенести")
        slots = orders.available_slots(db, row["service_date"], row["load"], at)
        return {"slots": [s for s in slots if s != row["slot"]]}
