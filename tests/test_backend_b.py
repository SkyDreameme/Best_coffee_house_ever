import csv
import io
import json
import os
import secrets
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient

from core import orders, telegram
from core.storage import ROOT, seed, transaction
from web.api import app


class BackendB(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.barista_password = secrets.token_urlsafe()
        self.manager_password = secrets.token_urlsafe()
        secret = secrets.token_urlsafe()
        self.enterContext(patch.dict(os.environ, DATABASE_PATH=str(Path(folder) / "test.db"),
                                     SECRET_KEY=secret, BARISTA_PASSWORD=self.barista_password,
                                     MANAGER_PASSWORD=self.manager_password, BOT_TOKEN="",
                                     DEMO_TIME="2026-11-03T08:20:00"))
        seed()
        self.client = self.enterContext(TestClient(app))
        self.guest = {"X-Bot-Key": secret, "X-Guest-ID": "900000001"}
        self.other = self.guest | {"X-Guest-ID": "900000002"}
        self.barista = self.login("barista", self.barista_password)
        self.manager = self.login("manager", self.manager_password)
        self.client.put("/me/consent", headers=self.guest, json={"accepted": True})

    def login(self, login, password):
        response = self.client.post("/staff/login", json={"login": login, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["role"], login)
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    def add(self, item=3, qty=1, **options):
        response = self.client.post("/me/cart/lines", headers=self.guest,
                                    json={"item_id": item, "qty": qty, **options})
        self.assertEqual(response.status_code, 200, response.text)

    def pay(self, slot="09:00", success=True):
        return self.client.post("/me/orders", headers=self.guest,
                                json={"slot": slot, "payment_success": success})

    def place_order(self, slot="09:00", item=3):
        self.add(item)
        response = self.pay(slot)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def status(self, order, status, **fields):
        return self.client.patch(f"/barista/orders/{order}/status", headers=self.barista,
                                 json={"status": status, **fields})

    def notifications(self, guest=None, after=0):
        response = self.client.get("/me/notifications", headers=guest or self.guest, params={"after": after})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def queue(self, **params):
        response = self.client.get("/barista/orders", headers=self.barista, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_staff_roles(self):
        for path in ("/manager/menu", "/manager/summary", "/manager/summary.csv", "/manager/audit"):
            self.assertEqual(self.client.get(path, headers=self.barista).status_code, 403)
        self.assertEqual(self.client.get("/barista/orders", headers=self.guest).status_code, 401)
        self.assertEqual(self.client.get("/barista/orders", headers=self.manager).status_code, 200)
        self.assertEqual(self.client.get("/me/orders", headers=self.manager).status_code, 422)
        self.assertEqual(self.client.post("/manager/login", json={
            "login": "barista", "password": self.barista_password,
        }).status_code, 401)

    def test_queue_search_and_ready_event(self):
        self.add(3, milk="овсяное")
        self.add(17)
        self.assertEqual(self.pay(success=False).status_code, 409)
        self.assertEqual(self.queue(), [])
        start = time.monotonic()
        order = self.pay().json()
        self.assertEqual((order["number"], order["total_rub"]), ("001", 520))
        second = self.place_order("08:50")
        self.assertEqual([x["id"] for x in self.queue()], [second, order["id"]])
        self.assertEqual([x["id"] for x in self.queue(q="№ 001")], [order["id"]])
        self.assertEqual(len(self.queue(q="ПАВ")), 2)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.status(order["id"], orders.ISSUED).status_code, 409)
        self.assertEqual(self.status(order["id"], orders.PREPARING).status_code, 200)
        self.assertEqual(self.status(order["id"], orders.READY).status_code, 409)
        os.environ["DEMO_TIME"] = "2026-11-03T08:58:00"
        start = time.monotonic()
        self.assertEqual(self.status(order["id"], orders.READY).status_code, 200)
        ready, = self.notifications()
        self.assertEqual((ready["kind"], ready["order_id"]), ("order.ready", order["id"]))
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.notifications(self.other), [])
        self.assertEqual(self.notifications(after=ready["id"]), [])
        self.assertEqual(self.status(order["id"], orders.ISSUED).status_code, 200)
        log = self.client.get("/manager/audit", headers=self.manager, params={"after": 0}).json()
        self.assertEqual([row["changes"]["after"] for row in log if row["entity_id"] == order["id"]],
                         [orders.ACCEPTED, orders.PREPARING, orders.READY, orders.ISSUED])
        self.assertEqual(log[-1]["actor"], "barista")

    def test_stop_list_and_cancellation(self):
        order = self.place_order(item=17)
        self.add(17)
        path = "/barista/stop-list/17"
        self.assertEqual(self.client.patch(path, headers=self.barista, json={"in_stop_list": True}).status_code, 200)
        self.assertEqual(self.queue()[0]["stop_list_items"], [17])
        self.assertEqual(self.pay("08:55").status_code, 409)
        self.assertEqual(self.client.post("/me/cart/lines", headers=self.guest,
                                          json={"item_id": 17, "qty": 1}).status_code, 409)
        self.assertEqual(self.status(order, orders.CANCELLED_BY_BAR, reason=" ").status_code, 422)
        self.assertEqual(self.status(order, orders.CANCELLED_BY_BAR, reason="Позиция закончилась").status_code, 200)
        notice, = self.notifications()
        self.assertEqual(notice["kind"], "order.cancelled")
        self.assertIn("Позиция закончилась", notice["message"])
        original = self.client.get(f"/me/orders/{order}", headers=self.guest).json()
        edited = self.client.patch("/manager/menu/17", headers=self.manager, json={"price_m": 180})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.get(f"/me/orders/{order}", headers=self.guest).json(), original)
        log = self.client.get("/manager/audit", headers=self.manager).json()
        self.assertEqual(log[0]["changes"], {"price_m": {"before": 160, "after": 180}})
        self.assertEqual(log[0]["actor"], "manager")
        self.assertTrue(log[0]["at"].endswith("+03:00"))

    def test_expiry_boundary_and_issue_race(self):
        order = self.place_order()
        self.status(order, orders.PREPARING)
        os.environ["DEMO_TIME"] = "2026-11-03T08:58:00"
        self.assertEqual(self.status(order, orders.READY).status_code, 200)
        os.environ["DEMO_TIME"] = "2026-11-03T09:12:59"
        self.assertEqual(self.queue()[0]["status"], orders.READY)
        os.environ["DEMO_TIME"] = "2026-11-03T09:13:00"
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.status(order, orders.ISSUED).status_code, range(2)))
        self.assertEqual(codes, [409, 409])
        self.assertEqual(self.queue()[0]["status"], orders.EXPIRED)
        self.assertEqual([x["kind"] for x in self.notifications()], ["order.ready", "order.expired"])

    def test_data_deletion_and_new_profile(self):
        order = self.place_order()
        self.status(order, orders.CANCELLED_BY_BAR, reason="Причина")
        chosen = "/me/orders"
        self.assertNotIn(order, [x["id"] for x in self.client.get(chosen, headers=self.other).json()])
        self.assertIn(order, [x["id"] for x in self.client.get(chosen, headers=self.guest).json()])
        self.assertEqual(self.client.delete("/me/data", headers=self.guest).status_code, 204)
        seed()
        self.assertEqual(self.client.get(chosen, headers=self.guest).status_code, 404)
        self.assertEqual(self.queue()[0]["guest_name"], "Обезличено")
        self.assertIsNone(self.queue()[0]["cancel_reason"])
        self.assertEqual(self.client.put("/me/profile", headers=self.guest, json={"name": "Павел"}).status_code, 200)
        self.assertEqual(self.client.get(f"{chosen}/{order}", headers=self.guest).status_code, 404)
        self.assertEqual(self.notifications(), [])

    def test_existing_database_upgrade_preserves_demo_order(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, DATABASE_PATH=str(Path(folder) / "legacy.db")):
                schema = (ROOT / "core/schema.sql").read_text().split("CREATE TABLE IF NOT EXISTS order_flow")[0]
                snapshot = {"status": "Демо", "total_rub": 150, "lines": [], "quantity": 0}
                with transaction(True) as db:
                    for statement in schema.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute("INSERT INTO guests VALUES (900000001,'Павел',1)")
                    db.execute("INSERT INTO orders VALUES (1,900000001,?)", (json.dumps(snapshot),))
                seed()
                response = self.client.get("/me/orders/1", headers=self.guest)
                self.assertEqual(response.json(), {"id": 1, **snapshot})
                self.barista = self.login("barista", self.barista_password)
                self.assertEqual(self.queue(), [])

    def test_seed_summary_csv_and_reset(self):
        with transaction() as db:
            days = dict(db.execute("SELECT service_date,count(*) FROM order_flow GROUP BY service_date"))
            self.assertEqual(sorted(days.values()), [12, 12, 12, 12, 12, 40])
        prefix = "/manager/summary"
        day = "2026-10-26"
        with (ROOT / "data/demo/orders_history.csv").open(encoding="utf-8-sig", newline="") as source:
            records = [row for row in csv.DictReader(source, delimiter=";") if row["date"] == day]
        report = self.client.get(prefix, headers=self.manager, params={"date": day}).json()
        cancelled = sum(x["status"] in orders.CANCELLED for x in records)
        self.assertEqual(report["order_count"], len(records))
        self.assertEqual(report["cancelled_share"], cancelled / len(records))
        expired = sum(x["status"] == orders.EXPIRED for x in records)
        self.assertEqual(report["expired_share"], expired / len(records))
        ready_seconds = [
            (datetime.fromisoformat(x["ready_at"]) - datetime.fromisoformat(x["accepted_at"])).total_seconds()
            for x in records if x["ready_at"]
        ]
        self.assertEqual(report["avg_ready_seconds"], round(sum(ready_seconds) / len(ready_seconds), 2))
        self.assertEqual(len(report["slots"]), 34)
        self.assertEqual(len(report["top_items"]), 5)
        peak = self.client.get(prefix, headers=self.manager, params={"date": "2026-11-02"}).json()
        self.assertEqual(peak["order_count"], 40)
        self.assertTrue(all(x["load"] <= x["capacity"] for x in peak["slots"]))
        exported = self.client.get(prefix + ".csv", headers=self.manager, params={"date": day}).content
        self.assertTrue(exported.startswith(b"\xef\xbb\xbf"))
        self.assertIn(["Число заказов", "12"], list(csv.reader(io.StringIO(exported.decode("utf-8-sig")), delimiter=";")))
        self.place_order()
        self.client.patch("/barista/stop-list/17", headers=self.barista, json={"in_stop_list": True})
        start = time.monotonic()
        seed(reset=True)
        seed()
        self.assertLess(time.monotonic() - start, 300)
        self.assertEqual(self.client.get("/manager/audit", headers=self.manager).status_code, 403)
        self.assertEqual(self.client.get("/menu/17").json()["in_stop_list"], False)
        manager = self.login("manager", self.manager_password)
        self.assertEqual(self.client.get("/manager/audit", headers=manager).json(), [])
        with transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM order_flow").fetchone()[0], 100)

    def test_telegram_delivery_retries_and_marks_sent(self):
        order = self.place_order()
        self.status(order, orders.PREPARING)
        os.environ["DEMO_TIME"] = "2026-11-03T08:58:00"
        self.status(order, orders.READY)
        event, = telegram.claim_events()
        self.assertEqual(telegram.claim_events(), [])
        token = secrets.token_urlsafe()
        with patch.object(telegram, "send_message", return_value=False):
            telegram.deliver(token, event)
        self.assertEqual(telegram.claim_events(), [])
        with transaction(True) as db:
            db.execute("UPDATE guest_events SET retry_after=0 WHERE id=?", (event["id"],))
        event, = telegram.claim_events()
        with patch.object(telegram, "send_message", return_value=True) as send:
            telegram.deliver(token, event)
        send.assert_called_once_with(token, int(self.guest["X-Guest-ID"]), event["message"])
        self.assertEqual(telegram.claim_events(), [])

    def test_background_delivery_and_expiry(self):
        order = self.place_order()
        self.status(order, orders.PREPARING)
        os.environ["DEMO_TIME"] = "2026-11-03T08:58:00"
        ready_seen = Event()
        expired_seen = Event()

        def mock_telegram(request, timeout):
            payload = json.loads(request.data)
            self.assertEqual(payload["chat_id"], int(self.guest["X-Guest-ID"]))
            if "готов" in payload["text"]:
                ready_seen.set()
            else:
                self.assertIn("истёк", payload["text"])
                expired_seen.set()
            return io.BytesIO(b'{"ok": true}')

        with patch.dict(os.environ, BOT_TOKEN=secrets.token_urlsafe()):
            with patch.object(telegram, "urlopen", side_effect=mock_telegram), TestClient(app):
                self.assertEqual(self.status(order, orders.READY).status_code, 200)
                self.assertTrue(ready_seen.wait(5))
                os.environ["DEMO_TIME"] = "2026-11-03T09:13:00"
                self.assertTrue(expired_seen.wait(5))

    def test_concurrent_checkout_capacity(self):
        other = self.other
        self.client.put("/me/consent", headers=other, json={"accepted": True})
        self.add(4, qty=2)
        self.client.post("/me/cart/lines", headers=other, json={"item_id": 4, "qty": 2})
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(
                lambda headers: self.client.post("/me/orders", headers=headers,
                                                 json={"slot": "09:00", "payment_success": True}),
                (self.guest, other),
            ))
        self.assertEqual(sorted(x.status_code for x in responses), [201, 409])
        self.assertEqual(len(self.queue()), 1)
