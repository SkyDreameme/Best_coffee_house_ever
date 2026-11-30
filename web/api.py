import hashlib
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from core.storage import demo, initialize, password_hash, transaction


@asynccontextmanager
async def lifespan(app):
    initialize()
    yield


app = FastAPI(title="Первый глоток · И1", lifespan=lifespan)
mods = demo("modifiers")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Login(Body):
    login: str
    password: str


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


def guest(x_bot_key: Annotated[str, Header()], x_guest_id: Annotated[int, Header()]):
    secret = os.environ.get("SECRET_KEY")
    if not secret or not secrets.compare_digest(x_bot_key.encode(), secret.encode()):
        raise HTTPException(403, "Требуется доверенный клиент бота")
    with transaction() as db:
        if not db.execute("SELECT 1 FROM guests WHERE id=?", (x_guest_id,)).fetchone():
            raise HTTPException(404, "Гость не найден")
    return x_guest_id


Guest = Annotated[int, Depends(guest)]
bearer = HTTPBearer(auto_error=False)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def manager(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if not auth:
        raise HTTPException(401, "Требуется вход")
    with transaction() as db:
        row = db.execute("SELECT role FROM sessions JOIN staff USING(login) WHERE token=? AND expires>?",
                         (token_hash(auth.credentials), int(time.time()))).fetchone()
    if not row or row["role"] != "manager":
        raise HTTPException(403, "Нет доступа")


@app.post("/manager/login")
def login(body: Login):
    with transaction(True) as db:
        row = db.execute("SELECT * FROM staff WHERE login=?", (body.login,)).fetchone()
        if not row or row["role"] != "manager" or not secrets.compare_digest(
            password_hash(body.password, row["salt"]), row["digest"]
        ):
            raise HTTPException(401, "Неверные учётные данные")
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (token_hash(token), body.login, now + 3600))
        return {"access_token": token, "token_type": "bearer"}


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
def menu(category: str | None = None):
    with transaction() as db:
        cards = [json.loads(r[0]) for r in db.execute("SELECT card FROM menu ORDER BY id")]
        return [c for c in cards if category is None or c["category"] == category]


@app.get("/menu/{item}")
def get_card(item: int):
    with transaction() as db:
        return card_by_id(db, item)


@app.patch("/manager/menu/{item}", dependencies=[Depends(manager)])
def edit(item: int, body: Edit):
    changes = body.model_dump(exclude_unset=True)
    if not changes or None in changes.values():
        raise HTTPException(422, "Передайте непустые поля")
    with transaction(True) as db:
        card = card_by_id(db, item) | changes
        if any(card["price_m"] + mods["size"][size] <= 0 for size in card["sizes"]):
            raise HTTPException(422, "Цена каждого доступного размера должна быть положительной")
        db.execute("UPDATE menu SET card=? WHERE id=?", (json.dumps(card), item))
        return card


@app.get("/me/start")
def start(user: Guest):
    with transaction() as db:
        row = db.execute("SELECT name, consent FROM guests WHERE id=?", (user,)).fetchone()
        return {"guest_id": user, "name": row["name"], "consent": bool(row["consent"])}


@app.put("/me/consent")
def consent(body: Consent, user: Guest):
    with transaction(True) as db:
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


@app.get("/me/cart")
def get_cart(user: Guest):
    with transaction() as db:
        return basket(db, user)


@app.post("/me/cart/lines")
def add(body: Line, user: Guest):
    with transaction(True) as db:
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
    with transaction(True) as db:
        current = db.execute("SELECT qty,item FROM cart WHERE id=? AND guest=?", (line, user)).fetchone()
        if not current:
            raise HTTPException(404, "Строка не найдена")
        if body.qty > current["qty"] and card_by_id(db, current["item"])["in_stop_list"]:
            raise HTTPException(409, "Позиция в стоп-листе")
        db.execute("UPDATE cart SET qty=? WHERE id=? AND guest=?", (body.qty, line, user))
        return basket(db, user)


@app.delete("/me/cart/lines/{line}")
def remove(line: int, user: Guest):
    with transaction(True) as db:
        if not db.execute("DELETE FROM cart WHERE id=? AND guest=?", (line, user)).rowcount:
            raise HTTPException(404, "Строка не найдена")
        return basket(db, user)


@app.post("/me/orders", status_code=201)
def checkout(user: Guest):
    with transaction(True) as db:
        if not db.execute("SELECT consent FROM guests WHERE id=?", (user,)).fetchone()[0]:
            raise HTTPException(403, "Требуется согласие")
        snapshot = basket(db, user)
        if not snapshot["lines"] or any(line["in_stop_list"] for line in snapshot["lines"]):
            raise HTTPException(409, "Корзина пуста или содержит недоступную позицию")
        snapshot["status"] = "Демо"
        order = db.execute("INSERT INTO orders(guest,snapshot) VALUES (?,?)", (user, json.dumps(snapshot))).lastrowid
        db.execute("DELETE FROM cart WHERE guest=?", (user,))
        return {"id": order, **snapshot}


@app.get("/me/orders/{order}")
def get_order(order: int, user: Guest):
    with transaction() as db:
        row = db.execute("SELECT snapshot FROM orders WHERE id=? AND guest=?", (order, user)).fetchone()
        if not row:
            raise HTTPException(404, "Заказ не найден")
        return {"id": order, **json.loads(row["snapshot"])}
