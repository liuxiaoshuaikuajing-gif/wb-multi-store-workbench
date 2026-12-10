"""Offline regressions for order pagination, currency matching and Feishu ownership."""

import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import orders_feishu as sheets
import orders_sync as jobs
import shared


class FakeSheet:
    def __init__(self):
        self.cells = {}
        self.image_count = 0
        self.tab = None
        self.fail_write = False
        self.endpoint_calls = []
        self.row_styles = {}
        self.condition_formats = {}

    @staticmethod
    def ref(value):
        c, r = re.fullmatch(r"([A-Z]+)(\d+)", value).groups()
        n = 0
        for letter in c:
            n = n * 26 + ord(letter) - 64
        return n - 1, int(r)

    def resolve(self, url):
        return "TESTBOOK"

    def request(self, path, method="GET", body=None):
        self.endpoint_calls.append(path)
        if path.endswith("/sheets/query"):
            tabs = [{"sheet_id": "ORIGINAL", "title": "既有业务"}]
            if self.tab:
                tabs.append(
                    {
                        "sheet_id": self.tab,
                        "title": sheets.TITLE,
                        "grid_properties": {"column_count": 18, "row_count": 30},
                    }
                )
            return {"data": {"sheets": tabs}}
        if path.endswith("/sheets_batch_update"):
            if self.tab is not None:
                raise AssertionError("duplicated worksheet")
            self.tab = "TARGET"
            return {}
        if path.endswith("/values_batch_update"):
            for entry in body["valueRanges"]:
                key, span = entry["range"].split("!")
                assert key == "TARGET"
                col, row = self.ref(span.split(":")[0])
                for i, value in enumerate(entry["values"][0]):
                    if value is not None:
                        self.cells[(col + i, row)] = value
            if self.fail_write:
                self.fail_write = False
                raise ValueError("模拟写入成功但返回超时")
            return {"data": {}}
        if "/values/" in path:
            key, span = unquote(urlsplit(path).path).split("/values/")[1].split("!")
            assert key == "TARGET"
            start, end = map(self.ref, span.split(":"))
            return {
                "data": {
                    "valueRange": {
                        "values": [
                            [self.cells.get((c, r)) for c in range(start[0], end[0] + 1)]
                            for r in range(start[1], end[1] + 1)
                        ]
                    }
                }
            }
        if path.endswith("/values_image"):
            assert body["range"].startswith("TARGET!")
            assert isinstance(body["image"], list) and bytes(body["image"]) == b"PNG"
            cell = body["range"].split("!")[1].split(":")[0]
            self.cells[self.ref(cell)] = [{"type": "embed-image", "fileToken": "mock-file"}]
            self.image_count += 1
            return {"data": {}}
        if path.endswith("/styles_batch_update"):
            for entry in body["data"]:
                color = entry["style"].get("backColor")
                for rng in entry["ranges"]:
                    self.row_styles[rng] = color
            return {"data": {}}
        if "/condition_formats?" in path:
            return {"data": {"sheet_condition_formats": list(self.condition_formats.values())}}
        if path.endswith("/condition_formats/batch_create"):
            resps = []
            for entry in body["sheet_condition_formats"]:
                cf_id = f"CF{len(self.condition_formats) + 1}"
                self.condition_formats[cf_id] = {
                    "sheet_id": entry["sheet_id"],
                    "condition_format": {**entry["condition_format"], "cf_id": cf_id},
                }
                resps.append({"sheet_id": entry["sheet_id"], "cf_id": cf_id, "res_code": 0})
            return {"data": {"responses": resps}}
        if path.endswith("/condition_formats/batch_delete"):
            for item in body["sheet_cf_ids"]:
                self.condition_formats.pop(item["cf_id"], None)
            return {"data": {}}
        raise AssertionError("unexpected endpoint")


class OrderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (patch.object(shared, "DATA", Path(tmp.name)), patch.object(jobs, "_pace")):
            patcher.start()
            self.addCleanup(patcher.stop)
        shared.init()
        shared.set_setting("feishu_url", "https://test.feishu.cn/wiki/TESTBOOK")
        jobs.init_db()
        with sheets._CF_LOCK:
            sheets._CF_ENSURED.clear()
        self.store = {"id": "A", "name": "一号店", "sandbox": False}
        self.stamp = datetime.now(timezone.utc).isoformat()
        self.item = {
            "id": 112,
            "nmId": 333,
            "chrtId": 777,
            "rid": "F-1",
            "createdAt": self.stamp,
            "article": "A-1",
            "convertedPrice": 2601,
            "convertedCurrencyCode": 156,
        }
        self.fbs_calls = []
        self.feed_calls = []
        self.fail_next = False
        self.currency = "CNY"
        self.feed_rid = "F-1"
        self.b2b = False
        self.order_statuses = {}

    def fake_wb(self, store, area, path, method="GET", body=None):
        if area == "marketplace":
            if path == "/api/v3/warehouses":
                return [{"id": 1855253, "name": "合肥DPX130"}]
            if path == "/api/v3/orders/status" and method == "POST":
                return {
                    "orders": [
                        {
                            "id": oid,
                            **self.order_statuses.get(
                                str(oid), {"supplierStatus": "confirm", "wbStatus": "waiting"}
                            ),
                        }
                        for oid in (body or {}).get("orders", [])
                    ]
                }
            q = parse_qs(urlsplit(path).query)
            self.fbs_calls.append(q)
            if q["next"] == ["0"]:
                return {"orders": [self.item], "next": 112}
            if self.fail_next:
                raise shared.WBError("测试限流", 429, 300)
            return {"orders": [], "next": 112}
        if area == "analytics":
            self.feed_calls.append(body)
            return {
                "data": {
                    "currency": self.currency,
                    "snapshotTime": self.stamp,
                    "orders": [
                        {
                            "srid": self.feed_rid,
                            "nmId": 333,
                            "chrtId": 777,
                            "sellerPrice": 51,
                            "isB2b": self.b2b,
                        }
                    ],
                }
            }
        if area == "content":
            return {
                "cards": (
                    []
                    if path.endswith("/list")
                    else [{"nmID": 333, "photos": [{"big": "https://basket-10.wbbasket.ru/test.png"}]}]
                )
            }
        raise AssertionError("unexpected wb category")

    def pull(self, store=None):
        with patch.object(shared, "wb", side_effect=self.fake_wb):
            return jobs.sync_orders(store or self.store, False)

    def connect_production_stores(self, *store_ids):
        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                   VALUES(?,?,x'01',0,1,0,0,0)""",
                [(sid, sid) for sid in store_ids],
            )

    def test_paged_fbs_exact_match_trash_image_and_reimport(self):
        self.assertEqual(self.pull()["matched"], 1)
        self.assertEqual(len(self.fbs_calls), 2)
        self.assertEqual(self.fbs_calls[0]["next"], ["0"])
        self.assertEqual(self.fbs_calls[1]["next"], ["112"])
        jobs.set_cost("A", "112", "20.40")
        self.pull()
        self.pull(dict(self.store, id="B", name="二号店"))
        a, b = sorted(jobs.list_orders(), key=lambda v: v["store_id"])
        self.assertEqual(
            (a["seller_price"], a["order_amount"], a["cost"], a["warning"]),
            ("51", "26.01", "20.40", "预警"),
        )
        self.assertTrue(a["image_url"].endswith("test.png"))
        self.assertIsNone(b["cost"])
        self.assertEqual(b["order_id"], a["order_id"])
        self.assertLess(int(self.fbs_calls[2]["dateFrom"][0]), int(self.fbs_calls[0]["dateTo"][0]))
        self.assertEqual(jobs.list_orders(status="预警")[0]["order_id"], "112")

    def test_production_warm_finishes_intake_before_enrichment(self):
        second = dict(self.store, id="B")
        sandbox = dict(self.store, id="S", sandbox=True)
        stores = {s["id"]: s for s in (self.store, second, sandbox)}

        def check_order(store, area, path, method="GET", body=None):
            if area != "marketplace":
                with jobs.database() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM order_sync_state").fetchone()[0], 2)
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "stores", return_value=list(stores.values())), patch.object(
            shared, "store", side_effect=stores.get
        ), patch.object(shared, "wb", side_effect=check_order):
            outcome = jobs.warm_orders()
        self.assertEqual(
            (outcome["successful"], outcome["inserted"], outcome["matched"], outcome["errors"]),
            (2, 2, 2, 0),
        )
        self.assertEqual(
            {int(q["dateTo"][0]) - int(q["dateFrom"][0]) for q in self.fbs_calls}, {7 * jobs.DAY}
        )
        self.assertEqual(len(jobs.list_orders("S")), 0)

    def test_no_guessed_price_and_retry_unmatched(self):
        self.currency = "RUB"
        self.assertTrue(self.pull()["errors"])
        jobs.set_cost("A", "112", 20)
        self.assertEqual(jobs.list_orders()[0]["warning"], "待核售价")
        self.currency = "CNY"
        self.feed_rid = "different"
        self.pull()
        self.assertIsNone(jobs.list_orders()[0]["seller_price"])
        self.feed_rid = "F-1"
        self.b2b = True
        self.pull()
        self.assertIsNone(jobs.list_orders()[0]["seller_price"])
        self.b2b = False
        self.pull()
        self.assertEqual(jobs.list_orders()[0]["seller_price"], "51")

    def test_cursor_failure_keeps_checkpoint_and_backs_off(self):
        self.fail_next = True
        result = self.pull()
        self.assertTrue(result["errors"])
        with jobs.database() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM order_sync_state").fetchone()[0], 0)
        attempted = len(self.fbs_calls)
        self.pull()
        self.assertEqual(len(self.fbs_calls), attempted)
        self.fail_next = False
        with jobs.database() as conn:
            conn.execute("UPDATE order_api_backoff SET resume_at=0")
        self.pull()
        self.assertEqual(len(jobs.list_orders()), 1)
        with jobs.database() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM order_sync_state").fetchone()[0], 1)

    def test_price_only_recheck_uses_order_feed_and_records_mismatch(self):
        jobs._intake_page(self.store, [self.item], jobs._result())
        with jobs.database() as conn:
            conn.execute(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                            VALUES('A','A',x'01',0,1,0,0,0)"""
            )

        def only_feed(store, area, path, method="GET", body=None):
            self.assertEqual((area, path), ("analytics", "/api/analytics/v1/order-feed"))
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "store", return_value=self.store), patch.object(
            shared, "wb", side_effect=only_feed
        ):
            self.feed_rid = "NOT-THE-ORDER"
            result = jobs.recheck_prices(["A"])
            self.assertEqual(
                (result["remaining"], sum(result["unmatchedReasons"].values()), result["errors"]), (1, 1, 0)
            )
            self.feed_rid = "F-1"
            self.assertEqual(jobs.recheck_prices([])["matched"], 0)
            self.assertEqual(jobs.recheck_prices(["A"])["matched"], 1)
            self.assertEqual(jobs.list_orders()[0]["seller_price"], "51")

    def test_temporary_network_error_retries_read_without_replacing_cost(self):
        self.pull()
        jobs.set_cost("A", "112", "10.50")
        count = [0]

        def interrupted(store, area, path, method="GET", body=None):
            count[0] += 1
            if count[0] == 1:
                raise shared.WBError("连接 WB 超时或网络不可用，请稍后重试。")
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "wb", side_effect=interrupted), patch.object(jobs.time, "sleep"):
            result = jobs.sync_orders(self.store, False)
        self.assertEqual((result["updated"], result["inserted"], result["errors"]), (1, 0, []))
        self.assertEqual(jobs.list_orders()[0]["cost"], "10.50")

    def test_feishu_repeat_keeps_cost_dedupes_reads_back_and_skips_image(self):
        self.connect_production_stores("A", "B")
        self.pull()
        self.pull(dict(self.store, id="B", name="二号店"))
        fake = FakeSheet()
        # The first row has been reordered by the owner.
        fake.tab = "TARGET"
        titles = [v for _, v in reversed(sheets.FIELDS)]
        for i, title in enumerate(titles):
            fake.cells[(i, 1)] = title
        cost = titles.index("采购成本（元）")
        link_col = titles.index("采购链接")
        spec_col = titles.index("采购规格")
        store_col = titles.index("店铺")
        shared.set_setting("feishu_sheet_id", "TARGET")
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            fake.fail_write = True
            self.assertTrue(jobs.sync_feishu()["errors"])
            self.assertFalse(jobs.sync_feishu()["errors"])
            self.assertEqual(fake.image_count, 2)
            a = next(r for r in (2, 3) if fake.cells[store_col, r] == "一号店")
            fake.cells[cost, a] = 20.4
            fake.cells[link_col, a] = "https://detail.1688.com/offer/1.html"
            fake.cells[spec_col, a] = "黑色-M码"
            self.item["article"] = "A-AMENDED"
            self.pull()
            self.assertFalse(jobs.sync_feishu()["errors"])
            self.assertEqual(fake.cells[titles.index("卖家货号"), a], "A-AMENDED")
            self.assertEqual(fake.cells[cost, a], 20.4)
            self.assertEqual(fake.cells[link_col, a], "https://detail.1688.com/offer/1.html")
            self.assertEqual(fake.cells[spec_col, a], "黑色-M码")
            self.assertEqual(fake.image_count, 2)
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "预警")
            self.assertIsNone(jobs.list_orders("B")[0]["cost"])
            with self.assertRaises(ValueError):
                jobs.set_cost("A", "112", 3)
            fake.cells[cost, a] = "填错了"
            jobs.sync_feishu()
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "待核成本")
            fake.cells.pop((cost, a))
            jobs.sync_feishu()
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "待填成本")
            self.assertEqual([fake.cells[store_col, r] for r in (2, 3)], ["一号店", "二号店"])

    def test_sheet_drops_cached_rows_after_disconnect_or_reconnect(self):
        self.connect_production_stores("A", "B")
        for sid in ("A", "B"):
            jobs._intake_page(dict(self.store, id=sid, name=sid), [self.item], jobs._result())
        fake = FakeSheet()
        read_table = sheets.BusinessSheet.table

        def disconnect_then_read(sheet):
            response = read_table(sheet)
            with jobs.database() as conn:
                conn.execute("UPDATE stores SET removed_at=1,connection_version=connection_version+1 WHERE id='A'")
            return response

        with patch.object(sheets, "SheetClient", return_value=fake):
            with patch.object(sheets.BusinessSheet, "table", disconnect_then_read):
                result = jobs.sync_feishu(store_ids=["A", "B"])
            self.assertEqual((result["exported"], result["errors"]), (1, []))
            cols = {key: index for index, (key, _) in enumerate(sheets.FIELDS)}
            self.assertEqual(fake.cells[cols["store_name"], 2], "B")
            fake.cells[cols["cost"], 2] = 12

            def reconnect_then_read(sheet):
                response = read_table(sheet)
                with jobs.database() as conn:
                    conn.execute("UPDATE stores SET connection_version=connection_version+1 WHERE id='B'")
                return response

            with patch.object(sheets.BusinessSheet, "table", reconnect_then_read):
                result = jobs.poll_costs(["A", "B"])
            self.assertEqual((result["costs_read"], result["errors"]), (0, []))
            self.assertIsNone(jobs.list_orders("B")[0]["cost"])
            self.assertEqual(jobs.poll_costs(["B"])["costs_read"], 1)

    def test_scheduled_export_adds_new_orders_and_backfills_existing_procurement_row(self):
        self.connect_production_stores("A", "B")
        cutoff = "2026-11-30T09:00:00+08:00"
        first = dict(self.item, id=112, createdAt="2026-11-27T01:00:00Z")
        jobs._intake_page(self.store, [first], jobs._result())
        fake = FakeSheet()
        columns = {key: i for i, (key, _) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertEqual(jobs.sync_feishu("A", since_created=cutoff)["exported"], 0)
            self.assertIsNone(fake.tab)
            self.assertEqual(jobs.sync_feishu("A")["exported"], 1)
            fake.cells[columns["cost"], 2] = 20.4
            jobs._intake_page(
                self.store,
                [
                    dict(first, id=113, createdAt="2026-11-30T00:59:59.999Z"),
                    dict(first, id=114, createdAt="2026-11-30T01:00:00Z"),
                    dict(first, id=115, createdAt="2026-12-01T03:00:00Z"),
                ],
                jobs._result(),
            )
            jobs._intake_page(
                dict(self.store, id="B"), [dict(first, id=116, createdAt="2026-12-01T03:00:00Z")], jobs._result()
            )
            with jobs.database() as conn:
                conn.execute(
                    """UPDATE wb_orders SET seller_price='51',image_url='https://basket-10.wbbasket.ru/test.png'
                       WHERE store_id='A' AND order_id='112'"""
                )
            result = jobs.sync_feishu(store_ids=["A"], since_created=cutoff)
            self.assertEqual((result["exported"], result["inserted"], result["images"], result["errors"]), (3, 2, 1, []))
            self.assertEqual([fake.cells[columns["order_id"], i] for i in (2, 3, 4)], ["112", "114", "115"])
            self.assertEqual(fake.cells[columns["created_at"], 3], "2026-11-30 09:00:00")
            self.assertEqual(fake.cells[columns["seller_price"], 2], 51)
            self.assertEqual(fake.cells[columns["cost"], 2], 20.4)
            self.assertEqual(jobs.list_orders("A", status="预警")[0]["order_id"], "112")
            repeated = jobs.sync_feishu(store_ids=["A"], since_created=cutoff)
            self.assertEqual((repeated["images"], repeated["inserted"]), (0, 0))
            # Scheduled imports may update a historical row that exists, but never append an old order.
            fake.cells.pop((columns["store_name"], 2))
            jobs.sync_feishu(store_ids=["A"], since_created=cutoff)
            self.assertEqual({r for _, r in fake.cells}, {1, 2, 3, 4})
            self.assertEqual(fake.cells[columns["cost"], 2], 20.4)

    def test_missing_wb_card_photo_does_not_fail_daily_order_import(self):
        def no_photos(store, area, path, method="GET", body=None):
            if area == "content":
                return {"cards": []}
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "wb", side_effect=no_photos):
            result = jobs.sync_orders(self.store, export=False)
        self.assertEqual((result["inserted"], result["matched"], result["errors"]), (1, 1, []))
        self.assertTrue(result["warnings"])
        self.assertTrue(any(issue["item"] == "333" for issue in jobs.list_sync_issues()))
        self.pull()
        self.assertTrue(jobs.list_orders("A")[0]["image_url"])
        self.assertFalse(jobs.list_sync_issues())

    def test_cost_poll_only_reads_existing_production_rows(self):
        self.pull()
        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                                VALUES(?,?,x'01',?,1,0,0,0)""",
                [("A", "A", 0), ("S", "S", 1)],
            )
        with patch.object(sheets, "SheetClient", side_effect=AssertionError("should not connect")):
            self.assertEqual(jobs.poll_costs()["costs_read"], 0)
        fake = FakeSheet()
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            self.item["id"] = 113
            self.pull()
            self.pull(dict(self.store, id="S", sandbox=True))
            with jobs.database() as conn:
                conn.execute("UPDATE wb_orders SET sheet_managed=1 WHERE store_id='S'")
            cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
            fake.cells[cols["cost"], 2] = 20.40
            img_before = fake.image_count
            request_start = len(fake.endpoint_calls)
            shared.set_setting("threshold", "35")
            record = jobs.poll_costs()
            self.assertEqual(record, {"costs_read": 1, "errors": []})
            self.assertEqual(fake.cells[cols["cost"], 2], 20.40)
            self.assertEqual(fake.cells[cols["threshold"], 2], 35)
            self.assertEqual(fake.image_count, img_before)
            self.assertEqual({r for _, r in fake.cells}, {1, 2})
            self.assertFalse(
                any(
                    p.endswith(("/sheets_batch_update", "/values_image", "/dimension_range"))
                    for p in fake.endpoint_calls[request_start:]
                )
            )
            by_id = {r["order_id"]: r for r in jobs.list_orders("A")}
            self.assertEqual((by_id["112"]["cost"], by_id["112"]["warning"]), ("20.4", "预警"))
            self.assertEqual((by_id["113"]["cost"], by_id["113"]["sheet_managed"]), (None, 0))
            fake.cells.pop((cols["store_name"], 2))
            self.assertTrue(jobs.poll_costs()["errors"])
            self.assertEqual({r for _, r in fake.cells}, {1, 2})
            fake.tab = None
            self.assertTrue(jobs.poll_costs()["errors"])
            self.assertIsNone(fake.tab)

    def test_threshold_boundaries(self):
        self.assertEqual(
            [jobs.cost_state(v, "51")["warning"] for v in ("20.39", "20.40", "20.41", None)],
            ["正常", "预警", "预警", "待填成本"],
        )
        self.assertEqual(jobs.cost_state(20.4, 51, 45)["warning"], "正常")
        self.assertEqual(jobs.cost_state(20.4, 0)["warning"], "待核售价")
        self.assertEqual(jobs.cost_state(-1, 51)["warning"], "待核成本")

    def test_sheet_resolver_and_cdn_allowlist(self):
        api = sheets.SheetClient.__new__(sheets.SheetClient)
        with patch.object(
            api, "request", return_value={"data": {"node": {"obj_type": "sheet", "obj_token": "TESTBOOK"}}}
        ):
            self.assertEqual(api.resolve("https://test.feishu.cn/wiki/test"), "TESTBOOK")
        for bad in (
            "https://test.feishu.cn.example/wiki/X",
            "https://user@test.feishu.cn/wiki/X",
            "http://test.feishu.cn/wiki/X",
        ):
            with self.assertRaises(ValueError):
                api.resolve(bad)
        with self.assertRaises(ValueError):
            sheets._safe_cdn("https://wildberries.ru.bad.example/a.jpg")

    def test_overview_uses_the_same_exact_cost_boundary_as_each_order(self):
        import app
        import wb_ops
        import workflow

        self.connect_production_stores("A")
        wb_ops.init_ops()
        workflow.init()
        shared.set_setting("threshold", "40")
        rows = [("1", "0.58", 0), ("2", "0.57", 0), ("3", None, 0), ("4", None, 1)]
        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO wb_orders (store_id, store_name, created_at, seller_price, order_id, cost, cost_invalid)
                   VALUES ('A', 'Test', '2026-11-30', '1.45', ?, ?, ?)""",
                rows,
            )
        data = app.overview("A", 7)
        self.assertEqual((data["total"], data["warnings"], data["pending"]), (4, 1, 1))

    def test_order_feed_lookback_covers_delayed_fbs_and_clamps_to_30_days(self):
        self.pull()
        self.assertEqual(len(self.feed_calls), 1)
        period = self.feed_calls[0]["selectedPeriod"]
        start_dt = jobs._timestamp(period["start"])
        end_dt = jobs._timestamp(period["end"])
        span = (end_dt - start_dt).total_seconds()
        self.assertGreaterEqual(span, jobs.PRICE_LOOKBACK - 5)
        self.assertLessEqual(span, 30 * jobs.DAY + 5)

        # An order near the 30-day boundary must still stay within WB's 30-day window.
        old_stamp = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - 28 * jobs.DAY, timezone.utc).isoformat()
        self.item["id"] = 119
        self.item["rid"] = "F-OLD"
        self.item["createdAt"] = old_stamp
        self.feed_rid = "F-OLD"
        self.feed_calls.clear()
        self.pull()
        period = self.feed_calls[0]["selectedPeriod"]
        span = (jobs._timestamp(period["end"]) - jobs._timestamp(period["start"])).total_seconds()
        self.assertLessEqual(span, 30 * jobs.DAY + 5)

    def test_get_bytes_falls_back_to_direct_on_proxy_error_and_caches_host(self):
        import urllib.error
        import urllib.request

        calls = []

        def fake_open_once(req, limit, timeout, direct=False):
            fresh = sheets._clone_request(req)
            calls.append((fresh.full_url, fresh.host, direct))
            if not direct:
                req.set_proxy("127.0.0.1:7897", "https")
                raise urllib.error.URLError(OSError(0, "Error"))
            return b"OK-PNG"

        req = urllib.request.Request("https://basket-60.wbbasket.ru/vol1/1.webp")
        with sheets._DIRECT_LOCK:
            sheets._DIRECT_HOSTS.clear()
        with patch.object(sheets, "_open_once", side_effect=fake_open_once), patch.object(
            urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:7897"}
        ):
            self.assertEqual(sheets._get_bytes(req, 1024), b"OK-PNG")
            self.assertEqual(sheets._get_bytes(req, 1024), b"OK-PNG")
        self.assertEqual(
            calls,
            [
                ("https://basket-60.wbbasket.ru/vol1/1.webp", "basket-60.wbbasket.ru", False),
                ("https://basket-60.wbbasket.ru/vol1/1.webp", "basket-60.wbbasket.ru", True),
                ("https://basket-60.wbbasket.ru/vol1/1.webp", "basket-60.wbbasket.ru", True),
            ],
        )

        # HTTP errors (such as 404 on .jpg probe) must propagate without fallback.
        http_calls = []

        def fake_404(req, limit, timeout, direct=False):
            http_calls.append(direct)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with sheets._DIRECT_LOCK:
            sheets._DIRECT_HOSTS.clear()
        with patch.object(sheets, "_open_once", side_effect=fake_404), patch.object(
            urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:7897"}
        ):
            with self.assertRaises(urllib.error.HTTPError):
                sheets._get_bytes(req, 1024)
        self.assertEqual(http_calls, [False])

    def test_poll_costs_reconciles_and_backfills_missing_seller_price_to_feishu(self):
        import workflow

        self.connect_production_stores("A")
        self.feed_rid = "NOT-YET"
        self.pull()
        self.assertIsNone(jobs.list_orders("A")[0]["seller_price"])
        fake = FakeSheet()
        cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            self.assertEqual(fake.cells[cols["seller_price"], 2], "")
            fake.cells[cols["cost"], 2] = 20.40
            self.feed_rid = "F-1"
            with patch.object(shared, "store", return_value=self.store), patch.object(
                shared, "wb", side_effect=self.fake_wb
            ):
                summary = workflow.poll_costs(["A"])
            self.assertIn("补齐 1 笔待核售价", summary)
            self.assertEqual(fake.cells[cols["seller_price"], 2], 51.0)
            self.assertEqual(fake.cells[cols["cost"], 2], 20.40)
            order = jobs.list_orders("A")[0]
            self.assertEqual((order["seller_price"], order["cost"], order["warning"]), ("51", "20.4", "预警"))

    def test_multi_book_routing_monthly_tabs_and_old_store_since_cutoff(self):
        class MultiFakeSheet:
            def __init__(self):
                self.books = {}  # doc -> {tab_id: {"title": ..., "cells": {}}}
                self.seq = 0

            def resolve(self, url):
                if "OLD" in url:
                    return "OLDBOOK"
                return "NEWBOOK"

            def request(self, path, method="GET", body=None):
                m = re.search(r"/spreadsheets/([^/]+)(/.*)", path)
                doc, tail = m.group(1), m.group(2)
                tabs = self.books.setdefault(doc, {})
                if tail == "/sheets/query":
                    return {
                        "data": {
                            "sheets": [
                                {"sheet_id": tid, "title": info["title"], "grid_properties": {"column_count": 18, "row_count": 30}}
                                for tid, info in tabs.items()
                            ]
                        }
                    }
                if tail == "/sheets_batch_update":
                    title = body["requests"][0]["addSheet"]["properties"]["title"]
                    self.seq += 1
                    tabs[f"T{self.seq}"] = {"title": title, "cells": {}}
                    return {}
                if tail == "/values_batch_update":
                    for entry in body["valueRanges"]:
                        tid, span = entry["range"].split("!")
                        col, row = FakeSheet.ref(span.split(":")[0])
                        for i, value in enumerate(entry["values"][0]):
                            if value is not None:
                                tabs[tid]["cells"][(col + i, row)] = value
                    return {"data": {}}
                if tail.startswith("/values/"):
                    tid, span = unquote(urlsplit(tail).path).split("/values/")[1].split("!")
                    start, end = map(FakeSheet.ref, span.split(":"))
                    cells = tabs[tid]["cells"]
                    return {
                        "data": {
                            "valueRange": {
                                "values": [
                                    [cells.get((c, r)) for c in range(start[0], end[0] + 1)]
                                    for r in range(start[1], end[1] + 1)
                                ]
                            }
                        }
                    }
                if tail == "/styles_batch_update":
                    return {"data": {}}
                raise AssertionError(path)

        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,store_group)
                   VALUES(?,?,x'01',0,0,10,4000000000,0,?)""",
                [("NEW1", "新店1", "new"), ("OLD1", "老店1", "old")],
            )
        shared.set_setting("feishu_url", "https://test.feishu.cn/sheets/NEW")
        shared.set_setting("feishu_old_url", "https://test.feishu.cn/sheets/OLD")
        shared.set_setting("feishu_monthly", "1")
        shared.set_setting("feishu_old_since", "2026-12-01")

        jobs._intake_page(
            {"id": "NEW1", "name": "新店1"},
            [
                dict(self.item, id=201, createdAt="2026-12-05T02:00:00Z"),
                dict(self.item, id=202, createdAt="2027-01-02T02:00:00Z"),
            ],
            jobs._result(),
        )
        jobs._intake_page(
            {"id": "OLD1", "name": "老店1"},
            [
                dict(self.item, id=301, createdAt="2026-11-28T02:00:00Z"),
                dict(self.item, id=302, createdAt="2026-12-06T02:00:00Z"),
            ],
            jobs._result(),
        )
        with jobs.database() as conn:
            conn.execute("UPDATE wb_orders SET seller_price='100'")

        fake = MultiFakeSheet()
        with patch.object(sheets, "SheetClient", return_value=fake):
            res = jobs.sync_feishu()
            self.assertEqual((res["inserted"], res["exported"], res["errors"]), (3, 3, []))
            new_titles = {v["title"] for v in fake.books["NEWBOOK"].values()}
            old_titles = {v["title"] for v in fake.books["OLDBOOK"].values()}
            self.assertEqual(new_titles, {"2026-12", "2027-01"})
            self.assertEqual(old_titles, {"2026-12"})
            # Fill procurement costs across BOTH books and months and verify poll_costs reads all 3.
            cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
            for book in fake.books.values():
                for tab in book.values():
                    tab["cells"][(cols["cost"], 2)] = 45
            polled = jobs.poll_costs()
            self.assertEqual((polled["costs_read"], polled["errors"]), (3, []))
        by_id = {r["order_id"]: r for r in jobs.list_orders()}
        self.assertIsNone(by_id["301"]["cost"])
        self.assertEqual(by_id["301"]["sheet_managed"], 0)
        for oid in ("201", "202", "302"):
            self.assertEqual((by_id[oid]["cost"], by_id[oid]["warning"]), ("45", "预警"))

    def test_feishu_warehouse_column_resolves_seller_warehouse_name(self):
        self.connect_production_stores("A")
        self.item["warehouseId"] = 1855253
        self.pull()
        fake = FakeSheet()
        cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
        self.assertEqual([title for _, title in sheets.FIELDS][6], "仓库")
        self.assertNotIn("采购预警", [title for _, title in sheets.FIELDS])
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            self.assertEqual(fake.cells[cols["warehouse"], 2], "合肥DPX130")

    def test_purchase_links_autofill_scoped_by_store_and_article_and_learns_from_feishu(self):
        import zipfile

        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                   VALUES(?,?,x'01',0,0,10,4000000000,0)""",
                [("S1", "СветЛарец-3"), ("S2", "Зефир Товары")],
            )
        # Build a tiny newest-first Excel file matching 订单 (34).xlsx format.
        xlsx_path = Path(shared.DATA) / "history.xlsx"
        sheet_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>
          <row r="1"><c r="A1" t="inlineStr"><is><t>店铺名称</t></is></c><c r="B1" t="inlineStr"><is><t>货号</t></is></c><c r="C1" t="inlineStr"><is><t>货源地址</t></is></c></row>
          <row r="2"><c r="A2" t="inlineStr"><is><t>СветЛарец-3 danmi-3</t></is></c><c r="B2" t="inlineStr"><is><t>ART-1</t></is></c><c r="C2" t="inlineStr"><is><t>https://detail.1688.com/offer/newest.html</t></is></c></row>
          <row r="3"><c r="A3" t="inlineStr"><is><t>СветЛарец-3 danmi-3</t></is></c><c r="B3" t="inlineStr"><is><t>ART-1</t></is></c><c r="C3" t="inlineStr"><is><t>https://detail.1688.com/offer/older.html</t></is></c></row>
          <row r="4"><c r="A4" t="inlineStr"><is><t>臻纪跨境Зефир Товары</t></is></c><c r="B4" t="inlineStr"><is><t>ART-2</t></is></c><c r="C4" t="inlineStr"><is><t>https://detail.1688.com/offer/s2.html</t></is></c></row>
        </sheetData></worksheet>"""
        with zipfile.ZipFile(xlsx_path, "w") as zf:
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

        stats = jobs.import_purchase_links_xlsx(xlsx_path)
        self.assertEqual((stats["uniquePairs"], stats["unmatchedStores"]), (2, []))
        self.assertEqual(
            jobs.purchase_link_map(),
            {
                ("S1", "ART-1"): "https://detail.1688.com/offer/newest.html",
                ("S2", "ART-2"): "https://detail.1688.com/offer/s2.html",
            },
        )

        # Store S1 ART-1 gets S1's link; Store S2 ART-1 does NOT get S1's link (store must match too).
        jobs._intake_page({"id": "S1", "name": "СветЛарец-3"}, [dict(self.item, id=501, article="ART-1")], jobs._result())
        jobs._intake_page({"id": "S2", "name": "Зефир Товары"}, [dict(self.item, id=502, article="ART-1")], jobs._result())
        fake = FakeSheet()
        cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake):
            self.assertFalse(jobs.sync_feishu()["errors"])
            self.assertEqual(fake.cells.get((cols["purchase_url"], 2)), "https://detail.1688.com/offer/newest.html")
            self.assertIsNone(fake.cells.get((cols["purchase_url"], 3)))

            # Buyer manually fills purchase_url for S2 ART-1 in Feishu; poll_costs learns it.
            fake.cells[(cols["purchase_url"], 3)] = "https://mobile.yangkeduo.com/goods.html?s2=1"
            self.assertFalse(jobs.poll_costs()["errors"])
            self.assertEqual(
                jobs.purchase_link_map(["S2"])[("S2", "ART-1")],
                "https://mobile.yangkeduo.com/goods.html?s2=1",
            )

            # A subsequent repeat order of S2 ART-1 automatically gets the learned purchase_url!
            jobs._intake_page({"id": "S2", "name": "Зефир Товары"}, [dict(self.item, id=503, article="ART-1")], jobs._result())
            self.assertFalse(jobs.sync_feishu()["errors"])
            self.assertEqual(fake.cells.get((cols["purchase_url"], 4)), "https://mobile.yangkeduo.com/goods.html?s2=1")

            # Buyer overrides row 2 with a custom link; re-sync must NEVER overwrite it.
            fake.cells[(cols["purchase_url"], 2)] = "https://custom.link/override"
            self.assertFalse(jobs.sync_feishu()["errors"])
            self.assertEqual(fake.cells.get((cols["purchase_url"], 2)), "https://custom.link/override")

    def test_25_percent_warning_highlights_entire_row_red_and_resets_when_normal(self):
        self.connect_production_stores("A")
        self.assertEqual(jobs.current_threshold(), jobs.Decimal("25"))
        self.pull()  # seller_price = 51 -> 25% threshold is 12.75
        fake = FakeSheet()
        cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            self.assertEqual(fake.cells[cols["threshold"], 2], 25.0)
            self.assertEqual(fake.row_styles, {})

            # 12.74 / 51 = 24.98% -> normal (not red)
            fake.cells[(cols["cost"], 2)] = 12.74
            self.assertFalse(jobs.poll_costs(["A"])["errors"])
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "正常")
            self.assertEqual(fake.row_styles, {})

            # 12.75 / 51 = 25.00% -> warning -> entire row A2:N2 highlighted red!
            fake.cells[(cols["cost"], 2)] = 12.75
            self.assertFalse(jobs.poll_costs(["A"])["errors"])
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "预警")
            self.assertEqual(fake.row_styles.get("TARGET!A2:N2"), sheets.WARNING_BACK_COLOR)

            # Polling again with unchanged warning must NOT issue redundant style updates.
            calls_before = sum(1 for p in fake.endpoint_calls if p.endswith("/styles_batch_update"))
            self.assertFalse(jobs.poll_costs(["A"])["errors"])
            calls_after = sum(1 for p in fake.endpoint_calls if p.endswith("/styles_batch_update"))
            self.assertEqual(calls_before, calls_after)

            # Lowering cost back below 25% clears row background back to white!
            fake.cells[(cols["cost"], 2)] = 10.0
            self.assertFalse(jobs.poll_costs(["A"])["errors"])
            self.assertEqual(jobs.list_orders("A")[0]["warning"], "正常")
            self.assertEqual(fake.row_styles.get("TARGET!A2:N2"), sheets.NORMAL_BACK_COLOR)
            # Native Feishu cellIs conditional format on ratio column was created for threshold 25.
            self.assertEqual(len(fake.condition_formats), 1)
            cf = next(iter(fake.condition_formats.values()))["condition_format"]
            self.assertEqual(cf["rule_type"], "cellIs")
            self.assertEqual(cf["attrs"][0]["formula"], ["25"])

            # Updating threshold deletes the stale rule (using nested condition_format.cf_id) and creates the new one.
            shared.set_setting("threshold", "28")
            self.assertFalse(jobs.poll_costs(["A"])["errors"])
            self.assertEqual(len(fake.condition_formats), 1)
            self.assertEqual(next(iter(fake.condition_formats.values()))["condition_format"]["attrs"][0]["formula"], ["28"])

    def test_canceled_orders_are_detected_and_excluded_from_feishu(self):
        self.connect_production_stores("A")
        active = dict(self.item, id=112, rid="F-1")
        declined = dict(self.item, id=113, rid="F-CANCEL")
        canceled_client = dict(self.item, id=114, rid="F-CANCEL-2")
        self.order_statuses["113"] = {"supplierStatus": "new", "wbStatus": "declined_by_client"}
        self.order_statuses["114"] = {"supplierStatus": "confirm", "wbStatus": "canceled_by_client"}

        def multi_orders_wb(store, area, path, method="GET", body=None):
            if area == "marketplace" and path.startswith("/api/v3/orders?"):
                q = parse_qs(urlsplit(path).query)
                if q["next"] == ["0"]:
                    return {"orders": [active, declined, canceled_client], "next": 114}
                return {"orders": [], "next": 114}
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "wb", side_effect=multi_orders_wb):
            res = jobs.sync_orders(self.store, export=False)
        self.assertEqual(res["errors"], [])
        rows = {r["order_id"]: r for r in jobs.list_orders("A")}
        self.assertEqual(rows["112"]["warning"], "待填成本")
        self.assertEqual(rows["113"]["warning"], "已取消")
        self.assertEqual(rows["114"]["warning"], "已取消")
        self.assertEqual(rows["113"]["is_canceled"], 1)

        fake = FakeSheet()
        cols = {k: i for i, (k, _) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
            sheets, "image_bytes", return_value=(b"PNG", "png")
        ):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            exported_ids = [
                fake.cells.get((cols["order_id"], r))
                for r in range(2, 10)
                if fake.cells.get((cols["order_id"], r)) is not None
            ]
            self.assertEqual(["112"], exported_ids)

    def test_overview_status_breakdown_date_range_and_multistore_filter(self):
        import app
        import wb_ops
        import workflow

        self.connect_production_stores("A", "B", "C")
        wb_ops.init_ops()
        workflow.init()
        today = jobs.datetime.now(workflow.CN).date()
        d_today = today.isoformat()
        d_5d = (today - jobs.timedelta(days=5)).isoformat()
        d_25d = (today - jobs.timedelta(days=25)).isoformat()
        d_40d = (today - jobs.timedelta(days=40)).isoformat()

        rows = [
            # store A
            ("A", "店铺A", "o1", f"{d_today}T10:00:00+08:00", "100", "120", "complete", "sold", 0),
            ("A", "店铺A", "o2", f"{d_5d}T10:00:00+08:00", "80", "90", "complete", "ready_for_pickup", 0),
            ("A", "店铺A", "o3", f"{d_5d}T11:00:00+08:00", "50", None, "new", "declined_by_client", 1),
            # store B
            ("B", "店铺B", "o4", f"{d_5d}T12:00:00+08:00", "60", "70", "complete", "canceled_by_client", 1),
            ("B", "店铺B", "o5", f"{d_25d}T12:00:00+08:00", "40", "45", "complete", "defect", 0),
            ("B", "店铺B", "o6", f"{d_today}T09:00:00+08:00", "30", "35", "complete", "delivering_by_carrier", 0),
            ("B", "店铺B", "o7", f"{d_40d}T09:00:00+08:00", "200", "220", "complete", "sold", 0),
            # store C
            ("C", "店铺C", "o8", f"{d_today}T08:00:00+08:00", "25", "28", "confirm", "waiting", 0),
        ]
        with jobs.database() as conn:
            conn.executemany(
                """INSERT INTO wb_orders(store_id,store_name,order_id,created_at,order_amount,seller_price,supplier_status,wb_status,is_canceled)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                rows,
            )

        # Default 30d across all stores: o1..o6 + o8 (excludes o7 at -40d)
        ov30 = app.get_api("overview", {"days": "30"})
        b = ov30["statusSummary"]["buckets"]
        self.assertEqual((b["sold"]["count"], b["sold"]["amount"]), (1, 120.0))
        self.assertEqual((b["ready_for_pickup"]["count"], b["ready_for_pickup"]["amount"]), (1, 90.0))
        self.assertEqual((b["canceled"]["count"], b["canceled"]["amount"]), (1, 50.0))  # fallback to order_amount!
        self.assertEqual((b["rejected"]["count"], b["rejected"]["amount"]), (1, 70.0))
        self.assertEqual((b["returned"]["count"], b["returned"]["amount"]), (1, 45.0))
        self.assertEqual((b["in_transit"]["count"], b["in_transit"]["amount"]), (2, 63.0))
        self.assertEqual((ov30["statusSummary"]["transitShipping"], ov30["statusSummary"]["transitPreparing"]), (1, 1))
        self.assertEqual([s["storeId"] for s in ov30["statusByStore"]], ["A", "B", "C"])

        # Multi-store filter (A + C only) + custom date range covering -40d to -20d -> empty for A+C
        ov_ac = app.get_api("overview", {"stores": "A,C", "days": "30"})
        self.assertEqual({s["storeId"] for s in ov_ac["statusByStore"]}, {"A", "C"})
        self.assertEqual(ov_ac["statusSummary"]["totalCount"], 4)

        ov_hist = app.get_api("overview", {"stores": "B", "startDate": d_40d, "endDate": d_25d})
        self.assertEqual(ov_hist["statusSummary"]["totalCount"], 2)
        self.assertEqual(ov_hist["statusSummary"]["buckets"]["sold"]["count"], 1)
        self.assertEqual(ov_hist["statusSummary"]["buckets"]["returned"]["count"], 1)

    def test_30d_backfill_when_legacy_watermark_has_only_7_days(self):
        self.connect_production_stores("A")
        now = 1796800000
        # Simulate legacy DB state with only a 7-day watermark and no history_start.
        with jobs.database() as conn:
            conn.execute("INSERT INTO order_sync_state(store_id, watermark) VALUES('A', ?)", (now - 100,))
        seen_windows = []

        def fake_orders(store, area, path, method="GET", body=None):
            if area == "marketplace" and path.startswith("/api/v3/orders?"):
                q = parse_qs(urlsplit(path).query)
                seen_windows.append((int(q["dateFrom"][0]), int(q["dateTo"][0])))
                return {"orders": [], "next": 0}
            return self.fake_wb(store, area, path, method, body)

        with patch.object(shared, "wb", side_effect=fake_orders):
            store_a = {"id": "A", "name": "店铺A", "sandbox": 0, "token": "tok"}
            jobs._collect(store_a, now, jobs._result(), history_days=30)
            self.assertEqual(len(seen_windows), 3)  # Two <=29d backfill chunks + incremental overlap chunk
            self.assertEqual(seen_windows[0][0], now - 30 * jobs.DAY)
            self.assertEqual(seen_windows[1][1], now - 100)
            seen_windows.clear()
            # Subsequent 30-day refresh does NOT re-scan the 30-day backlog.
            jobs._collect(store_a, now + 60, jobs._result(), history_days=30)
            self.assertEqual(len(seen_windows), 1)
            self.assertGreater(seen_windows[0][0], now - 3 * jobs.DAY)


if __name__ == "__main__":
    unittest.main()
