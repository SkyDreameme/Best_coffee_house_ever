import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from core.storage import demo, seed, transaction
from web.api import app


class Iteration(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.password = secrets.token_urlsafe()
        secret = secrets.token_urlsafe()
        self.enterContext(patch.dict(os.environ, DATABASE_PATH=str(Path(folder)/"test.db"),
                                     MANAGER_PASSWORD=self.password, SECRET_KEY=secret,
                                     BARISTA_PASSWORD="", BOT_TOKEN="", DEMO_TIME=""))
        seed()
        self.client = self.enterContext(TestClient(app))
        self.guest = {"X-Bot-Key": secret, "X-Guest-ID": "900000001"}
        self.other = self.guest | {"X-Guest-ID": "900000002"}

    def add(self, item, qty=1, headers=None, **options):
        if headers is None:
            headers = self.guest
        return self.client.post("/me/cart/lines", headers=headers,
                                json=dict(item_id=item, qty=qty, **options))

    def manager(self):
        response = self.client.post("/manager/login", json=dict(login="manager", password=self.password))
        self.assertEqual(response.status_code, 200)
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    def test_catalog_and_seed(self):
        seed()
        with transaction() as db:
            for table, expected in [("guests", 3), ("staff", 1), ("menu", 24)]:
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], expected)
        cats = self.client.get("/menu/categories").json()
        self.assertEqual(len(cats), 3)
        cards = [card for c in cats for card in self.client.get("/menu", params={"category": c}).json()]
        self.assertEqual(len(cards), 24)
        for card in cards:
            self.assertTrue(card["description"])
            self.assertEqual(self.client.get(f"/menu/{card['id']}").json(), card)
            original = demo("menu")[card["id"]-1]
            self.assertEqual({key: card[key] for key in original}, original)

    def test_manager_access(self):
        self.manager()
        self.assertEqual(self.client.post("/manager/login", json=dict(login="manager", password="")).status_code, 401)
        self.assertEqual(self.client.patch("/manager/menu/3", headers=self.guest, json={"price_m": 5}).status_code, 401)
        self.assertEqual(self.client.get("/me/cart", headers={"X-Guest-ID":"900000001","X-Bot-Key":"invalid"}).status_code, 403)

    def test_reference_carts(self):
        for label in ("T1", "T3"):
            case = demo("testcases")[label]
            for line in case["lines"]:
                response = self.add(line["item_id"], **{k:line[k] for k in ("qty","milk","size","syrup","extra_shot")})
                self.assertEqual(response.status_code, 200)
            cart = response.json()
            self.assertEqual(cart["total_rub"], case["expect_price"])
            for line in cart["lines"]:
                self.client.delete(f"/me/cart/lines/{line['line_id']}", headers=self.guest)

    def test_limit_and_changes(self):
        first = self.add(3, 3).json()["lines"][0]["line_id"]
        full = self.add(17, 2).json()
        self.assertEqual(full["quantity"], 5)
        self.assertEqual(self.add(3).status_code, 409)
        path = f"/me/cart/lines/{first}"
        self.assertEqual(self.client.patch(path, headers=self.guest, json={"qty":4}).status_code, 409)
        self.assertEqual(self.client.get("/me/cart", headers=self.guest).json(), full)
        self.assertEqual(self.client.patch(path, headers=self.guest, json={"qty":2}).json()["total_rub"], 920)
        self.assertEqual(self.add(3).json()["quantity"], 5)
        self.assertEqual(self.client.delete(path, headers=self.other).status_code, 404)
        self.assertEqual(self.client.delete(path, headers=self.guest).json()["total_rub"], 320)
        self.assertEqual(self.add(3, 3).json()["quantity"], 5)

    def test_parallel_add(self):
        self.add(3, 4)
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.add(3).status_code, range(2)))
        self.assertEqual(sorted(codes), [200, 409])

    def test_order_snapshot(self):
        self.add(3, milk="овсяное")
        self.assertEqual(self.client.post("/me/orders", headers=self.guest).status_code, 403)
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        response = self.client.post("/me/orders", headers=self.guest)
        self.assertEqual(response.status_code, 201)
        order = response.json()
        self.assertEqual((order["total_rub"], order["status"]), (360, "Демо"))
        self.assertEqual(self.client.post("/me/orders", headers=self.guest).status_code, 409)
        changes = dict(price_m=400, name="Новое название", description="Описание", allergens=[], load=2.5, in_stop_list=True)
        self.assertEqual(self.client.patch("/manager/menu/3", json=changes, headers=self.manager()).status_code, 200)
        seed()
        card = self.client.get("/menu/3").json()
        self.assertEqual({k:card[k] for k in changes}, changes)
        path = f"/me/orders/{order['id']}"
        self.assertEqual(self.client.get(path, headers=self.guest).json(), order)
        self.assertEqual(self.client.get(path, headers=self.other).status_code, 404)
        self.assertEqual(self.add(3).status_code, 409)

    def test_start_endpoint(self):
        """GET /me/start возвращает имя гостя и статус согласия"""
        response = self.client.get("/me/start", headers=self.guest)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["guest_id"], 900000001)
        self.assertEqual(data["name"], "Павел")
        self.assertEqual(data["consent"], False)
        # После согласия статус обновляется
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        response = self.client.get("/me/start", headers=self.guest)
        self.assertEqual(response.json()["consent"], True)
        # Отзыв согласия
        self.client.put("/me/consent", json={"accepted": False}, headers=self.guest)
        response = self.client.get("/me/start", headers=self.guest)
        self.assertEqual(response.json()["consent"], False)

    def test_milk_and_sizes(self):
        """Проверка расчёта цен для разных молок и размеров"""
        # Позиция 3 (Капучино): M=300, milk=true, sizes=[S,M,L]
        # S: 300-40+60=320, M: 300+60=360, L: 300+50+60=410
        sizes_milk = [("S", "овсяное", 320), ("M", "овсяное", 360), ("L", "овсяное", 410),
                      ("M", "коровье", 300), ("M", "безлактозное", 300), ("M", "миндальное", 360)]
        for size, milk, expected_price in sizes_milk:
            cart = self.add(3, size=size, milk=milk).json()
            self.assertEqual(cart["lines"][0]["unit_price"], expected_price,
                           f"Капучино {size} с {milk} должна стоить {expected_price}")
            self.client.delete(f"/me/cart/lines/{cart['lines'][0]['line_id']}", headers=self.guest)

    def test_modifiers_syrup_and_shot(self):
        """Проверка добавок: сироп (+40) и доп. эспрессо (+70)"""
        # Позиция 1 (Эспрессо): price_m=150, M, syrup=true, extra_shot=true
        base = self.add(1, qty=1).json()["lines"][0]["unit_price"]
        self.assertEqual(base, 150)  # M: 150+0=150
        # С сиропом
        cart = self.add(1, syrup=True).json()
        line = next(l for l in cart["lines"] if l["syrup"])
        self.assertEqual(line["unit_price"], 190)  # 150+40
        self.client.delete(f"/me/cart/lines/{line['line_id']}", headers=self.guest)
        # С доп. шотом
        cart = self.add(1, extra_shot=1).json()
        line = next(l for l in cart["lines"] if l["extra_shot"])
        self.assertEqual(line["unit_price"], 220)  # 150+70
        self.client.delete(f"/me/cart/lines/{line['line_id']}", headers=self.guest)
        # С обоими
        cart = self.add(1, syrup=True, extra_shot=1).json()
        line = next(l for l in cart["lines"] if l["syrup"] and l["extra_shot"])
        self.assertEqual(line["unit_price"], 260)  # 150+40+70

    def test_separate_carts(self):
        """Корзины разных гостей независимы"""
        self.add(3, qty=2)
        self.add(4, qty=1, headers=self.other)
        guest_cart = self.client.get("/me/cart", headers=self.guest).json()
        other_cart = self.client.get("/me/cart", headers=self.other).json()
        self.assertEqual(len(guest_cart["lines"]), 1)
        self.assertEqual(len(other_cart["lines"]), 1)
        self.assertEqual(guest_cart["lines"][0]["item_id"], 3)
        self.assertEqual(other_cart["lines"][0]["item_id"], 4)
        self.assertEqual(guest_cart["quantity"], 2)
        self.assertEqual(other_cart["quantity"], 1)

    def test_empty_cart_operations(self):
        """Операции с пустой корзиной"""
        cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(cart["lines"], [])
        self.assertEqual(cart["quantity"], 0)
        self.assertEqual(cart["total_rub"], 0)
        # Попытка заказать из пустой корзины
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        self.assertEqual(self.client.post("/me/orders", headers=self.guest).status_code, 409)

    def test_consent_requirement(self):
        """Заказ без согласия запрещён"""
        self.add(3)
        # Без согласия
        self.assertEqual(self.client.post("/me/orders", headers=self.guest).status_code, 403)
        # С согласием — успех
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        response = self.client.post("/me/orders", headers=self.guest)
        self.assertEqual(response.status_code, 201)
        # Вторая попытка без товаров в корзине
        self.assertEqual(self.client.post("/me/orders", headers=self.guest).status_code, 409)

    def test_stop_list_items(self):
        """Позиции в стоп-листе нельзя добавить или увеличить"""
        # Добавим в стоп-лист позицию 5
        self.client.patch("/manager/menu/5", json={"in_stop_list": True}, headers=self.manager())
        self.assertEqual(self.add(5).status_code, 409)
        # Если уже в корзине, её нельзя увеличить
        self.add(3)
        self.assertEqual(self.add(5).status_code, 409)
        # После удаления из стоп-листа можно добавить
        self.client.patch("/manager/menu/5", json={"in_stop_list": False}, headers=self.manager())
        self.assertEqual(self.add(5).status_code, 200)

    def test_items_without_milk(self):
        """Позиции без молока не должны позволять выбор молока"""
        # Позиция 1 (Эспрессо): milk=false
        self.assertEqual(self.add(1, milk="коровье").status_code, 422)
        # Позиция 17 (Еда): milk=false
        self.assertEqual(self.add(17, milk="овсяное").status_code, 422)

    def test_items_without_modifiers(self):
        """Позиции без добавок не должны их позволять"""
        # Позиция 17 (Еда): syrup=false, extra_shot=false
        self.assertEqual(self.add(17, syrup=True).status_code, 422)
        self.assertEqual(self.add(17, extra_shot=1).status_code, 422)
        # Успешно без модификаторов
        self.assertEqual(self.add(17).status_code, 200)

    def test_invalid_sizes(self):
        """Запрос размера, недоступного для позиции, должен быть отклонён"""
        # Позиция 1 (Эспрессо): sizes=["M"] (только M)
        self.assertEqual(self.add(1, size="S").status_code, 422)
        self.assertEqual(self.add(1, size="L").status_code, 422)
        # Позиция 2 (Американо): sizes=["S","M","L"]
        self.assertEqual(self.add(2, size="S").status_code, 200)
        self.client.delete(f"/me/cart/lines/{self.client.get('/me/cart', headers=self.guest).json()['lines'][0]['line_id']}", headers=self.guest)
        self.assertEqual(self.add(2, size="M").status_code, 200)
        self.client.delete(f"/me/cart/lines/{self.client.get('/me/cart', headers=self.guest).json()['lines'][0]['line_id']}", headers=self.guest)
        self.assertEqual(self.add(2, size="L").status_code, 200)

    def test_invalid_milk(self):
        """Несуществующий вид молока должен быть отклонён"""
        response = self.add(3, milk="коровье", size="M")  # существует
        self.assertEqual(response.status_code, 200)
        self.client.delete(f"/me/cart/lines/{response.json()['lines'][0]['line_id']}", headers=self.guest)
        response = self.add(3, milk="верблюжье", size="M")  # не существует
        self.assertEqual(response.status_code, 422)

    def test_multiple_orders_from_guest(self):
        """Гость может сделать несколько заказов"""
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        # Первый заказ
        self.add(3, qty=1)
        order1 = self.client.post("/me/orders", headers=self.guest).json()
        self.assertEqual(order1["status"], "Демо")
        # Второй заказ
        self.add(4, qty=2)
        order2 = self.client.post("/me/orders", headers=self.guest).json()
        self.assertEqual(order2["status"], "Демо")
        self.assertNotEqual(order1["id"], order2["id"])
        # Оба заказа доступны
        path1 = f"/me/orders/{order1['id']}"
        path2 = f"/me/orders/{order2['id']}"
        self.assertEqual(self.client.get(path1, headers=self.guest).json()["id"], order1["id"])
        self.assertEqual(self.client.get(path2, headers=self.guest).json()["id"], order2["id"])

    def test_order_isolation_between_guests(self):
        """Гость не может видеть чужие заказы"""
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        self.add(3)
        order = self.client.post("/me/orders", headers=self.guest).json()
        order_id = order["id"]
        # Владелец видит
        self.assertEqual(self.client.get(f"/me/orders/{order_id}", headers=self.guest).status_code, 200)
        # Другой гость не видит
        self.assertEqual(self.client.get(f"/me/orders/{order_id}", headers=self.other).status_code, 404)

    def test_menu_edit_does_not_affect_snapshots(self):
        """Изменение меню не влияет на уже оформленные заказы"""
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        self.add(3, milk="овсяное")  # price_m=300, final=360
        order = self.client.post("/me/orders", headers=self.guest).json()
        original_price = order["total_rub"]
        self.assertEqual(original_price, 360)
        # Меняем цену
        self.client.patch("/manager/menu/3", json={"price_m": 500}, headers=self.manager())
        # Снимок остался прежним
        retrieved_order = self.client.get(f"/me/orders/{order['id']}", headers=self.guest).json()
        self.assertEqual(retrieved_order["total_rub"], original_price)
        # Но новая корзина использует новую цену
        self.add(3, milk="овсяное")
        new_cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(new_cart["lines"][0]["unit_price"], 560)  # 500+60

    def test_negative_prices_prevented(self):
        """Менеджер не может установить цену, при которой хотя бы один размер будет неположительным"""
        # Позиция 2 (Американо): sizes=["S","M","L"], price_m=200
        # Если установить price_m=30, то S будет 30-40=-10
        response = self.client.patch("/manager/menu/2", json={"price_m": 30}, headers=self.manager())
        self.assertEqual(response.status_code, 422)
        # Если установить price_m=40, то S будет ровно 0, тоже плохо (не положительная)
        response = self.client.patch("/manager/menu/2", json={"price_m": 40}, headers=self.manager())
        self.assertEqual(response.status_code, 422)
        # 41 и выше — OK для S (S: 41-40=1 > 0)
        response = self.client.patch("/manager/menu/2", json={"price_m": 41}, headers=self.manager())
        self.assertEqual(response.status_code, 200)

    def test_cart_accumulation_and_uniqueness(self):
        """При добавлении одинаковых позиций они объединяются в одну строку"""
        self.add(3, qty=1, milk="овсяное", size="M")
        cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(len(cart["lines"]), 1)
        self.assertEqual(cart["lines"][0]["qty"], 1)
        # Добавляем ещё то же самое
        self.add(3, qty=2, milk="овсяное", size="M")
        cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(len(cart["lines"]), 1)
        self.assertEqual(cart["lines"][0]["qty"], 3)
        # Добавляем то же самое, но с другим молоком — новая строка
        self.add(3, qty=1, milk="коровье", size="M")
        cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(len(cart["lines"]), 2)
        self.assertEqual(cart["quantity"], 4)

    def test_manager_auth_errors(self):
        """Проверка ошибок при работе с менеджер-панелью"""
        # Неверный пароль
        response = self.client.post("/manager/login", json={"login": "manager", "password": "wrong"})
        self.assertEqual(response.status_code, 401)
        # Гость не может редактировать меню (нет Authorization)
        response = self.client.patch("/manager/menu/3", headers=self.guest, json={"price_m": 500})
        self.assertEqual(response.status_code, 401)
        # Гость с неверным ключом бота (ошибка аутентификации бота)
        response = self.client.get("/me/cart", headers={"X-Bot-Key": "invalid", "X-Guest-ID": "900000001"})
        self.assertEqual(response.status_code, 403)

    def test_guest_not_found(self):
        """Попытка операции для несуществующего гостя должна быть отклонена"""
        fake_headers = {"X-Bot-Key": self.guest["X-Bot-Key"], "X-Guest-ID": "999999999"}
        self.assertEqual(self.client.get("/me/start", headers=fake_headers).status_code, 404)
        self.assertEqual(self.client.get("/me/cart", headers=fake_headers).status_code, 404)

    def test_invalid_bot_key(self):
        """Попытка операции с неверным X-Bot-Key должна быть отклонена"""
        fake_headers = {"X-Bot-Key": "invalid_key", "X-Guest-ID": "900000001"}
        self.assertEqual(self.client.get("/me/start", headers=fake_headers).status_code, 403)

    def test_menu_item_not_found(self):
        """Попытка добавить несуществующую позицию должна быть отклонена"""
        response = self.add(999)
        self.assertEqual(response.status_code, 404)
        # То же для чтения
        response = self.client.get("/menu/999")
        self.assertEqual(response.status_code, 404)

    def test_nonexistent_cart_line(self):
        """Попытка изменить/удалить несуществующую строку корзины должна быть отклонена"""
        response = self.client.patch("/me/cart/lines/999", headers=self.guest, json={"qty": 2})
        self.assertEqual(response.status_code, 404)
        response = self.client.delete("/me/cart/lines/999", headers=self.guest)
        self.assertEqual(response.status_code, 404)

    def test_cart_total_calculation(self):
        """Проверка корректного расчёта итога корзины"""
        self.add(3, qty=1, milk="овсяное", size="M")  # 360
        self.add(17, qty=2)  # 2*160=320
        cart = self.client.get("/me/cart", headers=self.guest).json()
        self.assertEqual(len(cart["lines"]), 2)
        self.assertEqual(cart["quantity"], 3)
        self.assertEqual(cart["total_rub"], 360 + 320)
        self.assertEqual(sum(line["subtotal"] for line in cart["lines"]), cart["total_rub"])

    def test_default_milk_selection(self):
        """При добавлении позиции с молоком без указания вида используется коровье по умолчанию"""
        # Позиция 3 (Капучино): milk=true
        cart = self.add(3, size="M").json()
        line = cart["lines"][0]
        self.assertEqual(line["milk"], "коровье")
        self.assertEqual(line["unit_price"], 300)  # 300 + 0 для коровьего

    def test_order_contains_all_fields(self):
        """Заказ содержит все необходимые поля"""
        self.add(1, qty=1, syrup=True)
        self.client.put("/me/consent", json={"accepted": True}, headers=self.guest)
        order = self.client.post("/me/orders", headers=self.guest).json()
        # Проверяем структуру заказа
        self.assertIn("id", order)
        self.assertIn("lines", order)
        self.assertIn("quantity", order)
        self.assertIn("total_rub", order)
        self.assertIn("status", order)
        # Проверяем структуру строк
        line = order["lines"][0]
        self.assertIn("line_id", line)
        self.assertIn("item_id", line)
        self.assertIn("name", line)
        self.assertIn("qty", line)
        self.assertIn("unit_price", line)
        self.assertIn("subtotal", line)
        self.assertIn("in_stop_list", line)
        self.assertIn("size", line)
        self.assertIn("milk", line)
        self.assertIn("syrup", line)
        self.assertIn("extra_shot", line)
