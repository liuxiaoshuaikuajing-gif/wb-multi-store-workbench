import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import catalog_cache as cache
import shared
import wb_catalog
import wb_ops
from test_catalog import _tok


class PriceSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for p in (
            patch.object(shared, "DATA", Path(temp.name)),
            patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1"}),
            patch.object(shared, "_protect", side_effect=lambda d, decrypt=False: bytes(d)),
        ):
            p.start()
            self.addCleanup(p.stop)
        app.initialize()
        self.store = shared.store(shared.save_store("价格测试", _tok("sync"), checked=True))
        self.writes = []
        self.meta = {}
        self.detail = []
        self.prices = {1: 100, 2: 100}
        self.quarantine = []
        fake = patch.object(wb_ops, "wb", side_effect=self.remote)
        fake.start()
        self.addCleanup(fake.stop)

    def remote(self, store, area, path, method="GET", body=None, **kwargs):
        self.assertEqual(area, "prices")
        if path == "/api/v2/upload/task":
            self.writes.append(body)
            return {"data": {"id": 112, "alreadyExists": False}}
        if path.startswith(("/api/v2/history/tasks?", "/api/v2/buffer/tasks?")):
            return {"data": self.meta}
        if path.startswith("/api/v2/history/goods/task?"):
            return {"data": {"uploadID": 112, "historyGoods": self.detail}}
        if path.startswith("/api/v2/quarantine/goods?"):
            return {"data": {"quarantineGoods": self.quarantine}}
        if path == "/api/v2/list/goods/filter":
            return {
                "data": {
                    "listGoods": [
                        {
                            "nmID": nm,
                            "discount": 0,
                            "currencyIsoCode4217": "CNY",
                            "sizes": [
                                {"sizeID": nm, "price": self.prices[nm], "discountedPrice": self.prices[nm]}
                            ],
                        }
                        for nm in body["nmList"]
                        if nm in self.prices
                    ]
                }
            }
        self.fail(path)

    def submit(self, ids=(1,)):
        return wb_catalog.batch_update_prices(self.store, [{"nmId": nm, "price": 80} for nm in ids])

    def check(self, reply):
        import catalog_price_sync as sync

        sync.recheck(self.store, reply["priceRef"])
        with closing(shared.db()) as db:
            return sync.result(db, reply["priceRef"])

    def test_acceptance_then_processed_still_old_then_confirmed_without_replay(self):
        first = self.submit()
        self.assertEqual(first["jobState"], "待核实")
        self.meta = {"uploadID": 112, "status": 3, "overAllGoodsNumber": 1, "successGoodsNumber": 1}
        still = self.check(first)
        self.assertEqual(still["jobState"], "待核实")
        self.assertEqual(cache.get(self.store["id"], "price", [1])[1][0]["price"], 100)
        self.prices[1] = 80
        self.assertEqual(self.check(first)["jobState"], "完成")
        self.assertEqual(cache.get(self.store["id"], "price", [1])[1][0]["price"], 80)
        self.assertEqual(len(self.writes), 1)

    def test_first_followup_is_fast_and_no_duplicate_page_read_is_queued(self):
        result = self.submit()
        with closing(shared.db()) as db:
            age = db.execute("SELECT due-created FROM catalog_price_batches WHERE ref=?",
                             (result["priceRef"],)).fetchone()[0]
        self.assertTrue(5 <= age <= 10)
        self.assertFalse(cache.get(self.store["id"], "retryPrice", [1]))
        self.assertEqual(result["jobState"], "待核实")

    def test_different_target_checks_prior_upload_before_short_circuiting(self):
        self.submit()
        with self.assertRaisesRegex(ValueError, "前一调价"):
            wb_catalog.batch_update_prices(self.store,[{"nmId":1,"price":75}])
        self.assertEqual(len(self.writes),1)
        self.meta = {"uploadID":112,"status":3,"overAllGoodsNumber":1,"successGoodsNumber":1}
        self.prices[1] = 80
        wb_catalog.batch_update_prices(self.store,[{"nmId":1,"price":75}])
        self.assertEqual(len(self.writes),2)
        self.assertEqual(self.writes[1]["data"][0]["price"],75)

    def test_quarantine_and_partial_receipt_recover_only_after_release(self):
        self.meta = {"uploadID": 112, "status": 5, "overAllGoodsNumber": 2, "successGoodsNumber": 1}
        self.detail = [
            {"nmID": 1, "status": 3, "errorText": "Item moved to Price Quarantine"},
            {"nmID": 2, "status": 2, "errorText": ""},
        ]
        self.quarantine = [
            {"nmID": 1, "oldPrice": 100, "newPrice": 80, "newDiscount": 0, "currencyIsoCode4217": "CNY"}
        ]
        first = self.submit((1, 2))
        self.prices[2] = 80
        actual = self.check(first)
        self.assertEqual(actual["counts"]["quarantine"], 1)
        self.assertIn("Карантин", actual["detail"])
        self.assertEqual(actual["counts"]["applied"], 1)
        self.quarantine = []
        self.prices[1] = 80
        self.assertEqual(self.check(first)["jobState"], "完成")
        self.assertEqual(len(self.writes), 1)

    def test_cancel_and_every_item_rejected_are_terminal_without_false_success(self):
        self.meta = {"uploadID": 112, "status": 4, "overAllGoodsNumber": 1, "successGoodsNumber": 0}
        self.assertEqual(self.check(self.submit())["jobState"], "失败")
        self.meta = dict(self.meta, status=6)
        self.detail = [{"nmID": 1, "status": 3, "errorText": "Incorrect currency"}]
        self.assertEqual(self.check(self.submit())["jobState"], "失败")

    def test_same_target_links_jobs_and_reconnect_cannot_resolve_old_snapshot(self):
        import catalog_price_sync as sync

        first = self.submit()
        second = self.submit()
        self.assertEqual(first["priceRef"], second["priceRef"])
        self.assertEqual(len(self.writes), 1)
        with closing(shared.db()) as db, db:
            for jid in (101, 102):
                db.execute("INSERT INTO jobs(id,state,created) VALUES(?,'待核实',1)", (jid,))
                sync.bind_job(db, first["priceRef"], jid)
            db.execute(
                "UPDATE stores SET connection_version=connection_version+1 WHERE id=?", (self.store["id"],)
            )
        self.meta = {"uploadID": 112, "status": 3, "overAllGoodsNumber": 1, "successGoodsNumber": 1}
        self.prices[1] = 80
        sync.tick()
        with closing(shared.db()) as db:
            self.assertEqual(sync.result(db, first["priceRef"])["jobState"], "待复核")
            self.assertEqual(
                [r[0] for r in db.execute("SELECT state FROM jobs ORDER BY id")], ["待复核", "待复核"]
            )

    def test_can_correct_a_quarantined_price_to_current_price_and_keep_distinct_history(self):
        import catalog_price_sync as sync

        self.meta = {"uploadID": 112, "status": 6, "overAllGoodsNumber": 1, "successGoodsNumber": 0}
        self.detail = [{"nmID": 1, "status": 3, "errorText": "Price Quarantine"}]
        self.quarantine = [
            {"nmID": 1, "oldPrice": 100, "newPrice": 80, "newDiscount": 0, "currencyIsoCode4217": "CNY"}
        ]
        old = self.submit()
        self.assertEqual(old["jobState"], "价格隔离")
        self.meta = {}
        corrected = wb_catalog.batch_update_prices(self.store, [{"nmId": 1, "price": 100}])
        self.assertNotEqual(corrected["priceRef"], old["priceRef"])
        self.assertEqual(len(self.writes), 2)
        with closing(shared.db()) as db:
            previous = sync.result(db, old["priceRef"])
            self.assertEqual(previous["counts"]["unverified"], 1)
            self.assertIn("新", previous["detail"])

    def test_unknown_upload_preserves_pending_status_and_never_posts_twice(self):
        original = self.remote

        def delayed(store, area, path, **kwargs):
            if path == "/api/v2/upload/task":
                self.writes.append(kwargs["body"])
                raise shared.WBError("连接超时")
            return original(store, area, path, **kwargs)

        with patch.object(wb_ops, "wb", side_effect=delayed):
            reply = self.submit()
            self.assertEqual(reply["jobState"], "待核实")
            self.assertEqual(reply["submitted"], 0)
            self.prices[1] = 80
            self.assertEqual(self.check(reply)["jobState"], "完成")
        self.assertEqual(len(self.writes), 1)

    def test_unknown_discount_mixed_sizes_and_changed_preview_reject_submission(self):
        products = [
            {
                "nmID": 1,
                "vendorCode": "test",
                "discount": None,
                "currencyIsoCode4217": "CNY",
                "sizes": [{"price": 100}],
            }
        ]
        with patch.object(wb_catalog, "_fetch_all_goods", return_value=products):
            preview = wb_catalog.batch_update_store_prices(self.store, "fixed", 120, preview_only=True)
            self.assertIsNone(preview["preview"][0]["estimatedNet"])
            self.assertEqual(preview["preview"][0]["currency"], "CNY")
            with self.assertRaisesRegex(ValueError, "折扣"):
                wb_catalog.batch_update_store_prices(self.store, "keep", None, "delta", 1)
            products[0]["sizes"].append({"price": 110})
            with self.assertRaisesRegex(ValueError, "重新试算"):
                wb_catalog.batch_update_store_prices(
                    self.store, "fixed", 120, preview_key=preview["previewKey"]
                )
            with self.assertRaisesRegex(ValueError, "规格"):
                wb_catalog.batch_update_store_prices(self.store, "pct", 10)
        self.assertEqual(self.writes, [])

    def test_lagging_net_or_missing_size_price_cannot_confirm_even_if_base_matches(self):
        reply = self.submit()
        self.meta = {"uploadID": 112, "status": 3, "overAllGoodsNumber": 1, "successGoodsNumber": 1}
        self.prices[1] = 80
        sizes = [{"sizeID": 1, "price": 80, "discountedPrice": 98}]
        original = self.remote

        def delayed(store, area, path, **kwargs):
            if path == "/api/v2/list/goods/filter":
                return {
                    "data": {
                        "listGoods": [
                            {"nmID": 1, "discount": 0, "currencyIsoCode4217": "CNY", "sizes": sizes}
                        ]
                    }
                }
            return original(store, area, path, **kwargs)

        with patch.object(wb_ops, "wb", side_effect=delayed):
            self.assertEqual(self.check(reply)["jobState"], "待核实")
            self.assertEqual(self.submit()["priceRef"], reply["priceRef"])
            sizes[0]["discountedPrice"] = 80
            sizes.append({"sizeID": 2})
            self.assertEqual(self.check(reply)["jobState"], "待核实")
            sizes[1]["price"] = 80
            self.assertEqual(self.check(reply)["jobState"], "完成")
        self.assertEqual(len(self.writes), 1)
