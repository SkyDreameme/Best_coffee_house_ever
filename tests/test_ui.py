import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient

from core.storage import seed
from web.api import app
from web.guest import respond


class Screens(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, DATABASE_PATH=str(Path(folder)/"test.db"),
                                     SECRET_KEY="local", MANAGER_PASSWORD="test", BOT_TOKEN="", DEMO_TIME="2026-11-03T08:20:00"))
        seed()
        self.api = self.enterContext(TestClient(app))
        self.send("/start")

    def send(self, action):
        self.page = respond(self.api, 900000001, "Павел", action)
        self.buttons = {b["text"]: b["callback_data"]
                        for row in self.page["reply_markup"]["inline_keyboard"] for b in row}
        return self.page["text"]

    def click(self, *steps):
        for label in steps:
            button = next((b for b in self.buttons if b.startswith(label)), None)
            self.assertIsNotNone(button, (label, self.page))
            self.send(self.buttons[button])
        return self.page["text"]

    def test_t1(self):
        result = self.click("Согласен", "Кофе", "Капучино", "Овсяное", "В корзину · 360",
                            "Добавить ещё", "Выпечка", "Круассан классический", "В корзину", "Выбрать время", "08:35", "Оплатить")
        self.assertIn("520 ₽", result)
        self.assertIn("Принят", result)
        self.assertIn("пуста", self.click("Меню", "Корзина"))

    def test_t3(self):
        self.assertIn("980 ₽", self.click("Согласен", "Кофе", "Раф", "L", "Овсяное", "В корзину", "+"))
        self.assertIn("490 ₽", self.click("−"))
        self.assertIn("пуста", self.click("Удалить"))

    def test_consent(self):
        self.click("Отказаться")
        self.assertIn("Согласны", self.send("order"))
        self.click("Согласен")
        self.assertIn("Не понял", self.send("help"))
        self.click("Меню", "Согласие", "Отказаться")
        self.assertIn("Согласны", self.send("/start"))

    def test_manager(self):
        self.assertEqual(self.api.get("/").status_code, 200)
        self.assertEqual(self.api.get("/preview").status_code, 404)
        token = self.api.post("/manager/login", json=dict(login="manager", password="test")).json()["access_token"]
        auth = {"Authorization": "Bearer " + token}
        url = "/manager/menu/3"
        self.api.patch(url, headers=auth, json={"price_m": 500}).raise_for_status()
        self.assertIn("560 ₽", self.click("Согласен", "Кофе", "Капучино", "Овсяное"))
        self.api.patch(url, headers=auth, json={"in_stop_list": True}).raise_for_status()
        self.assertIn("стоп-листе", self.click("В корзину"))
        self.api.post("/manager/logout", headers=auth).raise_for_status()
        self.assertEqual(self.api.get("/manager/menu", headers=auth).status_code, 403)

    def staff(self):
        token = self.api.post("/staff/login", json=dict(login="manager", password="test")).json()["access_token"]
        return {"Authorization": "Bearer " + token}

    def test_shift(self):
        h = self.staff()
        self.click("Согласен", "Кофе", "Капучино", "В корзину", "Выбрать время")
        self.assertIn("08:30", self.buttons)
        self.assertNotIn("08:25", self.buttons)
        self.assertIn("сохранена", self.click("08:35", "Проверить отказ"))
        self.assertEqual(self.api.get("/barista/orders", headers=h).json(), [])
        self.click("Выбрать время", "08:35", "Оплатить")
        row, = self.api.get("/barista/orders?q=Пав", headers=h).json()
        url = f'/barista/orders/{row["id"]}/status'
        self.api.patch(url, headers=h, json={"status":"Готовится"}).raise_for_status()
        self.api.put("/manager/clock", headers=h, json={"value":"2026-11-03T08:32"}).raise_for_status()
        self.api.patch(url, headers=h, json={"status":"Готов"}).raise_for_status()
        self.assertIn("Готов", self.click("Обновить статус"))
        self.api.patch(url, headers=h, json={"status":"Выдан"}).raise_for_status()
        self.assertIn("Выдан", self.click("Обновить статус"))
        self.assertIn("300 ₽", self.click("Повторить"))

    def test_move(self):
        h = self.staff()
        self.click("Согласен", "Кофе", "Капучино", "В корзину", "Выбрать время", "08:35", "Оплатить")
        close = dict(start_date="2026-11-03", end_date="2026-11-03", start_slot="08:35",
                     end_slot="08:35", reason="Уборка", immediate_cancel=False)
        self.assertEqual(self.api.post("/manager/slots/close", headers=h, json=close).json()["count"], 1)
        self.click("Перенести")
        self.assertNotIn("08:35", self.buttons)
        self.assertIn("08:40", self.click("08:40"))
        self.assertIn("Возврат", self.click("Отменить заказ"))
        self.click("Меню", "Согласие", "Удаление данных")
        self.assertIn("удалены", self.click("Удалить мои данные"))

    def test_price_confirmed_again_after_edit(self):
        self.click("Согласен", "Кофе", "Капучино", "В корзину", "Выбрать время", "08:35")
        h = self.staff()
        self.api.patch("/manager/menu/3", headers=h, json={"price_m": 500}).raise_for_status()
        self.assertIn("Проверьте корзину", self.click("Оплатить"))
        self.assertIn("500 ₽", self.click("Корзина"))
        self.assertEqual(self.api.get("/barista/orders", headers=h).json(), [])

    def test_big_order_and_filter(self):
        self.click("Согласен", "Исключить", "молоко")
        self.assertFalse(any(k.startswith("Капучино") for k in self.buttons))
        self.click("Меню", "Кофе", "Латте", "В корзину", "+", "+", "+")
        self.assertIn("Уменьшите", self.click("Выбрать время"))

    def test_closed_slot_notification_and_timeout(self):
        from core import telegram
        h = self.staff()
        self.click("Согласен", "Кофе", "Капучино", "В корзину", "Выбрать время", "08:35", "Оплатить")
        close = dict(start_date="2026-11-03", end_date="2026-11-03", start_slot="08:35",
                     end_slot="08:35", reason="Уборка", immediate_cancel=False)
        self.api.post("/manager/slots/close", headers=h, json=close).raise_for_status()
        event, = telegram.claim_events()
        with patch.object(telegram, "send_message", return_value=True) as send:
            telegram.deliver("test", event)
            self.assertEqual(send.call_args.args[-1], event["order_id"])
        self.api.put("/manager/clock", headers=h, json={"value":"2026-11-03T08:30"}).raise_for_status()
        self.assertIn("Отменён баром", self.click("Обновить статус"))

    def test_guest_cancel_cutoff_seconds(self):
        h = self.staff()
        for _ in range(2):
            self.send("yes")
            self.click("Кофе", "Капучино", "В корзину", "Выбрать время", "09:00", "Оплатить")
        for sec, expected in (("00", "Отменён гостем"), ("01", "истёк")):
            stamp = "2026-11-03T08:55:" + sec
            self.api.put("/manager/clock", headers=h, json={"value":stamp}).raise_for_status()
            self.click("Меню", "Мои заказы")
            self.click(next(k for k in self.buttons if "Принят" in k and "2026-11-03" in k))
            self.assertIn(expected, self.click("Отменить заказ"))

    def test_capacity_boundary(self):
        h = self.staff()
        self.click("Согласен", "Кофе", "Капучино", "В корзину", "+", "Выбрать время", "08:35", "Оплатить")
        self.click("Меню", "Кофе", "Капучино", "В корзину", "Добавить", "Выпечка", "Круассан классический", "В корзину", "Выбрать время")
        self.assertIn("08:35", self.buttons)
        self.api.patch("/manager/slots", headers=h, json={"preorder_share":0.4}).raise_for_status()
        self.click("Корзина", "Выбрать время")
        self.assertNotIn("08:35", self.buttons)
        self.api.patch("/manager/slots", headers=h, json={"preorder_share":0.6}).raise_for_status()
        self.click("Корзина")
        self.send(list(v for v in self.buttons.values() if v.startswith("plus:"))[-1])
        self.click("Выбрать время")
        self.assertNotIn("08:35", self.buttons)
        self.assertIn("08:40", self.buttons)

    def test_peak(self):
        report = self.api.get("/manager/summary?date=2026-11-02", headers=self.staff()).json()
        self.assertEqual(report["order_count"], 40)
        self.assertEqual(max(s["load"] for s in report["slots"]), 4.5)
        self.assertTrue(all(s["load"] <= s["capacity"] for s in report["slots"]))
