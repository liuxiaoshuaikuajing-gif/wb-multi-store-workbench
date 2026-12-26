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
        self.row_count = 30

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
                        "grid_properties": {"column_count": 18, "row_count": self.row_count},
                    }
                )
            return {"data": {"sheets": tabs}}
        if path.endswith("/sheets_batch_update"):
            if self.tab is not None:
                raise AssertionError("duplicated worksheet")
            self.tab = "TARGET"
            return {}
        if path.endswith("/insert_dimension_range"):
            dim = body["dimension"]
            first = dim["startIndex"] + 1
            count = dim["endIndex"] - dim["startIndex"]
            self.cells = {(c,r+count if r >= first else r): v for (c,r),v in self.cells.items()}
            self.row_count += count
            return {"data": {}}
        if "/values_batch_get?" in path:
            blocks = []
            spans = parse_qs(urlsplit(path).query)["ranges"][0].split(",")
            for span in spans:
                start, end = map(self.ref, span.split("!")[1].split(":"))
                values = [[self.cells.get((c,r)) for c in range(start[0],end[0]+1)] for r in range(start[1],end[1]+1)]
                blocks.append({"range":span, "values":values})
            return {"data":{"valueRanges":blocks}}
        if path.endswith("/move_dimension"):
            source = body["source"]
            first, last, dest = source["start_index"]+1, source["end_index"]+1, body["destination_index"]+1
            assert 2<=dest<first<=last
            order = list(range(first,last+1)) + list(range(dest,first))
            positions = {row:offset for offset,row in enumerate(order,dest)}
            self.cells = {(c,positions.get(r,r)):v for (c,r),v in self.cells.items()}
            return {"data":{}}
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

    def test_clock_adds_rows_only_at_daily_time_even_with_local_refresh_and_cost_polling(self):
        import workflow
        from datetime import timedelta

        self.connect_production_stores("A")
        store = dict(self.store, connection_version=1, owner_agent_id=None)
        fake = FakeSheet()
        order_col = next(i for i, (k, _) in enumerate(sheets.FIELDS) if k == "order_id")
        slot = datetime.now(workflow.CN).replace(hour=8, minute=0, second=0, microsecond=0)
        workflow.save_settings({"schedule_enabled":"1", "daily_time":"08:00", "cost_interval":"2"},
                               slot - timedelta(hours=1))
        self.item["createdAt"] = (slot - timedelta(minutes=10)).isoformat()
        jobs._intake_page(store, [self.item], jobs._result())

        def sheet_ids():
            return [v for (col,row),v in sorted(fake.cells.items()) if col == order_col and row > 1]

        with patch.object(workflow,"datetime",wraps=datetime) as clock, \
             patch.object(workflow,"job",side_effect=lambda label,fn,key:fn()), \
             patch.object(shared,"store",return_value=store), patch.object(shared,"stores",return_value=[store]), \
             patch.object(jobs,"_collect"), patch.object(jobs,"_photos"), patch.object(jobs,"_match_prices"), \
             patch.object(shared,"wb",side_effect=self.fake_wb), patch.object(sheets,"SheetClient",return_value=fake):
            clock.now.return_value = slot
            workflow.purchase_tick()
            self.assertEqual(sheet_ids(), ["112"])
            jobs._intake_page(store, [dict(self.item,id=113,rid="F-2",
                                            createdAt=(slot + timedelta(minutes=1)).isoformat())], jobs._result())
            for minutes in (2, 15, 30, 60, 600, 1439):
                clock.now.return_value = slot + timedelta(minutes=minutes)
                workflow.purchase_tick()
                self.assertEqual(sheet_ids(), ["112"])
            clock.now.return_value = slot + timedelta(days=1)
            workflow.purchase_tick()
            self.assertEqual(sheet_ids(), ["112", "113"])

    def test_reconcile_checks_actual_rows_status_and_scope_before_sorted_images(self):
        from feishu_order_sort import sort_orders

        self.connect_production_stores("A", "B")
        fake = FakeSheet()
        cols = {key: i for i, (key, _) in enumerate(sheets.FIELDS)}
        stamps = ["2026-12-01", "2026-12-03", "2026-12-02", "2026-12-04", "2026-12-05", "2026-12-06"]
        items = [dict(self.item, id=i, createdAt=stamp+"T00:00:00Z") for i, stamp in enumerate(stamps, 111)]
        jobs._intake_page(self.store, items[:2], jobs._result())
        events = []

        def sort(sheet, remote, duplicates, *, agent_id, group):
            events.append(("sort", set(remote)))
            if ("一号店", "113") in remote:
                self.assertEqual(remote["一号店", "113"][1]["created_at"], "2026-12-02 08:00:00")
            return sort_orders(sheet, remote, duplicates, agent_id=agent_id, group=group)

        requested = []
        def statuses(store, area, path, method, body):
            self.assertEqual((store["id"],path), ("A","/api/v3/orders/status"))
            requested.extend(body["orders"])
            return {"orders":[{"id":i, "supplierStatus":"confirm",
                               "wbStatus":"canceled_by_carrier" if i==114 else "waiting"}
                              for i in body["orders"] if i!=115]}

        with patch("feishu_order_sort.sort_orders", side_effect=sort), patch.object(
            sheets, "SheetClient", return_value=fake
        ), patch.object(shared,"store",return_value=dict(self.store, connection_version=1)), patch.object(
            jobs, "_wb", side_effect=statuses
        ):
            self.assertEqual(jobs.sync_feishu("A")["inserted"], 2)
            fake.cells[cols["purchase_spec"],3] = "买家备注"
            fake.cells[cols["purchase_url"],3] = "原链接"
            fake.cells[cols["cost"],3] = 88
            fake.cells[cols["seller_price"],3] = 51
            fake.cells[18,3] = "买家自建列"
            jobs._intake_page(self.store, items[2:], jobs._result())
            jobs._intake_page(dict(self.store,id="B",name="另一主体"), [dict(items[2],id=991)], jobs._result())
            with jobs.database() as conn:
                conn.execute("UPDATE stores SET owner_agent_id=7 WHERE id='B'")
                conn.execute("UPDATE wb_orders SET sheet_managed=1 WHERE order_id IN ('111','113','114')")
                conn.execute("UPDATE wb_orders SET is_canceled=1 WHERE order_id='116'")
                conn.execute("UPDATE wb_orders SET image_url='mock' WHERE order_id='113'")
            shared.set_setting("purchase_since","2026-12-02T00:00:00+08:00")
            def fail_image(url):
                events.append(("image", url))
                raise OSError("图片暂不可用")
            with patch.object(sheets,"image_bytes", side_effect=fail_image):
                res = jobs.reconcile_feishu(["A","B"],agent_id=None)
            self.assertEqual((res["inserted"],res["moved"]), (1,1),res)
            self.assertCountEqual(requested,[113,114,115])
            self.assertEqual(events[-2][0], "sort")
            self.assertIn(("一号店","111"), events[-2][1])
            self.assertEqual(events[-1][0], "image")
            self.assertEqual([fake.cells[cols["order_id"],i] for i in (2,3,4)], ["111","113","112"])
            self.assertEqual(tuple(fake.cells[c,4] for c in (cols["purchase_spec"],cols["purchase_url"],cols["cost"],18)),
                             ("买家备注","原链接",88,"买家自建列"))
            before = fake.endpoint_calls.count("/open-apis/sheets/v2/spreadsheets/TESTBOOK/values_batch_update")
            with patch.object(sheets,"image_bytes",return_value=(b"PNG","png")):
                again = jobs.reconcile_feishu(["A","B"],agent_id=None)
            self.assertEqual((again["inserted"],again["moved"],again["images"]), (0,0,1),again)
            self.assertEqual(sum(path.endswith("/move_dimension") for path in fake.endpoint_calls), 1)
            self.assertEqual(fake.endpoint_calls.count("/open-apis/sheets/v2/spreadsheets/TESTBOOK/values_batch_update"),before)
            self.assertTrue(sheets._has_image(fake.cells[cols["image"],3]))
            self.assertFalse(any(sheets._cell(v) == "991" for v in fake.cells.values()))

    def test_new_missing_keys_require_unambiguous_shop_and_population(self):
        self.connect_production_stores("A","B")
        fake = FakeSheet()
        cols = {key:i for i,(key,_) in enumerate(sheets.FIELDS)}
        with patch.object(sheets, "SheetClient", return_value=fake):
            jobs._intake_page(self.store,[self.item],jobs._result())
            self.assertEqual(jobs.sync_feishu("A")["exported"],1)
            for i,name in enumerate(("其他来源",None,"一号店","一号店"),3):
                fake.cells[cols["order_id"],i] = str(i+110 if i<5 else 115)
                fake.cells[cols["store_name"],i] = name
            jobs._intake_page(self.store,[dict(self.item, id=i) for i in range(113,117)],jobs._result())
            jobs._intake_page(dict(self.store,id="B"),[dict(self.item,id=116)],jobs._result())
            with jobs.database() as db:
                db.execute("UPDATE stores SET owner_agent_id=9 WHERE id='B'")
            with patch.object(jobs,"_wb",side_effect=self.fake_wb) as wb, patch.object(shared,"store",return_value=dict(self.store,connection_version=1)):
                result = jobs.reconcile_feishu(["A"],agent_id=None)
            self.assertEqual(result["inserted"],0,result)
            self.assertEqual(wb.call_count,0)
            self.assertEqual(len(result["errors"]),4)

    def test_restore_preserves_concurrent_price_and_rejects_mislabeled_cost(self):
        self.connect_production_stores("A")
        items=[dict(self.item,id=i) for i in (111,112,113)]
        jobs._intake_page(self.store,items,jobs._result())
        fake=FakeSheet()
        cols={key:i for i,(key,_) in enumerate(sheets.FIELDS)}
        with patch.object(sheets,"SheetClient",return_value=fake):
            self.assertEqual(jobs.sync_feishu("A")["inserted"],3)
            fake.cells[cols["nm_id"],3]="错位的商品"
            fake.cells[cols["purchase_url"],3]="https://buyer.invalid/private"
            fake.cells[cols["cost"],3]=900
            with jobs.database() as db:
                db.execute("UPDATE wb_orders SET seller_price='77',image_url='mock' WHERE order_id IN ('111','112')")
            read=sheets.BusinessSheet.table
            formula={"type":"formula","text":"=20+20"}
            def edit_after_scan(sheet):
                snapshot=read(sheet)
                fake.cells[cols["seller_price"],2]=formula
                return snapshot
            with patch.object(sheets.BusinessSheet,"table",edit_after_scan), patch.object(sheets,"image_bytes",return_value=(b"PNG","png")):
                result=jobs.reconcile_feishu(["A"],agent_id=None)
            self.assertEqual(fake.cells[cols["seller_price"],2],formula)
            self.assertEqual(result["images"],1,result)
            self.assertTrue(result["errors"])
            self.assertTrue(jobs.poll_costs(["A"])["errors"])
            self.assertIsNone(next(r for r in jobs.list_orders("A") if r["order_id"]=="112")["cost"])
            self.assertFalse(jobs.purchase_link_map(["A"]))

    def test_ordinary_import_moves_late_historical_row_with_custom_columns(self):
        self.connect_production_stores("A")
        fake = FakeSheet()
        with patch.object(sheets,"SheetClient",return_value=fake):
            jobs._intake_page(self.store,[dict(self.item,createdAt="2026-12-05T00:00:00Z")],jobs._result())
            self.assertEqual(jobs.sync_feishu("A")["inserted"],1)
            fake.cells[17,2] = "手填备注"
            jobs._intake_page(self.store,[dict(self.item,id=111,createdAt="2026-12-04T00:00:00Z")],jobs._result())
            result = jobs.sync_feishu("A")
            self.assertEqual((result["inserted"],result["moved"],result["errors"]), (1,1,[]))
            self.assertEqual((fake.cells[0,2],fake.cells[0,3],fake.cells[17,3]), ("111","112","手填备注"))
            self.assertEqual(jobs.sync_feishu("A")["moved"],0)

    def test_unsettled_move_stops_export_and_cost_writes_until_next_snapshot(self):
        import feishu_order_sort as sorting

        self.connect_production_stores("A")
        fake=FakeSheet()
        with patch.object(sheets,"SheetClient",return_value=fake):
            jobs._intake_page(self.store,[self.item],jobs._result())
            self.assertEqual(jobs.sync_feishu("A")["inserted"],1)
            jobs._intake_page(self.store,[dict(self.item,id=113)],jobs._result())
            fake.cells[4,2]=60
            with patch.object(sorting,"settle_before_write",side_effect=sheets.FeishuError("移动结果待核验")):
                self.assertTrue(jobs.sync_feishu("A")["errors"])
                self.assertTrue(jobs.poll_costs(["A"])["errors"])
                self.assertIsNone(fake.cells.get((0,3)))
                self.assertIsNone(next(r for r in jobs.list_orders("A") if r["order_id"]=="112")["cost"])
            self.assertEqual(jobs.sync_feishu("A")["inserted"],1)
            self.assertEqual(next(r for r in jobs.list_orders("A") if r["order_id"]=="112")["cost"],"60")

    def test_archived_status_fallback_paginates_and_keeps_unique_receipts(self):
        rows = [{"order_id":str(i),"created_at":"2020-03-20T12:00:00+08:00"} for i in range(1,5)]
        def reply(store,area,path,method="GET",body=None):
            if method=="POST":
                return {"orders":[{"id":4,"supplierStatus":"confirm","wbStatus":"waiting"}]*2}
            q=parse_qs(urlsplit(path).query)
            self.assertEqual(q["month"],["3"])
            if q["next"]==["0"]:
                return {"next":17,"orders":[{"id":999,"status":{}}]}
            self.assertEqual(q["next"],["17"])
            return {"next":0,"orders":[{"id":1,"status":{"supplierStatus":"complete","wbStatus":"sold"}},
                                       {"id":2,"status":{"supplierStatus":"cancel_carrier","wbStatus":"waiting"}},
                                       {"id":3,"status":{"supplierStatus":"?","wbStatus":"?"}}]}
        with patch.object(jobs,"_wb",side_effect=reply) as api:
            receipts=jobs._missing_status_receipts(self.store,rows)
        self.assertEqual(receipts,{"1":("complete","sold",0),"2":("cancel_carrier","waiting",1),"3":None,"4":None})
        self.assertEqual(api.call_count,3)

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
        with patch.object(jobs, "_wb") as wb:
            jobs._photos(self.store, jobs._result(), limit=4)
            wb.assert_not_called()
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

    def test_cost_read_ignores_only_absent_canceled_or_pre_start_rows(self):
        self.pull()
        with jobs.database() as conn:
            conn.execute("""INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                            VALUES('A','A',x'01',0,1,0,0,0)""")
        fake = FakeSheet()
        with patch.object(sheets, "SheetClient", return_value=fake), patch.object(
                sheets, "image_bytes", return_value=(b"PNG", "png")):
            self.assertFalse(jobs.sync_feishu("A")["errors"])
            shared.set_setting("purchase_since", "2025-01-01")
            with jobs.database() as conn:
                conn.execute("UPDATE wb_orders SET created_at='2024-12-30T00:00:00.000+08:00' WHERE order_id='112'")
                conn.executemany("""INSERT INTO wb_orders(store_id,store_name,order_id,article,nm_id,created_at,
                                    sheet_managed,is_canceled) VALUES('A','一号店',?,'A-1','333',?,1,?)""",
                                 [("113", "2024-12-31T12:00:00.000+08:00", 0),
                                  ("114", "2025-01-01T12:00:00.000+08:00", 1),
                                  ("115", "2025-01-01T12:00:00.000+08:00", 0)])
            fake.cells[3,2] = "2024-12-30 00:00:00"
            fake.cells[4,2] = 16.5
            jobs._issue("A", "成本回读", "113", "采购表中找不到已导出订单")
            result = jobs.poll_costs(["A"])
            self.assertEqual(1, result["costs_read"])
            self.assertEqual(1, len(result["errors"]))
            with jobs.database() as conn:
                self.assertEqual("16.5", conn.execute("SELECT cost FROM wb_orders WHERE order_id='112'").fetchone()[0])
                self.assertEqual(["115"], [r[0] for r in conn.execute(
                    "SELECT item FROM order_sync_issues WHERE stage='成本回读'")])

    def test_fast_sheet_read_uses_only_exact_additions_and_own_ratio(self):
        sh = sheets.BusinessSheet(FakeSheet())
        formula = sheets._formula_cells(sh, 2)["ratio"]
        raw = [[112, None, 10, None, "=0.10+0.20+1", formula], [None] * 5 + [sheets._formula_cells(sh, 3)["ratio"]["text"]]]
        with patch.object(sh, "read", return_value=raw) as read:
            rows = sh._order_block("A2:N3", 2)
            read.assert_called_once_with("A2:N3", formulas=True)
        self.assertEqual(["1.30", 13.0], rows[0][4:])
        self.assertEqual("=0.10+0.20+1", raw[0][4])
        self.assertIsNone(rows[1][5])
        for other in ("=1+E4", "=SUM(1,2)", "=1-2", "=2*3", "=1+2+3.00009", "=1+function()"):
            computed = [[113, None, 15, None, 7]]
            with patch.object(sh, "read", side_effect=[[[112, None, 10, None, other]], computed]) as read:
                self.assertEqual(sh._order_block("A2:N2", 2), computed)
                self.assertEqual(read.call_count, 2)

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

    def test_rate_limited_row_move_returns_to_caller_for_fresh_coordinates(self):
        import io
        from urllib.error import HTTPError

        client = sheets.SheetClient.__new__(sheets.SheetClient)
        client.token = "test-token"
        rejected = HTTPError("https://open.feishu.cn/", 429, "Rate limited",
                             {"Retry-After": "1"}, io.BytesIO(b'{}'))
        with patch.object(sheets, "_get_bytes", side_effect=rejected) as send, patch.object(sheets.time, "sleep") as sleep:
            with self.assertRaises(sheets.FeishuError) as ctx:
                client.request("/open-apis/sheets/v3/spreadsheets/book/sheets/tab/move_dimension", "POST", {})
        self.assertEqual(ctx.exception.http_status, 429)
        self.assertEqual(send.call_count, 1)
        sleep.assert_not_called()

    def test_row_move_with_lost_response_does_not_repeat_through_another_route(self):
        req = sheets.urllib.request.Request(sheets.HOST + "/open-apis/sheets/v3/spreadsheets/doc/sheets/tab/move_dimension",
                                            data=b"{}", method="POST")
        with patch.object(sheets.urllib.request, "getproxies", return_value={"https": "proxy"}), patch.object(
            sheets, "_open_once", side_effect=TimeoutError("response lost")
        ) as send:
            with self.assertRaises(TimeoutError):
                sheets._get_bytes(req, 100)
        self.assertEqual(send.call_count, 1)

    def test_feishu_timeout_retries_read_once_but_not_write(self):
        client = sheets.SheetClient.__new__(sheets.SheetClient)
        client.token = "example"
        with patch.object(sheets, "_get_bytes", side_effect=[TimeoutError(), b'{"code":0}']) as send, \
                patch.object(sheets.time, "sleep"):
            self.assertEqual(0, client.request("/open-apis/sheets/v2/spreadsheets/test/values/range")["code"])
            self.assertEqual(send.call_count, 2)
        with patch.object(sheets, "_get_bytes", side_effect=TimeoutError()) as send:
            with self.assertRaises(sheets.FeishuError):
                client.request("/open-apis/sheets/v2/spreadsheets/test/values_batch_update", "POST", {})
            self.assertEqual(send.call_count, 1)

    def test_invalid_feishu_secret_is_reported_without_echoing_credentials(self):
        with patch.object(shared, "feishu_credentials", return_value=("cli_example", "secret-example")), patch.object(
            sheets, "_get_bytes", return_value=b'{"code":10014,"msg":"app secret invalid"}'
        ):
            with self.assertRaisesRegex(sheets.FeishuError, "10014.*App Secret") as failure:
                sheets.SheetClient(agent_id=7)
        self.assertNotIn("secret-example", str(failure.exception))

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

            rich = [{"type":"url", "text":"拼多多商品",
                     "link":"https://mobile.yangkeduo.com/goods.html?goods_id=100&ps=xyz"}]
            fake.cells[(cols["purchase_url"], 4)] = rich
            self.assertFalse(jobs.poll_costs()["errors"])
            self.assertEqual(jobs.purchase_link_map(["S2"])[("S2","ART-1")], rich[0]["link"])
            self.assertEqual(fake.cells[(cols["purchase_url"],4)], rich)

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

    def test_feishu_99991672_reports_missing_permission_scopes(self):
        import io
        import json
        from urllib.error import HTTPError
        from orders_feishu import FeishuError, SheetClient

        body = json.dumps(
            {
                "code": 99991672,
                "msg": "Access denied",
                "error": {
                    "permission_violations": [
                        {"type": "action_scope_required", "subject": "wiki:wiki"},
                        {"type": "action_scope_required", "subject": "wiki:wiki:readonly"},
                    ]
                },
            }
        ).encode("utf-8")

        def fake_get_bytes(req, limit):
            raise HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        client = SheetClient.__new__(SheetClient)
        client.token = "t-tok"
        with patch.object(sheets, "_get_bytes", side_effect=fake_get_bytes):
            with self.assertRaises(FeishuError) as ctx:
                client.resolve("https://test.feishu.cn/wiki/DemoWikiToken?sheet=DEMO01")
        self.assertIn("99991672", str(ctx.exception))
        self.assertIn("wiki:wiki:readonly", str(ctx.exception))

    def test_damaged_old_header_recovers_only_known_day_and_preserves_buyer_cells(self):
        fake = FakeSheet()
        self.connect_production_stores("A", "B")
        with jobs.database() as db:
            db.execute("UPDATE stores SET store_group='old' WHERE id='A'")
        shared.set_setting("feishu_old_url", "https://test.feishu.cn/sheets/OLD")
        store = {"id":"A", "name":"老店"}
        yesterday = "2026-12-15T01:00:00Z"
        today = "2026-12-16T01:00:00Z"
        def add(oid, stamp):
            jobs._intake_page(store, [dict(self.item, id=oid, createdAt=stamp)], jobs._result())

        cols = {k:i for i,(k,_) in enumerate(sheets.FIELDS)}
        keys = [("A","103"),("A","104"),("A","105"),("A","106"),("A","107"),("B","108")]
        with patch.object(sheets, "SheetClient", return_value=fake):
            for oid in (101,102):
                add(oid,yesterday)
            self.assertEqual(jobs.sync_feishu("A")["inserted"],2)
            fake.cells[0,1] = 101
            fake.cells[cols["cost"],2] = 48.25
            fake.cells[cols["purchase_spec"],2] = "采购手填：红色"
            fake.cells[cols["purchase_url"],2] = "https://buyer.invalid/item"
            original = {k:v for k,v in fake.cells.items() if k[1] <= 3}
            for oid in (103,104,105,107,109):
                add(oid,today)
            add(106,yesterday)
            jobs._intake_page({"id":"B","name":"其他店"}, [dict(self.item,id=108,createdAt=today)],jobs._result())
            with jobs.database() as db:
                db.execute("UPDATE wb_orders SET is_canceled=1 WHERE order_id='105'")
            # Already present under an incomplete key: don't append another copy or change its human text.
            fake.cells[0,4] = "107"
            fake.cells[cols["purchase_spec"],4] = "待核对"
            # A row which exists physically but which has no local acknowledgement.
            fake.cells[0,5] = "104"
            fake.cells[cols["store_name"],5] = "老店"
            fake.cells[cols["article"],5] = self.item["article"]
            fake.cells[cols["nm_id"],5] = str(self.item["nmId"])
            fake.cells[cols["cost"],5] = 16.8
            fake.cells[cols["purchase_spec"],5] = "保留红色"
            args = dict(store_ids=["A"], business_day="2026-12-16", missing_only=True, order_keys=keys)
            first = jobs.sync_feishu(**args)
            self.assertEqual((first["inserted"],first["exported"]), (1,2))
            self.assertTrue(any("107" in msg for msg in first["errors"]))
            self.assertEqual(fake.cells[0,6],"103")
            self.assertEqual(fake.cells[cols["purchase_spec"],5], "保留红色")
            self.assertEqual(fake.cells[cols["cost"],5], 16.8)
            self.assertEqual({k:v for k,v in fake.cells.items() if k[1] <= 3}, original)
            self.assertEqual(jobs.sync_feishu(**args)["inserted"],0)
            with jobs.database() as db:
                indexed = {r[0]:r[1] for r in db.execute("SELECT order_id,sheet_managed FROM wb_orders")}
            self.assertEqual({oid for oid,state in indexed.items() if state}, {"101","102","103","104"})
            # Fail closed if a recognized order number now points to another shop or article.
            fake.cells[cols["article"],2] = "与订单无关"
            count = len(fake.endpoint_calls)
            failed = jobs.sync_feishu(**args)
            self.assertTrue(any("不一致" in msg for msg in failed["errors"]))
            self.assertFalse(any("/values_batch_update" in p for p in fake.endpoint_calls[count:]))

    def test_verified_two_header_repair_retains_other_cells_and_accepts_matching_ratio(self):
        self.connect_production_stores("A")
        shared.set_setting("feishu_old_url", "https://test.feishu.cn/sheets/OLD")
        with jobs.database() as db:
            db.execute("UPDATE stores SET store_group='old' WHERE id='A'")
            db.execute("INSERT INTO wb_warehouses VALUES('A','51','仓库甲',1)")
        fake = FakeSheet()
        def add(n):
            jobs._intake_page(self.store,[dict(self.item,id=n,warehouseId=51)],jobs._result())
        with patch.object(sheets,"SheetClient",return_value=fake),patch.object(jobs,"_wb",self.fake_wb):
            for n in [101,102,103]:
                add(n)
            self.assertEqual(jobs.sync_feishu("A")["inserted"],3)
            fake.cells[0,1] = 102
            fake.cells[6,1] = "qaQQWS"
            fake.cells[17,1] = "克重"
            fake.cells[17,2] = "37g"
            fake.cells[4,2] = 9.9
            fake.cells[13,2] = "手写规格"
            add(104)
            with patch.object(shared,"store",return_value=dict(self.store,connection_version=1,store_group="old")):
                sh = sheets.BusinessSheet(fake,existing_only=True,group="old")
                formula = sheets._formula_cells(sh,5)["ratio"]["text"]
                fake.cells[5,5] = formula
                # The values endpoint renders the ratio as empty until the cost is known.
                orig_read = sheets.BusinessSheet.read
                def read(obj, span, *, formulas=False):
                    got = orig_read(obj,span,formulas=formulas)
                    if not formulas:
                        for row in got:
                            for i,x in enumerate(row):
                                if x == formula:
                                    row[i] = ""
                    return got
                with patch.object(sheets.BusinessSheet,"read",read):
                    result = jobs.reconcile_feishu(["A"])
            self.assertEqual(result["inserted"],1,result["errors"])
            self.assertEqual((fake.cells[0,1],fake.cells[6,1]),("FBS订单编号","仓库"))
            self.assertEqual((fake.cells[17,1],fake.cells[17,2]),("克重","37g"))
            self.assertEqual((fake.cells[4,2],fake.cells[13,2]),(9.9,"手写规格"))
            self.assertEqual(fake.cells[0,5],"104")
            self.assertEqual(sheets._cell(fake.cells[5,5]) if isinstance(fake.cells[5,5],str)
                             else fake.cells[5,5]["text"],formula)
            self.assertEqual(jobs.reconcile_feishu(["A"])["inserted"],0)

    def test_only_matching_ratio_can_be_reused_and_unverified_header_is_protected(self):
        self.connect_production_stores("A")
        with jobs.database() as db:
            db.execute("UPDATE stores SET store_group='old' WHERE id='A'")
        shared.set_setting("feishu_old_url","https://test.feishu.cn/sheets/OLD")
        fake = FakeSheet()
        sh = sheets.BusinessSheet(fake,group="old")
        for col,value in ((5,"=1+1"),(5,sheets._formula_cells(sh,3)["ratio"]["text"]),(4,0),(17,"备注")):
            fake.cells[col,2] = value
            with self.assertRaises(sheets.FeishuError):
                sh.check_append_space(2,2)
            del fake.cells[col,2]
        fake.cells[0,1],fake.cells[6,1] = 999,"QQ"
        with self.assertRaises(sheets.FeishuError):
            sheets.BusinessSheet(fake,group="old")
        self.assertEqual((fake.cells[0,1],fake.cells[6,1]),(999,"QQ"))

    def test_failed_new_workbook_does_not_block_old_and_unverified_write_is_not_acknowledged(self):
        self.connect_production_stores("A", "B")
        with jobs.database() as db:
            db.execute("UPDATE stores SET store_group='old' WHERE id='B'")
        shared.set_setting("feishu_url", "https://test.feishu.cn/sheets/NEW")
        shared.set_setting("feishu_old_url", "https://test.feishu.cn/sheets/OLD")
        for i,sid in enumerate(("A","B"), 1):
            jobs._intake_page({"id":sid,"name":sid}, [dict(self.item,id=i)],jobs._result())
        fake = FakeSheet()
        original = fake.resolve
        def resolve(url):
            if url.endswith("/NEW"):
                raise sheets.FeishuError("缺少新表权限")
            return original(url)
        fake.resolve = resolve
        real_confirm = sheets.BusinessSheet.confirm_order_rows
        def simulate_moved_row(sheet, added):
            fake.cells[0,max(added)] = ""
            real_confirm(sheet, added)
        with patch.object(sheets, "SheetClient", return_value=fake):
            with patch.object(sheets.BusinessSheet, "confirm_order_rows",simulate_moved_row):
                result = jobs.sync_feishu()
            self.assertEqual(result["exported"],0)
            self.assertTrue(any("新表权限" in e for e in result["errors"]))
            self.assertTrue(any("写后回读" in e for e in result["errors"]))
            self.assertEqual(jobs.list_orders("B")[0]["sheet_managed"],0)
            fake.cells[0,2] = "2"  # The platform subsequently makes the original write visible.
            retry = jobs.sync_feishu()
            self.assertEqual((retry["inserted"],retry["exported"]), (0,1))
            self.assertEqual(jobs.list_orders("B")[0]["sheet_managed"],1)

    def test_recover_chronological_gap_with_two_batches_unknown_outcome_and_purchase_cells(self):
        fake = FakeSheet()
        self.connect_production_stores("A")
        cols = {k:i for i,(k,_) in enumerate(sheets.FIELDS)}
        def intake(oid, stamp):
            jobs._intake_page(self.store, [dict(self.item,id=oid,createdAt=stamp)], jobs._result())
        intake(1,"2026-12-15T00:43:00Z")
        intake(100,"2026-12-16T00:00:00Z")
        with patch.object(sheets,"SheetClient",return_value=fake):
            self.assertEqual(jobs.sync_feishu("A")["inserted"],2)
            fake.cells[cols["purchase_spec"],3] = "手填规格"
            for i in range(89):
                intake(i+2,"2026-12-15T01:%02d:%02dZ" % divmod(i,60))
            with jobs.database() as db:
                db.execute("UPDATE wb_orders SET image_url='https://image.invalid/1' WHERE order_id NOT IN ('1','100')")
            args = dict(store_ids=["A"], business_day="2026-12-15", missing_only=True,
                        order_keys=[("A",str(i)) for i in range(2,91)])
            original = fake.request
            def fail_after_insert(path,*args):
                result = original(path,*args)
                if path.endswith("/insert_dimension_range"):
                    raise ValueError("插行已生效，回执丢失")
                return result
            with patch.object(fake,"request",side_effect=fail_after_insert):
                run = jobs.sync_feishu(**args)
            self.assertTrue(run["errors"])
            self.assertEqual(fake.cells[0,92],"100")
            self.assertEqual(fake.cells[cols["purchase_spec"],92],"手填规格")
            fake.cells[cols["purchase_spec"],88] = "人工临时填写"
            conflict = jobs.sync_feishu(**args)
            self.assertTrue(any("已有内容" in msg for msg in conflict["errors"]))
            self.assertEqual(fake.cells[cols["purchase_spec"],88],"人工临时填写")
            self.assertNotIn((0,3),fake.cells)
            del fake.cells[cols["purchase_spec"],88]
            fake.fail_write = True
            partial = jobs.sync_feishu(**args)
            self.assertTrue(partial["errors"])
            self.assertEqual(fake.cells[0,3],"2")
            self.assertEqual(fake.cells[0,77],"76")
            self.assertNotIn((0,78),fake.cells)
            def image_after_text(url):
                self.assertEqual(fake.cells[0,91],"90")
                return b"PNG","png"
            with patch.object(sheets,"image_bytes",side_effect=image_after_text):
                completed = jobs.sync_feishu(**args)
            self.assertEqual((completed["inserted"],completed["exported"],completed["errors"]), (14,89,[]))
            self.assertEqual([fake.cells[0,r] for r in range(2,93)], [str(i) for i in range(1,91)] + ["100"])
            self.assertEqual(fake.cells[cols["purchase_spec"],92],"手填规格")
            self.assertEqual(sum(p.endswith("/insert_dimension_range") for p in fake.endpoint_calls),1)
            self.assertEqual(jobs.sync_feishu(**args)["inserted"],0)

    def test_refuses_historical_insert_when_rows_between_anchors_are_not_order_keys(self):
        fake = FakeSheet()
        self.connect_production_stores("A")
        def add(oid, stamp):
            jobs._intake_page(self.store,[dict(self.item,id=oid,createdAt=stamp)],jobs._result())
        add(1,"2026-12-15T00:00:00Z")
        add(3,"2026-12-16T03:00:00Z")
        with patch.object(sheets,"SheetClient",return_value=fake):
            self.assertEqual(jobs.sync_feishu("A")["exported"],2)
            fake.cells = {(col,4 if row==3 else row):v for (col,row),v in fake.cells.items()}
            fake.cells[13,3] = "人工说明"
            before = dict(fake.cells)
            add(2,"2026-12-15T05:00:00Z")
            res = jobs.sync_feishu("A",business_day="2026-12-15",missing_only=True,order_keys=[("A","2")])
            self.assertTrue(any("锚点" in msg for msg in res["errors"]))
            self.assertEqual(before,fake.cells)
            self.assertFalse(any(p.endswith("/insert_dimension_range") for p in fake.endpoint_calls))


if __name__ == "__main__":
    unittest.main()
