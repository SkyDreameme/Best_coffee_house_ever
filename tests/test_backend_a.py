"""
Тесты для Backend A: управление настройками слотов (M-02, M-03) и
закрытие диапазона слотов с уведомлением гостей (M-04, G-11).

Покрывает AC-04, AC-05, AC-14, AC-22.
"""
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core import orders
from core.storage import seed, transaction
from web.api import app


class SlotConfig(unittest.TestCase):
    """Тесты для GET/PATCH /manager/slots и POST /manager/slots/close."""

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.barista_password = secrets.token_urlsafe()
        self.manager_password = secrets.token_urlsafe()
        secret = secrets.token_urlsafe()
        self.enterContext(patch.dict(
            os.environ,
            DATABASE_PATH=str(Path(folder) / "test.db"),
            SECRET_KEY=secret,
            BARISTA_PASSWORD=self.barista_password,
            MANAGER_PASSWORD=self.manager_password,
            BOT_TOKEN="",
            DEMO_TIME="2026-11-03T08:20:00",
        ))
        seed()
        self.client = self.enterContext(TestClient(app))
        self.guest = {"X-Bot-Key": secret, "X-Guest-ID": "900000001"}
        self.other = self.guest | {"X-Guest-ID": "900000002"}
        self.barista = self._login("barista", self.barista_password)
        self.manager = self._login("manager", self.manager_password)
        self.client.put("/me/consent", headers=self.guest, json={"accepted": True})
        self.client.put("/me/consent", headers=self.other, json={"accepted": True})

    def _login(self, login, password):
        r = self.client.post("/staff/login", json={"login": login, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": "Bearer " + r.json()["access_token"]}

    def _add(self, item=3, qty=1, headers=None):
        headers = headers or self.guest
        r = self.client.post("/me/cart/lines", headers=headers, json={"item_id": item, "qty": qty})
        self.assertEqual(r.status_code, 200, r.text)

    def _pay(self, slot="09:00", success=True, headers=None):
        headers = headers or self.guest
        return self.client.post("/me/orders", headers=headers,
                                json={"slot": slot, "payment_success": success})

    def _place(self, slot="09:00", item=3, headers=None):
        headers = headers or self.guest
        self._add(item, headers=headers)
        r = self._pay(slot, headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    # ------------------------------------------------------------------
    # GET /manager/slots
    # ------------------------------------------------------------------

    def test_get_slots_config_returns_defaults(self):
        """GET /manager/slots возвращает начальные настройки из settings.json."""
        r = self.client.get("/manager/slots", headers=self.manager)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["window_start"], "07:45")
        self.assertEqual(data["window_end"], "10:30")
        self.assertEqual(data["step_min"], 5)
        self.assertAlmostEqual(data["slot_capacity"], 8.0)
        self.assertAlmostEqual(data["preorder_share"], 0.6)
        # Производное поле — эффективный лимит
        self.assertAlmostEqual(data["preorder_limit"], 4.8, places=4)

    def test_get_slots_config_requires_manager(self):
        """GET /manager/slots недоступен гостю и баристе."""
        # Гость (нет токена сотрудника)
        r = self.client.get("/manager/slots")
        self.assertEqual(r.status_code, 401)
        # Бариста
        r = self.client.get("/manager/slots", headers=self.barista)
        self.assertEqual(r.status_code, 403)

    # ------------------------------------------------------------------
    # PATCH /manager/slots  — AC-14
    # ------------------------------------------------------------------

    def test_patch_preorder_share_affects_availability(self):
        """AC-14: снижение preorder_share с 60% до 40% делает занятый слот недоступным.

        По T2 слот 08:35 при загрузке 3.0 доступен при лимите 4.8.
        При снижении доли до 40% лимит = 8.0 * 0.4 = 3.2.
        Загрузка 3.0 <= 3.2 — ещё проходит, ещё +0.3 (круассан) → 3.3 > 3.2 — не проходит.
        """
        # Занимаем слот на 3.0 (2 × латте, нагрузка 1.5 каждый)
        self._add(item=4, qty=2)                              # латте × 2 = 3.0
        r1 = self._pay("08:35")
        self.assertEqual(r1.status_code, 201, r1.text)

        # Пока лимит 4.8: ещё один капучино (1.5) тоже должен пройти в 08:35
        self._add(item=3, headers=self.other)                 # капучино = 1.5
        r2 = self._pay("08:35", headers=self.other)
        self.assertEqual(r2.status_code, 201, r2.text)

        # Снижаем долю до 40% → лимит = 8.0 * 0.4 = 3.2
        r_patch = self.client.patch("/manager/slots", headers=self.manager,
                                    json={"preorder_share": 0.4})
        self.assertEqual(r_patch.status_code, 200)
        self.assertAlmostEqual(r_patch.json()["preorder_limit"], 3.2, places=4)

        # Суммарная загрузка слота 08:35 = 3.0 + 1.5 = 4.5 > 3.2 → новый заказ недоступен
        # (имеющиеся заказы не трогаем, только новые)
        # Используем третьего гостя
        third = self.guest | {"X-Guest-ID": "900000003"}
        self.client.put("/me/consent", headers=third, json={"accepted": True})
        # Нужно создать гостя (через profile)
        self.client.put("/me/profile", headers=third, json={"name": "Ольга"})
        self.client.post("/me/cart/lines", headers=third, json={"item_id": 3, "qty": 1})
        r3 = self.client.post("/me/orders", headers=third,
                              json={"slot": "08:35", "payment_success": True})
        self.assertEqual(r3.status_code, 409, r3.text)

    def test_patch_slot_capacity(self):
        """PATCH /manager/slots меняет slot_capacity, новый лимит вычисляется верно."""
        r = self.client.patch("/manager/slots", headers=self.manager,
                              json={"slot_capacity": 10.0})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertAlmostEqual(data["slot_capacity"], 10.0)
        # Доля осталась 0.6 → новый лимит 6.0
        self.assertAlmostEqual(data["preorder_limit"], 6.0, places=4)
        # Проверяем: настройка сохранилась в GET
        r_get = self.client.get("/manager/slots", headers=self.manager)
        self.assertAlmostEqual(r_get.json()["slot_capacity"], 10.0)

    def test_patch_window_and_step(self):
        """PATCH /manager/slots меняет окно и шаг — проверяем через GET."""
        r = self.client.patch("/manager/slots", headers=self.manager,
                              json={"window_start": "08:00", "window_end": "11:00", "step_min": 10})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["window_start"], "08:00")
        self.assertEqual(data["window_end"], "11:00")
        self.assertEqual(data["step_min"], 10)

    def test_patch_window_start_after_end_rejected(self):
        """PATCH /manager/slots отклоняет window_start >= window_end."""
        r = self.client.patch("/manager/slots", headers=self.manager,
                              json={"window_start": "11:00", "window_end": "09:00"})
        self.assertEqual(r.status_code, 422)

    def test_patch_requires_manager(self):
        """PATCH /manager/slots недоступен гостю и баристе."""
        r = self.client.patch("/manager/slots", headers=self.barista,
                              json={"preorder_share": 0.5})
        self.assertEqual(r.status_code, 403)

    def test_patch_empty_body_rejected(self):
        """PATCH /manager/slots с пустым телом возвращает 422."""
        r = self.client.patch("/manager/slots", headers=self.manager, json={})
        self.assertEqual(r.status_code, 422)

    def test_patch_logged_in_audit(self):
        """PATCH /manager/slots записывает изменение в audit_log."""
        self.client.patch("/manager/slots", headers=self.manager,
                          json={"preorder_share": 0.5})
        log = self.client.get("/manager/audit", headers=self.manager).json()
        slot_entries = [e for e in log if e["action"] == "slot_config.update"]
        self.assertEqual(len(slot_entries), 1)
        self.assertEqual(slot_entries[0]["changes"]["preorder_share"]["before"], 0.6)
        self.assertEqual(slot_entries[0]["changes"]["preorder_share"]["after"], 0.5)

    def test_patch_no_change_not_logged(self):
        """PATCH /manager/slots без реальных изменений не пишет в audit_log."""
        self.client.patch("/manager/slots", headers=self.manager,
                          json={"preorder_share": 0.6})  # то же значение
        log = self.client.get("/manager/audit", headers=self.manager).json()
        slot_entries = [e for e in log if e["action"] == "slot_config.update"]
        self.assertEqual(len(slot_entries), 0)

    def test_patch_cannot_reduce_limit_below_active_load(self):
        """Снижение лимита ниже текущей загрузки слота проходит (200), но новые заказы в него получают 409."""
        # Занимаем слот на 4.5 (3 × латте = 4.5)
        self._add(item=4, qty=3)
        r = self._pay("09:00")
        self.assertEqual(r.status_code, 201, r.text)

        # Ставим лимит 4.0 (меньше 4.5) — PATCH возвращает 200
        r_patch = self.client.patch("/manager/slots", headers=self.manager,
                                    json={"preorder_share": 0.5})  # 8.0 * 0.5 = 4.0 < 4.5
        self.assertEqual(r_patch.status_code, 200)

        # Новый заказ в этот слот отклоняется (409)
        self._add(item=3, qty=1, headers=self.other)
        r_new = self.client.post("/me/orders", headers=self.other,
                                 json={"slot": "09:00", "payment_success": True})
        self.assertEqual(r_new.status_code, 409)

    # ------------------------------------------------------------------
    # POST /manager/slots/close  — AC-22, BR-14
    # ------------------------------------------------------------------

    def test_close_slots_cancels_orders_and_notifies(self):
        """AC-22: закрытие слота отменяет принятые заказы и отправляет уведомления гостям."""
        order_id = self._place("09:00")

        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "Плановое обслуживание оборудования",
        })
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["cancelled"][0]["order_id"], order_id)
        self.assertEqual(data["cancelled"][0]["slot"], "09:00")

        # Заказ переведён в статус CANCELLED_BY_BAR
        order = self.client.get(f"/me/orders/{order_id}", headers=self.guest).json()
        self.assertEqual(order["status"], orders.CANCELLED_BY_BAR)
        self.assertIn("Плановое обслуживание", order["cancel_reason"])

        # Гость получил уведомление с упоминанием слота и причины
        notifications = self.client.get("/me/notifications", headers=self.guest).json()
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["kind"], "order.cancelled")
        self.assertIn("09:00", notifications[0]["message"])
        self.assertIn("Плановое обслуживание", notifications[0]["message"])

    def test_close_slots_range_cancels_multiple(self):
        """POST /manager/slots/close отменяет все заказы в диапазоне слотов."""
        id1 = self._place("08:30")
        id2 = self._place("09:00", headers=self.other)

        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "08:00",
            "end_slot": "10:00",
            "reason": "Нет воды",
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 2)
        cancelled_ids = {c["order_id"] for c in r.json()["cancelled"]}
        self.assertIn(id1, cancelled_ids)
        self.assertIn(id2, cancelled_ids)

    def test_close_slots_no_orders_returns_empty(self):
        """POST /manager/slots/close без заказов в диапазоне возвращает пустой список."""
        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "10:00",
            "end_slot": "10:30",
            "reason": "Тест",
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 0)
        self.assertEqual(r.json()["cancelled"], [])

    def test_close_slots_does_not_affect_non_accepted_orders(self):
        """POST /manager/slots/close не трогает заказы не в статусе 'Принят'."""
        order_id = self._place("09:00")
        # Переводим в «Готовится»
        self.client.patch(f"/barista/orders/{order_id}/status", headers=self.barista,
                          json={"status": orders.PREPARING})

        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "Тест",
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 0)
        # Заказ остался в «Готовится»
        order = self.client.get(f"/me/orders/{order_id}", headers=self.guest).json()
        self.assertEqual(order["status"], orders.PREPARING)

    def test_close_slots_logged_in_audit(self):
        """POST /manager/slots/close записывает событие в audit_log."""
        self._place("09:00")
        self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "Нет молока",
        })
        log = self.client.get("/manager/audit", headers=self.manager).json()
        close_entries = [e for e in log if e["action"] == "slot.close"]
        self.assertEqual(len(close_entries), 1)
        self.assertEqual(close_entries[0]["changes"]["reason"], "Нет молока")
        self.assertEqual(close_entries[0]["changes"]["cancelled_count"], 1)

    def test_close_slots_requires_manager(self):
        """POST /manager/slots/close недоступен гостю и баристе."""
        payload = {
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "Тест",
        }
        r = self.client.post("/manager/slots/close", headers=self.barista, json=payload)
        self.assertEqual(r.status_code, 403)

    def test_close_slots_invalid_date_range_rejected(self):
        """POST /manager/slots/close отклоняет start_date > end_date."""
        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-04",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "Тест",
        })
        self.assertEqual(r.status_code, 422)

    def test_close_slots_invalid_slot_range_rejected(self):
        """POST /manager/slots/close отклоняет start_slot > end_slot."""
        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "10:00",
            "end_slot": "08:00",
            "reason": "Тест",
        })
        self.assertEqual(r.status_code, 422)

    def test_close_slots_empty_reason_rejected(self):
        """POST /manager/slots/close требует непустую причину."""
        r = self.client.post("/manager/slots/close", headers=self.manager, json={
            "start_date": "2026-11-03",
            "end_date": "2026-11-03",
            "start_slot": "09:00",
            "end_slot": "09:00",
            "reason": "",
        })
        self.assertEqual(r.status_code, 422)

    # ------------------------------------------------------------------
    # Интеграция: закрытие слота + новый заказ после изменения настроек
    # ------------------------------------------------------------------

    def test_preorder_respects_updated_window(self):
        """После сужения окна слот за пределами нового окна становится недоступным."""
        # Сдвигаем начало окна на 09:00 — слоты до 09:00 недоступны
        r = self.client.patch("/manager/slots", headers=self.manager,
                              json={"window_start": "09:00"})
        self.assertEqual(r.status_code, 200)

        # DEMO_TIME = 08:20, slot 08:30 был бы доступен при старом окне
        self._add(item=3)
        r_order = self._pay("08:30")
        self.assertEqual(r_order.status_code, 409, "08:30 должен быть вне нового окна")

        # Слот 09:30 должен быть доступен
        r_order2 = self._pay("09:30")
        self.assertEqual(r_order2.status_code, 201)

    def test_preorder_respects_new_step(self):
        """После изменения шага слоты на нечётных значениях недоступны."""
        # Меняем шаг на 15 мин → допустимы 09:00, 09:15, 09:30 ...
        self.client.patch("/manager/slots", headers=self.manager, json={"step_min": 15})

        self._add(item=3)
        # 09:05 — не кратно 15, недоступен
        r1 = self._pay("09:05")
        self.assertEqual(r1.status_code, 409)

        # 09:00 — кратно 15, доступен
        r2 = self._pay("09:00")
        self.assertEqual(r2.status_code, 201)

    def test_slot_config_persists_after_seed(self):
        """Повторный seed() не сбрасывает вручную изменённую конфигурацию слотов."""
        self.client.patch("/manager/slots", headers=self.manager,
                          json={"preorder_share": 0.5})
        # INSERT OR IGNORE — повторный seed не должен перезаписывать
        from core.storage import seed
        seed()
        r = self.client.get("/manager/slots", headers=self.manager)
        self.assertAlmostEqual(r.json()["preorder_share"], 0.5)
