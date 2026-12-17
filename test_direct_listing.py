"""Native listing tests use a temporary database and a simulated WB store."""

from contextlib import closing
from datetime import datetime, timezone
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import shared
import catalog_cache
import orders_sync
import wb_ops
import workflow
import direct_listing as direct


class DirectListingTests(unittest.TestCase):
    def test_exchange_rate_uses_published_date_nominal_and_daily_cache(self):
        xml = b'<ValCurs Date="12.12.2026"><Valute><CharCode>CNY</CharCode><Nominal>10</Nominal><Value>105,23</Value></Valute></ValCurs>'
        day = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc).timestamp()
        # Authorization is also validated for read-only rate requests.
        with patch.object(direct.time, "time", return_value=day), patch.object(
            direct, "build_opener"
        ) as opener:
            opener.return_value.open.return_value = io.BytesIO(xml)
            data = direct.exchange_rate()
            self.assertAlmostEqual(data["rate"], 10.523)
            self.assertEqual(
                (data["date"], data["source"], data["stale"]), ("2026-12-12", "俄罗斯央行", True)
            )
            self.assertIn(data["date"], data["note"])
            self.assertTrue(direct.exchange_rate()["cached"])
            self.assertEqual(opener.return_value.open.call_count, 1)
            self.assertEqual(opener.return_value.open.call_args.args[0].full_url, direct.CBR_FEED)
        with patch.object(direct.time, "time", return_value=day + 86400), patch.object(
            direct, "_cbr_quote", side_effect=OSError()
        ):
            fallback = direct.exchange_rate()
            self.assertTrue(fallback["cached"] and fallback["stale"])
            self.assertIn("缓存", fallback["note"])
            self.assertEqual(fallback["date"], data["date"])

    def test_rate_unavailable_without_cache_has_no_default_and_other_shop_cannot_request(self):
        with patch.object(direct, "_cbr_quote", side_effect=OSError()):
            with self.assertRaisesRegex(ValueError, "无法取得俄罗斯央行"):
                workflow.bridge("exchange-rate", self.session, {"shopId": "a"})
            with self.assertRaises(PermissionError):
                workflow.bridge("exchange-rate", self.session, {"shopId": "b"})

    def test_unconfirmed_media_with_only_matching_count_cannot_release_stock(self):
        self.publish()
        self.advance(2)
        call = self.wb

        def lost_reply(store, area, path, **kw):
            if path == "/content/v3/media/save":
                self.card["photos"] = [
                    {"big": "https://wb.example/foreign1"},
                    {"big": "https://wb.example/foreign2"},
                ]
                raise shared.WBError("response lost")
            return call(store, area, path, **kw)

        with patch.object(wb_ops, "wb", side_effect=lost_reply):
            self.advance(3)
        self.assertEqual(self.stage(), "待复核")
        self.assertFalse(any(key == "stock" for key, _ in self.writes))

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.patch(shared, "DATA", Path(folder.name))
        shared.init()
        orders_sync.init_db()
        catalog_cache.init()
        workflow.init()
        wb_ops.init_ops()
        with closing(shared.db()) as c, c:
            c.execute(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                         VALUES('a','店铺',X'',0,0,26,?,0)""",
                (int(time.time()) + 10000,),
            )
        self.store = shared.stores()[0]
        self.patch(shared, "store", lambda sid: self.store)
        self.session = workflow.launch(self.store, direct=True)["launchToken"]
        self.goods = {
            "offer_id": "PRODUCT-1",
            "currency_code": "CNY",
            "primary_image": "https://img.example/p1.jpg",
            "images": ["https://img.example/p2.jpg"],
            "sizes_table": [{"techSize": "S", "price": 110}, {"techSize": "M", "price": 220}],
            "formData": {
                "subject_id": [9, 18],
                "name": "Название",
                "description": "Описание",
                "length": 3.5,
                "width": 4,
                "height": 8,
                "weightBrutto": "0.12",
            },
            "options": [{"name": "Цвет", "value": "красный"}],
        }
        self.card = None
        self.price = None
        self.stocks = {10: 0, 11: 0}
        self.writes = []
        self.create_error = None
        self.stock_error = None
        self.draft_pages = [{"items": [], "cursor": {}}]
        self.patch(wb_ops, "wb", self.wb)

    def patch(self, obj, name, replacement):
        p = patch.object(obj, name, replacement)
        p.start()
        self.addCleanup(p.stop)

    def wb(self, store, area, path, method="GET", body=None, **kw):
        if path == "/api/v3/warehouses":
            return [
                {"id": 11, "name": "FBS", "deliveryType": 1},
                {"id": 33, "name": "DBS", "deliveryType": 3},
            ]
        if path == "/content/v2/get/cards/list":
            return {"cards": [self.card] if self.card else []}
        if path == "/content/v2/get/cards/trash":
            return {"cards": []}
        if path.startswith("/content/v2/object/charcs/18"):
            return {"data": [{"charcID": 17, "name": "Цвет", "charcType": 1, "maxCount": 5}]}
        if path == "/content/v2/barcodes":
            return {"data": ["2100000000001", "2100000000002"]}
        if path == "/content/v2/cards/upload":
            self.writes.append(("create", body))
            if self.create_error:
                raise self.create_error
            v = body[0]["variants"][0]
            self.card = {
                "nmID": 123,
                "vendorCode": v["vendorCode"],
                "sizes": [dict(x, chrtID=10 + i) for i, x in enumerate(v["sizes"])],
                "photos": [],
            }
            return {"error": False}
        if path == "/content/v2/cards/error/list":
            return {"data": self.draft_pages[int("batchUUID" in body["cursor"])]}
        if path == "/content/v3/media/save":
            self.writes.append(("media", body))
            self.card["photos"] = [{"big": u} for u in body["data"]]
            return {"error": False}
        if path.startswith("/api/v2/list/goods/filter"):
            return {"data": {"listGoods": [self.price] if self.price else []}}
        if path == "/api/v3/stocks/11":
            if method == "PUT":
                self.writes.append(("stock", body))
                self.stocks = {s["chrtId"]: s["amount"] for s in body["stocks"]}
                if self.stock_error:
                    raise self.stock_error
            return {"stocks": [{"chrtId": k, "amount": v} for k, v in self.stocks.items()]}
        self.fail(path)

    def publish(self):
        return workflow.bridge(
            "publish", self.session, {"shopId": "a", "goods": self.goods, "warehouseId": 11, "stock": 8}
        )

    def advance(self, rounds=1):
        for _ in range(rounds):
            with closing(shared.db()) as c, c:
                c.execute("UPDATE direct_listings SET due=0 WHERE due IS NOT NULL")
            direct.run_one()

    def stage(self):
        with closing(shared.db()) as c:
            return c.execute("SELECT stage FROM listings").fetchone()[0]

    def test_batch_preserves_order_and_verifies_all_sizes_before_stock(self):
        self.assertEqual(workflow.bridge("session", self.session, {"shopId": "a"})["route"], "wb-direct")
        self.assertEqual(len(workflow.bridge("warehouses", self.session, {"shopId": "a"})["warehouses"]), 1)
        self.assertEqual(self.publish()["kind"], "accepted")
        self.assertEqual(self.publish()["kind"], "skip")
        self.price = {
            "nmID": 123,
            "currencyIsoCode4217": "CNY",
            "sizes": [{"sizeID": 10, "price": 110}, {"sizeID": 11, "price": 999}],
        }
        self.advance(8)
        self.assertEqual([w[0] for w in self.writes], ["create", "media"])
        variant = self.writes[0][1][0]["variants"][0]
        self.assertEqual(variant["dimensions"]["length"], 4)
        self.assertEqual(variant["characteristics"], [{"id": 17, "value": ["красный"]}])
        self.assertEqual(self.writes[1][1]["data"], [self.goods["primary_image"]] + self.goods["images"])
        self.price["sizes"][1]["price"] = 220
        with closing(shared.db()) as c, c:
            c.execute("UPDATE direct_listings SET quote_at=0")
        self.advance(5)
        self.assertEqual(self.stocks, {10: 8, 11: 8})
        self.assertEqual(self.stage(), "上架完成")

    def test_ambiguous_creation_never_resends_or_adopts_a_collision(self):
        self.create_error = shared.WBError("连接超时")
        self.publish()
        self.advance(2)
        workflow.init()
        self.advance(2)
        self.card = {"vendorCode": "PRODUCT-1", "nmID": 99, "sizes": [{"chrtID": 42, "skus": ["foreign"]}]}
        self.advance(2)
        self.assertEqual([x[0] for x in self.writes], ["create"])
        self.assertEqual(self.stage(), "待复核")

    def test_denies_legacy_actions_and_foreign_shop(self):
        with self.assertRaises(ValueError):
            workflow.bridge("bind", self.session, {"shopId": "a", "clientId": "else"})
        with self.assertRaises(PermissionError):
            workflow.bridge("publish", self.session, {"shopId": "b"})
        self.goods["currency_code"] = "RUB"
        with self.assertRaises(ValueError):
            self.publish()

    def test_old_receipt_can_cross_upgrade_only_for_its_original_store_and_attempt(self):
        old = workflow.launch(self.store)["launchToken"]
        data = {"shopId": "a", "clientId": "old", "vendorCode": "older-vendor"}
        workflow.bridge("bind", old, data)
        data["attemptId"] = workflow.bridge("reserve", old, data)["attemptId"]
        self.assertTrue(workflow.bridge("legacyReceipt", self.session, data)["matched"])
        self.assertFalse(
            workflow.bridge("legacyReceipt", self.session, dict(data, attemptId="b" * 24))["matched"]
        )
        workflow.bridge("result", self.session, dict(data, status="accepted"))
        with closing(shared.db()) as c:
            self.assertEqual(c.execute("SELECT stage FROM listings").fetchone()[0], "上架已受理")

    def verified_price(self):
        self.price = {
            "nmID": 123,
            "currencyIsoCode4217": "CNY",
            "sizes": [{"sizeID": 10, "price": 110}, {"sizeID": 11, "price": 220}],
        }

    def test_stock_timeout_never_refills_a_sold_unit(self):
        self.verified_price()
        self.stock_error = shared.WBError("lost response")
        self.publish()
        self.advance(6)
        self.assertEqual(self.writes[-1][0], "stock")
        self.stocks[10] -= 1
        workflow.init()
        self.advance(3)
        self.assertEqual(sum(k == "stock" for k, _ in self.writes), 1)
        self.assertEqual(self.stage(), "核验仓库库存")

    def empty_stock_pending(self):
        self.stocks = {}
        self.verified_price()
        self.publish()
        self.advance(6)
        with closing(shared.db()) as c, c:
            row = c.execute("SELECT phase,empty_at FROM direct_listings").fetchone()
            self.assertEqual(row["phase"], "stock")
            self.assertGreater(row["empty_at"], 0)
            c.execute("UPDATE direct_listings SET empty_at=empty_at-?", (direct.EMPTY_RECHECK,))
        self.assertNotIn("stock", [k for k, _ in self.writes])

    def test_new_card_initializes_empty_warehouse_once_without_repeating_prices(self):
        self.empty_stock_pending()
        with patch.object(
            direct.wb_catalog, "_price_request", side_effect=AssertionError("duplicate price request")
        ):
            self.advance(3)
        self.assertEqual(self.stocks, {10: 8, 11: 8})
        self.assertEqual(self.stage(), "上架完成")
        self.assertEqual(sum(k == "stock" for k, _ in self.writes), 1)
        cards, _, total = catalog_cache.page("a", False, "PRODUCT-1", 10, 0)
        self.assertEqual((total, cards[0]["nmID"]), (1, 123))
        saved = catalog_cache.get("a", "stock:11", [10, 11])
        self.assertEqual({k: v[0] for k, v in saved.items()}, self.stocks)
        self.assertEqual(catalog_cache.get("a", "stock:33", [10, 11]), {})

    def test_empty_warehouse_never_replenishes_a_previously_sold_card(self):
        self.empty_stock_pending()
        with closing(shared.db()) as c, c:
            c.execute("""INSERT INTO wb_orders(store_id,store_name,order_id,created_at,nm_id,warehouse_id)
                VALUES('a','a','sold','2026-12-14','123','11')""")
        self.advance(2)
        self.assertEqual(self.stage(), "待复核")
        self.assertNotIn("stock", [k for k, _ in self.writes])

    def test_malformed_stock_response_is_never_an_empty_shelf(self):
        self.empty_stock_pending()
        self.stocks = {883: 4}
        self.advance(2)
        self.assertNotIn("stock", [k for k, _ in self.writes])
        with closing(shared.db()) as c:
            self.assertIn("不符", c.execute("SELECT detail FROM listings").fetchone()[0])

    def test_media_still_syncing_is_read_again_without_uploading_or_losing_stock(self):
        self.verified_price()
        self.publish()
        self.advance(5)
        expected = self.card["photos"][:]
        self.card["photos"] = []
        self.advance()
        self.assertEqual(self.stage(), "准备初始化库存")
        self.assertNotIn("stock", [k for k, _ in self.writes])
        self.card["photos"] = expected
        self.advance(3)
        self.assertEqual(self.stage(), "上架完成")
        self.assertEqual(sum(k == "media" for k, _ in self.writes), 1)

    def test_only_proven_whole_rejection_can_retry_stock(self):
        partial = shared.WBError("partial", 409)
        partial.wb_errors = ({"code": "NotFound", "chrtIds": (10,)},)
        request = [{"chrtId": 10, "amount": 8}, {"chrtId": 11, "amount": 8}]
        self.assertFalse(direct._stock_not_accepted(partial, request))
        partial.wb_errors = ({"code": "NotFound", "chrtIds": (10, 11)},)
        self.assertTrue(direct._stock_not_accepted(partial, request))
        self.assertFalse(direct._stock_not_accepted(shared.WBError("timeout"), request))
        self.assertTrue(direct._stock_not_accepted(shared.WBError("not found", 404), request))

    def test_migration_only_resumes_prewrite_stock_and_verified_media(self):
        original = self.publish()["listingId"]
        self.goods["offer_id"] = "still-ambiguous"
        ambiguous = self.publish()["listingId"]
        self.goods["offer_id"] = "media-later"
        media = self.publish()["listingId"]
        self.goods["offer_id"] = "other-review"
        other = self.publish()["listingId"]
        with closing(shared.db()) as c, c:
            c.execute("DELETE FROM direct_listing_migrations")
            c.execute("UPDATE direct_listings SET phase='review',due=NULL,media_ack=1")
            c.execute("UPDATE direct_listings SET phase='stock' WHERE id=?", (original,))
            c.execute("UPDATE direct_listings SET phase='read_stock' WHERE id=?", (ambiguous,))
            c.execute("UPDATE listings SET stage='待复核'")
            c.execute(
                "UPDATE listings SET detail='初始化库存前商品媒体已变更，已停止写入。' WHERE id=?", (media,)
            )
            c.execute(
                "UPDATE listings SET detail='WB 尚未返回所选仓库的完整规格库存，等待再次回读。' WHERE id=?",
                (original,),
            )
        workflow.init()
        with closing(shared.db()) as c:
            rows = {r[0]: tuple(r[1:]) for r in c.execute("SELECT id,phase,due FROM direct_listings")}
            self.assertEqual(rows[original][0], "stock")
            self.assertIsNotNone(rows[original][1])
            self.assertEqual(rows[media][0], "read_media")
            self.assertIsNotNone(rows[media][1])
            self.assertEqual(rows[ambiguous], ("read_stock", None))
            self.assertEqual(rows[other], ("review", None))

    def test_store_fairness_and_price_limits_do_not_block_independent_work(self):
        def seed(store, phase, vendor):
            with closing(shared.db()) as c, c:
                lid = c.execute(
                    """INSERT INTO listings(store_id,vendor,created,updated,stage) VALUES(?,?,0,0,?)""",
                    (store, vendor, phase),
                ).lastrowid
                c.execute(
                    "INSERT INTO direct_listings(id,revision,intent,phase,due,step_at) VALUES(?,1,'{}',?,0,0)",
                    (lid, phase),
                )

        seed("a", "price", "limited")
        seed("a", "prepare", "first")
        seed("a", "prepare", "second")
        seed("b", "prepare", "other shop")
        direct._cooldown("a", "prices", 1000)
        seen = []

        def finish(job):
            seen.append((job["store_id"], job["phase"]))
            direct._save(job, "done", "done", None)

        with patch.object(direct, "_step", side_effect=finish):
            for _ in range(4):
                direct.run_one()
        self.assertEqual(seen, [("a", "prepare"), ("b", "prepare"), ("a", "prepare")])

    def test_missing_stock_read_blocks_write_and_an_active_claim_takes_priority(self):
        import rights_auto

        rights_auto.init()
        self.verified_price()
        self.stocks.pop(11)
        self.publish()
        self.advance(6)
        self.assertNotIn("stock", [k for k, _ in self.writes])
        self.stocks[11] = 0
        with closing(shared.db()) as c, c:
            c.execute(
                "INSERT INTO rights_claims(store_id,claim,phase,supplier,owner) VALUES('a','case','checking','12',0)"
            )
            c.execute("INSERT INTO rights_items(store_id,claim,nm) VALUES('a','case',123)")
        self.advance()
        self.assertNotIn("stock", [k for k, _ in self.writes])
        self.assertEqual(self.stage(), "待复核")

    def test_rate_limited_create_respects_retry_after_and_known_rejection_can_be_corrected(self):
        self.create_error = shared.WBError("slow down", 429, 121)
        initial = self.publish()
        self.advance()
        self.assertFalse(direct.run_one())
        with closing(shared.db()) as c, c:
            self.assertGreaterEqual(
                c.execute("SELECT retry_at FROM direct_listing_backoff WHERE bucket='create'").fetchone()[0],
                int(time.time()) + 120,
            )
            c.execute("DELETE FROM direct_listing_backoff")
            c.execute("UPDATE direct_listing_limits SET next_create=0,retry_at=0")
        self.create_error = shared.WBError("WB invalid title", business=True)
        self.advance()
        self.assertEqual(self.stage(), "建卡失败")
        self.goods["formData"]["name"] = "Новое название"
        retry = self.publish()
        self.assertEqual((retry["kind"], retry["listingId"]), ("accepted", initial["listingId"]))

    def test_failed_drafts_paged_by_exact_vendor_and_timestamp(self):
        self.create_error = shared.WBError("lost response")
        self.draft_pages = [
            {
                "items": [{"updatedAt": "2090-01-01T12:00:00.000123456Z", "errors": {"OTHER": ["wrong"]}}],
                "cursor": {"next": True, "updatedAt": "2090-01-01T12:00:00Z", "batchUUID": "secondary"},
            },
            {
                "items": [
                    {"updatedAt": "2089-01-01T12:00:00Z", "errors": {"PRODUCT-1": ["invalid WB data"]}}
                ],
                "cursor": {"next": False},
            },
        ]
        self.publish()
        self.advance(2)
        self.assertEqual(self.stage(), "建卡失败")
        self.assertEqual([k for k, _ in self.writes], ["create"])

    def test_existing_wb_card_is_skipped_and_store_reconnect_stops_work(self):
        self.card = {"nmID": 85, "vendorCode": "PRODUCT-1"}
        self.publish()
        self.advance(2)
        self.assertEqual(self.stage(), "同货号已跳过")
        self.assertFalse(self.writes)
        self.goods["offer_id"] = "NEW"
        self.publish()
        self.store = dict(self.store, connection_version=2)
        self.advance()
        with closing(shared.db()) as c:
            stage = c.execute("SELECT stage FROM listings WHERE vendor='NEW'").fetchone()[0]
        self.assertEqual(stage, "待复核")
