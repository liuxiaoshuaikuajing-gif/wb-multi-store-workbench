from contextlib import closing
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import app
import auth
import shared
import wb_ops
import wb_promotions
import workflow


class PromotionsTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="wb-promos-")
        self.addCleanup(td.cleanup)
        p = patch.object(shared, "DATA", Path(td.name))
        p.start()
        self.addCleanup(p.stop)
        r = patch.object(shared, "reveal_text", return_value="fake-token")
        r.start()
        self.addCleanup(r.stop)
        wb_promotions.invalidate_cache()
        shared.init()
        auth.init()
        workflow.init()
        with closing(shared.db()) as c, c:
            for sid, name, scopes, owner in (
                ("s1", "主店A", 1 << 3, None),
                ("s2", "主店B", 1 << 3, None),
                ("sa", "代理店A", 1 << 3, 2),
            ):
                c.execute(
                    "INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,owner_agent_id) VALUES(?,?,?,0,0,?,?,0,?)",
                    (sid, name, b"enc", scopes, int(time.time()) + 3600, owner),
                )
        auth.setup_admin("admin", "Admin123!", "总管理员")
        self.admin = auth.authenticate("admin", "Admin123!")[1]
        self.agent = auth.save_user(
            {"username": "ag1", "displayName": "代理一号", "role": "agent", "password": "Agent123!"}
        )
        self.staff_no_promo = auth.save_user(
            {
                "username": "st1",
                "displayName": "客服同事",
                "role": "staff",
                "password": "Staff123!",
                "permissions": ["overview", "orders"],
                "storeScope": "all",
            }
        )
        self.staff_s1 = auth.save_user(
            {
                "username": "st2",
                "displayName": "运营同事",
                "role": "staff",
                "password": "Staff123!",
                "permissions": ["promotions"],
                "storeScope": "selected",
                "allowedStores": ["s1"],
            }
        )

    def _mock_wb(self, store, area, path, method="GET", body=None):
        self.calls.append((store["id"], area, path, method, body))
        if area == "calendar" and path.startswith("/api/v1/calendar/promotions?"):
            if store["id"] == "s2":
                return {
                    "data": {
                        "promotions": [
                            {
                                "id": 3327,
                                "name": "Повышаем заказы",
                                "startDateTime": "2026-12-15T00:00:00Z",
                                "endDateTime": "2027-01-14T23:59:59Z",
                                "type": "auto",
                            }
                        ]
                    }
                }
            return {
                "data": {
                    "promotions": [
                        {
                            "id": 3327,
                            "name": "Повышаем заказы",
                            "startDateTime": "2026-12-15T00:00:00Z",
                            "endDateTime": "2027-01-14T23:59:59Z",
                            "type": "auto",
                        },
                        {
                            "id": 2766,
                            "name": "Новинки",
                            "startDateTime": "2026-08-01T00:00:00Z",
                            "endDateTime": "2099-12-31T23:59:59Z",
                            "type": "regular",
                        },
                    ]
                }
            }
        if area == "calendar" and path.startswith("/api/v1/calendar/promotions/details"):
            catalog = {
                "3327": {
                    "id": 3327,
                    "name": "Повышаем заказы",
                    "type": "auto",
                    "startDateTime": "2026-12-15T00:00:00Z",
                    "endDateTime": "2027-01-14T23:59:59Z",
                    "inPromoActionTotal": 2,
                    "inPromoActionLeftovers": 2,
                    "notInPromoActionTotal": 100,
                    "notInPromoActionLeftovers": 100,
                    "exceptionProductsCount": 5,
                    "participationPercentage": 2,
                    "advantages": ["Бустинг"],
                    "ranging": [{"participationRate": 1, "boost": 25}],
                },
                "2766": {
                    "id": 2766,
                    "name": "Новинки",
                    "type": "regular",
                    "startDateTime": "2026-08-01T00:00:00Z",
                    "endDateTime": "2099-12-31T23:59:59Z",
                    "inPromoActionTotal": 1,
                    "inPromoActionLeftovers": 1,
                    "notInPromoActionTotal": 2,
                    "notInPromoActionLeftovers": 2,
                    "participationPercentage": 33,
                },
            }
            return {
                "data": {
                    "promotions": [
                        v for k, v in catalog.items() if ("promotionIDs=" + k) in path
                    ]
                }
            }
        if area == "calendar" and path.startswith("/api/v1/calendar/promotions/nomenclatures"):
            if "inAction=true" in path:
                return {
                    "data": {
                        "nomenclatures": [
                            {"id": 101, "inAction": True, "price": 200, "currencyCode": "CNY", "planPrice": 150, "discount": 40, "planDiscount": 45}
                        ]
                    }
                }
            return {
                "data": {
                    "nomenclatures": [
                        {"id": 201, "inAction": False, "price": 300, "currencyCode": "CNY", "planPrice": 180, "discount": 40, "planDiscount": 50},
                        {"id": 202, "inAction": False, "price": 400, "currencyCode": "CNY", "planPrice": 250, "discount": 35, "planDiscount": 45},
                    ]
                }
            }
        if area == "prices" and path == "/api/v2/list/goods/filter":
            return {
                "data": {
                    "listGoods": [
                        {"nmID": 201, "vendorCode": "SKU-ALPHA"},
                        {"nmID": 202, "vendorCode": "SKU-BETA"},
                        {"nmID": 101, "vendorCode": "SKU-IN"},
                    ]
                }
            }
        if area == "calendar" and path == "/api/v1/calendar/promotions/upload":
            return {"data": {"uploadID": 9991}}
        raise AssertionError(f"Unexpected call {area} {path}")

    def test_overview_nomenclatures_auto_guard_and_batch_join(self):
        self.calls = []
        with patch.object(wb_ops, "wb", side_effect=self._mock_wb):
            data = app.get_api("promotions", {}, user=self.admin)
            self.assertEqual(data["summary"]["totalStores"], 3)
            self.assertEqual(data["summary"]["autoPromos"], 3)
            self.assertEqual(data["summary"]["regularPromos"], 2)
            self.assertEqual(data["summary"]["autoExceptions"], 15)

            with self.assertRaisesRegex(ValueError, "422"):
                app.get_api("promotions/nomenclatures", {"store": "s1", "promotionId": "3327"}, user=self.admin)

            noms = app.get_api(
                "promotions/nomenclatures",
                {"store": "s1", "promotionId": "2766", "inAction": "0", "search": "beta"},
                user=self.admin,
            )
            self.assertEqual(len(noms["items"]), 1)
            self.assertEqual(noms["items"][0]["vendorCode"], "SKU-BETA")

            res = wb_promotions.join_promotion(shared.store("s1"), 2766, nm_ids=[201, 202], upload_now=True)
            self.assertEqual(res["submitted"], 2)
            self.assertEqual(res["uploadIds"], [9991])

            res_all = wb_promotions.join_promotion(shared.store("s1"), 2766, join_all=True, upload_now=False)
            self.assertEqual(res_all["submitted"], 2)
            upload_calls = [c for c in self.calls if c[2] == "/api/v1/calendar/promotions/upload"]
            self.assertEqual(upload_calls[-1][4]["data"]["uploadNow"], False)

    def test_permissions_store_isolation_and_confirm_guard(self):
        self.calls = []
        with patch.object(wb_ops, "wb", side_effect=self._mock_wb):
            with self.assertRaises(PermissionError):
                app.get_api("promotions", {}, user=self.staff_no_promo)
            with self.assertRaises(PermissionError):
                app.get_api("promotions", {"store": "s2"}, user=self.staff_s1)

            st_data = app.get_api("promotions", {}, user=self.staff_s1)
            self.assertEqual({x["storeId"] for x in st_data["items"]}, {"s1"})

            ag_data = app.get_api("promotions", {}, user=self.agent)
            self.assertEqual({x["storeId"] for x in ag_data["items"]}, {"sa"})

            with self.assertRaisesRegex(ValueError, "2766"):
                app.post_api(
                    "promotions/join",
                    {"store": "s1", "promotionId": 2766, "joinAll": True, "confirm": "wrong"},
                    user=self.staff_s1,
                )


if __name__ == "__main__":
    unittest.main()
