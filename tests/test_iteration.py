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
                                     MANAGER_PASSWORD=self.password, SECRET_KEY=secret))
        seed()
        self.client = self.enterContext(TestClient(app))
        self.guest = {"X-Bot-Key": secret, "X-Guest-ID": "900000001"}
        self.other = self.guest | {"X-Guest-ID": "900000002"}

    def add(self, item, qty=1, **options):
        return self.client.post("/me/cart/lines", headers=self.guest,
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
