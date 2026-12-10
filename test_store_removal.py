"""Exercise local store removal using temporary records and no external services."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import customer_schedule
import discount_daily
import orders_feishu
import orders_sync
import shared
import wb_ops
import workflow


def fixture_token(seller, signature="old"):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = {"sid": seller, "acc": 1, "t": False, "s": 138, "exp": 4_000_000_000}
    segment = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return header + "." + segment + "." + signature


class StoreRemovalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for p in (
            patch.object(shared, "DATA", Path(directory.name)),
            patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1"}),
            patch.object(shared, "_protect", side_effect=lambda data, decrypt=False: bytes(data)),
            patch.object(
                shared.urllib.request, "build_opener", side_effect=AssertionError("Unexpected WB request")
            ),
            patch.object(
                shared.urllib.request, "urlopen", side_effect=AssertionError("Unexpected HTTP request")
            ),
        ):
            p.start()
            self.addCleanup(p.stop)
        app.initialize()
        shared.set_setting("feishu_url", "https://test.feishu.cn/wiki/TESTBOOK")
        self.a = shared.save_store("测试甲", fixture_token("A"))
        self.b = shared.save_store("测试乙", fixture_token("B"))
        self.store_a = shared.store(self.a)
        self.old_session = workflow.launch(self.store_a)["launchToken"]
        self.other_session = workflow.launch(shared.store(self.b))["launchToken"]
        wb_ops.save_case(self.store_a, "CASE-1", 10, "历史答复")
        discount_daily.save_rules(
            [self.a, self.b], {"prefixes": ["SKU-"], "enabled": True, "time": "09:00"}
        )
        customer_schedule.seed(self.a)
        customer_schedule.seed(self.b)
        with orders_sync.database() as c:
            c.execute("UPDATE customer_settings SET enabled=1")
            c.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,seller_price,cost,sheet_managed)
                   VALUES(?, 'O1', '测试甲', '2026-11-01T12:00:00.000+08:00', '50', '22', 1)""",
                (self.a,),
            )

    def remove_a(self):
        app.post_api("stores/remove", {"store": self.a, "confirmation": self.a})

    def test_confirmation_and_deleting_the_same_store_twice(self):
        for body in ({"store": self.a}, {"store": self.a, "confirmation": self.b}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                app.post_api("stores/remove", body)
        self.assertEqual({s["id"] for s in shared.stores()}, {self.a, self.b})
        self.remove_a()
        self.remove_a()
        self.assertEqual([s["id"] for s in app.get_api("stores", {})], [self.b])
        self.assertEqual([s["id"] for s in discount_daily.all_rules()], [self.b])
        self.assertEqual(app.get_api("orders", {})["total"], 0)
        self.assertEqual(app.get_api("orders", {"store": self.a})["total"], 0)
        with self.assertRaises(ValueError):
            shared.store(self.a)
        with orders_sync.database() as c:
            record = c.execute("SELECT credential,removed_at FROM stores WHERE id=?", (self.a,)).fetchone()
            self.assertFalse(record["credential"])
            self.assertIsNotNone(record["removed_at"])
            self.assertEqual(
                c.execute(
                    "SELECT cost,sheet_managed FROM wb_orders WHERE store_id=?", (self.a,)
                ).fetchone()[:],
                ("22", 1),
            )
        self.assertTrue(discount_daily.rule(shared.store(self.b))["enabled"])
        self.assertTrue(customer_schedule.config(shared.store(self.b))["types"]["question"]["enabled"])
        self.assertEqual(
            workflow.bridge("session", self.other_session, {"shopId": self.b})["shopId"], self.b
        )

    def test_removed_store_is_excluded_from_background_and_remote_requests(self):
        self.remove_a()
        with patch.object(shared.urllib.request, "build_opener") as transport:
            with self.assertRaises((ValueError, PermissionError)):
                shared.wb(self.store_a, "prices", "/api/v2/upload/task", "POST", {"data": []})
            transport.assert_not_called()
        with patch.object(orders_feishu, "SheetClient") as feishu:
            self.assertEqual(orders_sync.sync_feishu(store_id=self.a)["exported"], 0)
            self.assertEqual(orders_sync.poll_costs([self.a])["costs_read"], 0)
            feishu.assert_not_called()
        with patch.object(orders_sync, "_collect") as collect:
            self.assertEqual(orders_sync.warm_orders([self.a])["stores"], 0)
            collect.assert_not_called()
        with self.assertRaises(PermissionError):
            workflow.bridge("session", self.old_session, {"shopId": self.a})

    def test_feishu_export_discards_rows_after_reconnection_mid_sync(self):
        def reconnect_during_read():
            self.remove_a()
            shared.save_store("甲店新连接", fixture_token("A", signature="rotated"))
            return {}, 1, set()

        with patch.object(orders_feishu, "SheetClient"), patch.object(orders_feishu, "BusinessSheet") as sheet:
            sheet.return_value.table.side_effect = reconnect_during_read
            result = orders_sync.sync_feishu(store_id=self.a)
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["exported"], 0)
            sheet.return_value.put.assert_not_called()
            sheet.return_value.write_image.assert_not_called()

    def test_restart_and_reconnection_preserve_business_history_and_pause_rules(self):
        old_version = self.store_a["connection_version"]
        self.remove_a()
        app.initialize()
        self.assertEqual([s["id"] for s in shared.stores()], [self.b])
        new_token = fixture_token("A", signature="rotated")
        with patch.object(shared, "check_store", return_value="测试甲"):
            restored = app.post_api("stores/add", {"name": "重新接入甲店", "token": new_token})
        self.assertEqual(restored["id"], self.a)
        store = shared.store(self.a)
        self.assertEqual(store["token"], new_token)
        self.assertNotEqual(store["connection_version"], old_version)
        with self.assertRaises(ValueError):
            app.post_api("stores/remove", {"store": self.a, "confirmation": self.a, "version": old_version})
        self.assertEqual({s["id"] for s in shared.stores()}, {self.a, self.b})
        self.assertFalse(discount_daily.rule(store)["enabled"])
        self.assertTrue(all(not x["enabled"] for x in customer_schedule.config(store)["types"].values()))
        self.assertEqual(wb_ops.cases(store)[0]["case_no"], "CASE-1")
        self.assertEqual(app.get_api("orders", {"store": self.a})["items"][0]["cost"], "22")
        with self.assertRaises(PermissionError):
            workflow.bridge("session", self.old_session, {"shopId": self.a})
        with patch.object(shared.urllib.request, "build_opener") as transport:
            with self.assertRaises((ValueError, PermissionError)):
                shared.wb(self.store_a, "prices", "/api/v2/upload/task", "POST", {"data": []})
            transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()
