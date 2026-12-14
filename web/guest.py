"""One Telegram screen per interaction. Callback data carries the drink options."""
import os
from core.cart import cart_version

from core.storage import demo

MOD = demo("modifiers")
HOME = ("Меню", "menu")
CART = ("Корзина", "cart")
BACK = [[HOME, CART]]


def screen(text, rows):
    return {"text": text, "reply_markup": {"inline_keyboard": [
        [{"text": title, "callback_data": data} for title, data in row] for row in rows
    ]}}


def receipt(cart):
    lines = []
    for line in cart["lines"]:
        options = [line["size"], line["milk"], "сироп" if line["syrup"] else "",
                   "доп. шот" if line["extra_shot"] else ""]
        details = ", ".join(filter(None, options))
        stop = " · недоступно" if line["in_stop_list"] else ""
        lines.append(f'{line["qty"]} × {line["name"]} · {line["subtotal"]} ₽{stop}\n{details}')
    return "\n\n".join(lines) + f'\n\nИтого   {cart["total_rub"]} ₽'


def basket(cart):
    if not cart["quantity"]:
        return screen("Корзина пока пуста. Что вам приготовить?", [[HOME]])
    rows = []
    for i, line in enumerate(cart["lines"], 1):
        key = line["line_id"]
        rows.append([("−", f"minus:{key}"), (f'{i}. {line["name"][:15]} × {line["qty"]}', "cart"),
                     ("+", f"plus:{key}"), ("Удалить", f"del:{key}")])
    if not any(x["in_stop_list"] for x in cart["lines"]):
        rows.append([("Выбрать время выдачи", "slots")])
    rows.append([("Добавить ещё", "menu"), ("Согласие", "privacy")])
    return screen(f'Корзина · {cart["quantity"]} из 5\n\n' + receipt(cart), rows)


def options(card, state):
    size, milk, syrup, shot = state
    return dict(item_id=card["id"], qty=1, size=size,
                milk=list(MOD["milk"])[int(milk)] if card["milk"] else None,
                syrup=bool(int(syrup)), extra_shot=int(shot))


def product(card, state):
    opt = options(card, state)
    price = (card["price_m"] + MOD["size"][opt["size"]] + MOD["milk"].get(opt["milk"], 0)
             + opt["syrup"] * MOD["syrup"] + opt["extra_shot"] * MOD["extra_shot"]["price"])
    text = (f'{card["name"]}  ·  {price} ₽\n\n{card["description"]}\n'
            f'Аллергены — {", ".join(card["allergens"]) or "не указаны"}')
    if card["in_stop_list"]:
        return screen(text + "\nСейчас недоступно", BACK)

    key = card["id"]

    def choice(label, index, value):
        new = state[:index] + value + state[index + 1:]
        checked = state[index] == "1" if index >= 2 else new == state
        return (("✓ " if checked else "") + label,
                f"item:{key}:{new}")

    rows = []
    if len(card["sizes"]) > 1:
        rows.append([choice(s, 0, s) for s in card["sizes"]])
    if card["milk"]:
        milks = [choice(m.capitalize() + (f" +{p} ₽" if p else ""), 1, str(i))
                 for i, (m, p) in enumerate(MOD["milk"].items())]
        rows.extend([milks[:2], milks[2:]])
    extras = []
    if card["syrup"]:
        extras.append(choice(f'Сироп +{MOD["syrup"]} ₽', 2, str(1 - int(state[2]))))
    if card["extra_shot"]:
        extras.append(choice(f'Шот +{MOD["extra_shot"]["price"]} ₽', 3, str(1 - int(state[3]))))
    if extras:
        rows.append(extras)
    rows.append([(f"В корзину · {price} ₽", f"add:{key}:{state}")])
    return screen(text, rows + BACK)


def times(info, prefix, title, offset=0):
    buttons = [(s, f"{prefix}:{s}") for s in info["slots"]]
    if not buttons:
        return screen("Других свободных слотов нет.", BACK)
    shown = buttons[offset:offset+40]
    rows = [shown[i:i+4] for i in range(0, len(shown), 4)]
    route = prefix.replace("newtime:", "move:") if prefix.startswith("newtime:") else "slots"
    pages = []
    if offset:
        pages.append(("Раньше", f"{route}:{max(0, offset-40)}"))
    if offset + 40 < len(buttons):
        pages.append(("Позже", f"{route}:{offset+40}"))
    return screen(title, rows + ([pages] if pages else []) + BACK)


def ticket(order):
    key = order["id"]
    number = order.get("number", key)
    title = f'Заказ №{number} · {order["status"]}'
    if "slot" in order:
        title += f'\n{order["date"]} · {order["slot"]} МСК'
    text = title + "\n\n" + receipt(order)
    if order.get("cancel_reason"):
        text += "\n" + order["cancel_reason"]
    if order["status"].startswith("Отменён"):
        text += "\nВозврат выполнен (тестовый режим)."
    rows = []
    if order["status"] == "Принят":
        rows.append([("Перенести", f"move:{key}"), ("Отменить заказ", f"cancel:{key}")])
    rows.extend([[("Обновить статус", f"view:{key}"), ("Повторить", f"repeat:{key}")],
                 [HOME, ("Мои заказы", "history")]])
    return screen(text, rows)


class Rejected(Exception):
    pass


def respond(client, uid, name, action):
    headers = {"X-Bot-Key": os.environ["SECRET_KEY"], "X-Guest-ID": str(uid)}

    def api(path, method="GET", **body):
        response = client.request(method, path, headers=headers, json=body or None)
        if response.is_error:
            detail = response.json().get("detail")
            raise Rejected(detail if isinstance(detail, str) else "Проверьте выбранные параметры")
        return None if response.status_code == 204 else response.json()

    try:
        if action == "/start":
            profile = api("/me/profile", "PUT", name=name[:128])
        else:
            profile = api("/me/start")
        if action in ("yes", "no"):
            profile.update(consent=api("/me/consent", "PUT", accepted=action == "yes")["accepted"])
        if action == "no":
            return screen("Согласие не предоставлено. Оформление заказа недоступно.", [[("К согласию", "privacy")]])
        if action == "privacy" or (not profile["consent"] and action not in ("erase", "confirm_erase")):
            return screen(f'Здравствуйте, {profile["name"]}! Это «Первый глоток».\n\n'
                          "Для демо-заказа мы сохраняем ваше имя, Telegram ID и данные заказа. "
                          "Отозвать согласие можно в меню. Согласны на обработку данных?",
                          [[("Согласен", "yes"), ("Отказаться", "no")], [("Удаление данных", "erase")]])
        command, *args = action.split(":")
        if command in ("/start", "yes", "menu", "cat"):
            cards = api("/menu")
            categories = list(dict.fromkeys(c["category"] for c in cards))
            if command == "cat":
                category = categories[int(args[0])]
                rows = [[(f'{c["name"]} · ' + ("нет в наличии" if c["in_stop_list"] else f'{c["price_m"]} ₽'),
                          f'item:{c["id"]}:M000')] for c in cards if c["category"] == category]
                return screen(category + " · цены за стандартный размер", rows + BACK)
            rows = [[(category, f"cat:{i}")] for i, category in enumerate(categories)]
            info = api("/me/slots")
            title = f'Первый глоток\n\nЧто вам приготовить?\nВыдача по будням {info["window"]} МСК.'
            rows += [[CART, ("Мои заказы", "history")], [("Исключить аллерген", "filter")],
                     [("Согласие и данные", "privacy")]]
            return screen(title, rows)
        if command in ("filter", "exclude"):
            allergens = sorted({a for c in api("/menu") for a in c["allergens"]})
            if command == "filter":
                return screen("Какой аллерген исключить?", [[(a, f"exclude:{i}")] for i,a in enumerate(allergens)] + BACK)
            value = allergens[int(args[0])]
            from urllib.parse import quote
            cards = api("/menu?exclude_allergen=" + quote(value))
            rows = [[(f'{c["name"]} · {c["price_m"]} ₽', f'item:{c["id"]}:M000')]
                    for c in cards if not c["in_stop_list"]]
            return screen("В составе не указан аллерген «" + value + "». Уточните состав у бариста.", rows + BACK)
        if command in ("item", "add"):
            key, state = args
            card = api(f"/menu/{int(key)}")
            if command == "item":
                return product(card, state)
            return basket(api("/me/cart/lines", "POST", **options(card, state)))
        if command == "slots":
            cart = api("/me/cart")
            if not cart["quantity"] or any(line["in_stop_list"] for line in cart["lines"]):
                return basket(cart)
            info = api("/me/slots")
            if info["load"] > info["limit"]:
                return screen(f'Уменьшите корзину. Нагрузка {info["load"]:g} при лимите {info["limit"]:g}.', BACK)
            if not info["slots"]:
                return screen(f'На сегодня свободного времени нет. Выдача по будням {info["window"]} МСК. '
                              'Приём с 06:30, минимум за 10 минут.', BACK)
            return times(info, "slot", "Когда заберёте заказ? Сегодня, МСК", int(args[0]) if args else 0)
        if command == "slot":
            slot = ":".join(args)
            cart = api("/me/cart")
            if slot not in api("/me/slots")["slots"]:
                return screen("Время уже занято.", [[("Другие слоты", "slots")]] + BACK)
            return screen(f"Выдача в {slot} МСК\n\n" + receipt(cart) +
                          "\n\nТестовая оплата. Деньги не списываются.",
                          [[("Оплатить", f"pay:1:{slot}:{cart_version(cart)}")],
                           [("Проверить отказ", f"pay:0:{slot}:{cart_version(cart)}")],
                           [("Выбрать другое время", "slots"), CART]])
        if command == "pay":
            success, hour, minute, version = args
            try:
                order = api("/me/orders", "POST", slot=f"{hour}:{minute}",
                            payment_success=success == "1", cart_version=version)
            except Rejected as exc:
                return screen(str(exc), [[("Выбрать время", "slots"), CART]])
            result = ticket(order)
            result["text"] = "Тестовая оплата прошла.\n" + result["text"]
            return result
        if command == "history":
            orders = api("/me/orders")
            page = int(args[0]) if args else 0
            rows = []
            for order in orders[page:page+7]:
                title = f'{order.get("date", "")} · №{order.get("number", order["id"])} · {order["status"]}'
                rows.append([(title, f'view:{order["id"]}')])
            pages = []
            if page:
                pages.append(("← Назад", f"history:{max(0,page-7)}"))
            if len(orders) > page+7:
                pages.append(("Далее →", f"history:{page+7}"))
            if pages:
                rows.append(pages)
            return screen("Мои заказы · 30 дней" if orders else "Заказов пока нет", rows + BACK)
        if command in ("view", "cancel", "move", "newtime", "repeat", "replace"):
            key = int(args[0])
            route = f"/me/orders/{key}"
            if command == "view":
                return ticket(api(route))
            if command == "cancel":
                return ticket(api(route + "/cancel", "POST"))
            if command == "move":
                return times(api(route + "/slots"), f"newtime:{key}", "Новое время выдачи · МСК", int(args[1]) if len(args) > 1 else 0)
            if command == "newtime":
                return ticket(api(route + "/reschedule", "POST", slot=":".join(args[1:])))
            if command == "repeat" and api("/me/cart")["quantity"]:
                return screen("Заменить содержимое корзины?", [[("Заменить", f"replace:{key}"), CART]])
            return basket(api(route + "/repeat", "POST"))
        if command == "erase":
            return screen("Удалить профиль и корзину? Заказы будут обезличены. Это необратимо.",
                          [[("Удалить мои данные", "confirm_erase")], [HOME]])
        if command == "confirm_erase":
            api("/me/data", "DELETE")
            return screen("Данные удалены. Для нового профиля отправьте /start.", [])
        if command in ("cart", "minus", "plus", "del"):
            cart = api("/me/cart")
            if command != "cart":
                key = int(args[0])
                line = next((x for x in cart["lines"] if x["line_id"] == key), None)
                if line:
                    qty = line["qty"] + (1 if command == "plus" else -1)
                    if qty > 5:
                        raise Rejected("В корзине допускается до пяти единиц")
                    path = f"/me/cart/lines/{key}"
                    cart = api(path, "DELETE") if command == "del" or not qty else api(path, "PATCH", qty=qty)
            return basket(cart)
        return screen("Не понял сообщение. Выберите раздел кнопкой ниже.", BACK)
    except Rejected as exc:
        return screen(str(exc) + ". Попробуйте снова или отправьте /start.", BACK)
    except (ValueError, IndexError, KeyError):
        return screen("Кнопка устарела. Откройте меню заново.", BACK)
