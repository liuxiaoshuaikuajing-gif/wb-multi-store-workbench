"""Offline coverage for per-shop daily price batches. No live seller token is used."""

import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import discount_daily as daily
import shared


class DailyDiscountTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        scope = patch.object(shared, "DATA", Path(tmp.name))
        scope.start()
        self.addCleanup(scope.stop)
        shared.init()
        daily.init()
        self.shops = {
            i: dict(id=i, name=i, sandbox=0, readonly=0, scopes=10, expires=4_000_000_000)
            for i in ("A", "B", "C", "R", "S")
        }
        self.shops["R"]["readonly"] = 1
        self.shops["S"]["sandbox"] = 1
        with daily.database() as c:
            for s in self.shops.values():
                c.execute(
                    """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                             VALUES(:id,:name,X'00',:sandbox,:readonly,:scopes,:expires,0)""",
                    s,
                )
        self.patch(shared, "store", lambda sid: self.shops[sid])
        self.catalog = {
            "A": [
                [
                    {"nmId": 1, "vendorCode": "ABC-1"},
                    {"nmId": 2, "vendorCode": "XABC-2"},
                    {"nmId": 3, "vendorCode": "abc-3"},
                    {"nmId": 4, "vendorCode": "ABC-4"},
                ],
                [
                    {"nmId": 5, "vendorCode": "ABC-5"},
                    {"nmId": 6, "vendorCode": "NEW-6"},
                    {"nmId": 7, "vendorCode": "ABC-7"},
                    {"nmId": 1, "vendorCode": "ABC-1"},
                ],
            ],
            "B": [[{"nmId": 1, "vendorCode": "ABC-1"}]],
            "C": [[]],
        }
        self.prices = {
            "A": {1: ["ABC-1", 10], 4: ["ABC-4", 49], 5: ["OTHER-5", 15], 6: ["NEW-6", 0]},
            "B": {1: ["ABC-1", 20]},
        }
        self.pages = []
        self.held = {"A": {}, "B": {}}
        self.history_errors = {}
        self.history_task = "dynamic"
        self.task_discounts = {}
        self.raw_price = 110
        self.price_fields = {}
        self.calls = []
        self.writes = []
        self.fail_cursor = False
        self.lost_response = False
        self.at = int(datetime(2030, 1, 1, 12, 0, tzinfo=daily.CN).timestamp())
        self.patch(daily.wb_ops, "products", self.page)
        self.patch(daily.wb_ops, "wb", self.api)

    def patch(self, obj, key, value):
        p = patch.object(obj, key, value)
        p.start()
        self.addCleanup(p.stop)

    def page(self, store, limit, cursor):
        sid = store["id"]
        self.pages.append((sid, cursor))
        idx = cursor["nmID"] if cursor else 0
        if self.fail_cursor and idx:
            self.fail_cursor = False
            raise OSError("模拟分页超时")
        items = self.catalog[sid][idx]
        return {
            "items": items,
            "cursor": (
                {"updatedAt": "2030-01-01", "nmID": idx + 1} if idx + 1 < len(self.catalog[sid]) else None
            ),
        }

    def api(self, s, area, path, method="GET", body=None):
        sid = s["id"]
        self.calls.append((sid, path, body))
        if path == "/api/v2/list/goods/filter":
            return {
                "data": {
                    "listGoods": [
                        {
                            "nmID": n,
                            "vendorCode": self.prices[sid][n][0],
                            "discount": self.prices[sid][n][1],
                            "sizes": [{"sizeID": n, "price": self.raw_price}],
                            "currencyIsoCode4217": "CNY",
                            **self.price_fields.get((sid, n), {}),
                        }
                        for n in body["nmList"]
                        if n in self.prices[sid]
                    ]
                }
            }
        if path == "/api/v2/upload/task":
            self.assertTrue(
                all(r["discount"] in (25, 49) and set(r) == {"nmID", "discount"} for r in body["data"])
            )
            requested = {r["nmID"]: r["discount"] for r in body["data"]}
            self.assertEqual(len(requested), len(body["data"]))
            task = 123 + len(self.writes)
            self.task_discounts[sid, task] = requested
            self.writes.append((sid, requested))
            if self.lost_response:
                raise shared.WBError("响应丢失")
            return {"data": {"id": task}}
        if path.startswith("/api/v2/quarantine/goods?"):
            offset = int(path.split("offset=")[1])
            return {
                "data": {"quarantineGoods": list(self.held.get(sid, {}).values())[offset : offset + 1000]}
            }
        if path.startswith("/api/v2/history/tasks?"):
            task = int(path.split("uploadID=")[1]) if self.history_task == "dynamic" else self.history_task
            return {"data": {"uploadID": task, "status": 5 if self.history_errors else 1}}
        if path.startswith("/api/v2/history/goods/task?"):
            requested = self.task_discounts.get((sid, int(path.split("uploadID=")[1])))
            return {
                "data": {
                    "historyGoods": [
                        {
                            "nmID": n,
                            "status": 3,
                            "discount": requested[n] if requested is not None else 49,
                            "errorText": e,
                            "vendorCode": self.prices[sid][n][0],
                            "price": None,
                            "currencyIsoCode4217": "CNY",
                        }
                        for n, e in self.history_errors.items()
                        if requested is None or n in requested
                    ]
                }
            }
        raise AssertionError(path)

    def save(self, ids, values=None, enabled=True):
        if values is None:
            values = ["ABC-", "NEW-"]
        return daily.save_rules(ids, {"prefixes": values, "enabled": enabled, "time": "10:00"})

    def run_day(self, sid="A", offset=0):
        daily.process_store(sid, lambda: self.at + offset)

    def states(self, sid):
        return {r["nm"]: r["state"] for r in daily.results(sid)}

    def test_bulk_atomic_targets_empty_prefix_and_preview(self):
        self.assertEqual(daily.rule(self.shops["A"])["prefixes"], [])
        self.assertEqual(daily.rule(self.shops["A"])["enabled"], False)
        for ids in (["A", "R"], ["A", "S"], ["A", "missing"], []):
            with self.assertRaises(ValueError):
                self.save(ids)
            self.assertFalse(daily.rule(self.shops["A"])["enabled"])
        with self.assertRaises(ValueError):
            self.save(["A"], ["", "   "])
        self.assertEqual(self.save(["A", "B", "A"]), {"count": 2})
        self.assertFalse(daily.rule(self.shops["C"])["enabled"])
        self.assertEqual({r["id"] for r in daily.all_rules()}, {"A", "B", "C", "R"})
        p = daily.preview(self.shops["A"], ["ABC-", "ABC-1"])
        self.assertEqual([r["nmId"] for r in p["items"]], [1, 4, 5, 7])
        sample = {r["nmId"]: r for r in p["items"]}
        self.assertEqual((sample[1]["currentDiscount"], sample[1]["nextDiscount"]), (10, 25))
        self.assertTrue(sample[4]["stepNote"])
        self.assertTrue(sample[5]["stepNote"])
        self.assertTrue(sample[7]["stepNote"])
        self.assertFalse(self.writes)
        self.assertEqual(daily.preview(self.shops["A"], [])["scanned"], 0)
        self.save(["A"], [], False)
        self.run_day()
        self.assertFalse(self.writes)

    def test_once_each_day_prefixes_existing_items_repeat_and_returned_receipts(self):
        self.save(["A", "B"])
        self.run_day(offset=-3 * 3600)
        self.assertFalse(self.pages)
        self.run_day()
        self.run_day("B")
        self.assertEqual(self.writes, [("A", {1: 25, 6: 25}), ("B", {1: 25})])
        self.assertEqual(
            self.states("A"), {1: "已受理", 4: "已生效", 5: "已跳过", 6: "已受理", 7: "待下次核价"}
        )
        self.run_day(offset=600)
        self.assertEqual(len(self.writes), 2)
        self.prices["A"][1][1] = self.prices["A"][6][1] = 25
        self.run_day(offset=1000)
        self.assertEqual(self.states("A")[1], "阶段折扣已生效")
        self.assertFalse(daily.review_results("A"))
        daily.init()  # The next scheduled run must use the durable, verified first step.
        self.run_day(offset=22 * 3600 - 1)
        self.assertEqual(len(self.writes), 2)
        self.run_day(offset=86400)
        self.assertEqual(self.writes[-1], ("A", {1: 49, 6: 49}))
        self.prices["A"][1][1] = self.prices["A"][6][1] = 49
        self.run_day(offset=86400 + 600)
        self.assertEqual(self.states("A")[1], "已生效")
        self.assertEqual(self.states("A")[6], "已生效")
        self.assertEqual(len(self.writes), 3)
        self.assertEqual(self.states("C"), {})

    def test_network_resume_candidate_pages_and_uncertain_submission(self):
        self.save(["A"])
        self.fail_cursor = True
        self.run_day()
        self.assertFalse(self.writes)
        self.assertEqual(daily.rule(self.shops["A"])["last"]["phase"], "扫描中")
        self.lost_response = True
        self.run_day(offset=305)
        self.assertEqual(self.writes, [("A", {1: 25, 6: 25})])
        self.assertEqual(len([cursor for sid, cursor in self.pages if cursor is None]), 1)
        self.run_day(offset=800)
        self.run_day(offset=86400)
        self.assertEqual(self.writes, [("A", {1: 25, 6: 25})])
        self.assertEqual(self.states("A")[1], "待人工核对")
        with self.assertRaises(ValueError):
            daily.release(self.shops["B"], 1)
        daily.release(self.shops["A"], 1)
        self.lost_response = False
        self.run_day(offset=2 * 86400)
        self.assertEqual(self.writes[-1], ("A", {1: 25}))

    def test_existing_discounts_select_different_targets_in_same_wb_batch(self):
        existing = (0, 24, 25, 48, 49, 50, 100)
        self.catalog["A"] = [[{"nmId": n, "vendorCode": "ABC-" + str(n)} for n in range(1, 8)]]
        self.prices["A"] = {n: ["ABC-" + str(n), v] for n, v in enumerate(existing, 1)}
        self.price_fields["A", 7] = {"sizes": [{"sizeID": 7, "price": 110, "discountedPrice": 0}]}
        self.save(["A"], ["ABC-"])
        self.run_day()
        self.assertEqual(self.writes, [("A", {1: 25, 2: 25, 3: 49, 4: 49, 6: 49, 7: 49})])
        self.assertEqual(self.states("A")[5], "已生效")
        self.assertEqual(
            {r["nm"]: r["target_discount"] for r in daily.results("A") if r["state"] == "已受理"},
            self.writes[0][1],
        )
        for nm, target in ((1, 25), (3, 49)):
            self.held["A"][nm] = dict(self.hold(nm, target), oldDiscount=existing[nm - 1])
            self.history_errors[nm] = "Price Quarantine"
        self.run_day(offset=600)
        self.assertEqual(
            {r["nm"]: r["review_info"]["matchesIntent"] for r in daily.review_results("A")},
            {1: True, 3: True},
        )

    def test_next_scheduled_run_restores_a_discount_raised_in_wb(self):
        self.save(["A"], ["ABC-4"])
        self.run_day()
        self.assertEqual(self.states("A")[4], "已生效")
        self.assertEqual(self.writes, [])

        self.prices["A"][4][1] = 60
        self.prices["A"][6][1] = 60  # Outside the configured prefix.
        sample = daily.preview(self.shops["A"], ["ABC-4"])["items"][0]
        self.assertEqual((sample["currentDiscount"], sample["nextDiscount"]), (60, 49))
        self.run_day(offset=86400)
        self.assertEqual(self.writes, [("A", {4: 49})])
        self.assertEqual(self.states("A")[4], "已受理")

        self.prices["A"][4][1] = 49
        self.run_day(offset=86400 + 600)
        self.assertEqual(self.states("A")[4], "已生效")
        self.run_day(offset=2 * 86400)
        self.assertEqual(len(self.writes), 1)

    def test_unconfirmed_intermediate_or_mismatched_net_cannot_advance(self):
        self.save(["A"], ["ABC-1"])
        self.run_day()
        self.run_day(offset=86400)
        self.assertEqual(self.writes, [("A", {1: 25})])
        self.prices["A"][1][1] = 25
        self.price_fields["A", 1] = {"sizes": [{"sizeID": 1, "price": 110, "discountedPrice": 80}]}
        self.run_day(offset=2 * 86400)
        self.assertEqual(self.writes, [("A", {1: 25})])
        self.assertEqual(self.states("A")[1], "审查需核对")
        self.price_fields["A", 1]["sizes"][0]["discountedPrice"] = 82.5
        self.run_day(offset=2 * 86400 + 600)
        self.assertEqual(self.states("A")[1], "阶段折扣已生效")
        self.run_day(offset=3 * 86400)
        self.assertEqual(self.writes, [("A", {1: 25}), ("A", {1: 49})])

    def test_changing_rules_stops_an_already_confirmed_intermediate(self):
        for sid in ("A", "B"):
            self.save([sid], ["ABC-1"])
            self.run_day(sid)
            self.prices[sid][1][1] = 25
            self.run_day(sid, offset=600)
            self.assertEqual(self.states(sid)[1], "阶段折扣已生效")
        self.save(["A"], ["ABC-2"])
        self.save(["B"], ["ABC-1"], False)
        self.run_day(offset=86400)
        self.run_day("B", offset=86400)
        self.assertEqual(self.writes, [("A", {1: 25}), ("B", {1: 25})])

    def test_invalid_currency_and_incomplete_size_prices_do_not_start_step(self):
        self.save(["A"])
        self.price_fields["A", 1] = {"currencyIsoCode4217": "RUB"}
        self.price_fields["A", 6] = {"sizes": [{"sizeID": 1, "price": 100}, {"sizeID": 2}]}
        self.run_day()
        self.assertFalse(self.writes)
        for nm in (1, 6):
            self.assertEqual(self.states("A")[nm], "待下次核价")

    def hold(self, nm, discount=49):
        return {
            "nmID": nm,
            "newPrice": 110,
            "oldPrice": 110,
            "newDiscount": discount,
            "oldDiscount": 10,
            "currencyIsoCode4217": "CNY",
        }

    def test_empty_quarantine_envelope_and_malformed_replies(self):
        for payload in ({"error": False, "data": None, "errorText": ""}, {"data": {"quarantineGoods": []}}):
            with patch.object(daily.wb_ops, "wb", return_value=payload):
                self.assertEqual(daily.price_review.quarantine(self.shops["A"], [1]), {})
        for payload in (
            {"data": None},
            {"error": False},
            {"error": True, "data": None},
            {"error": False, "data": None, "errorText": "failed"},
            {"error": False, "data": {}},
            {"data": {"quarantineGoods": None}},
        ):
            with patch.object(daily.wb_ops, "wb", return_value=payload), self.assertRaises(ValueError):
                daily.price_review.quarantine(self.shops["A"], [1])

    def test_quarantine_readback_keeps_store_scope_and_confirms_only_live_catalog(self):
        self.save(["A"])
        self.run_day()
        self.history_errors[1] = "Price Quarantine"
        self.held["A"][1] = self.hold(1, 25)
        self.run_day(offset=400)
        record = daily.review_results("A")[0]
        self.assertEqual(record["state"], "价格审查中")
        self.assertTrue(record["review_info"]["matchesIntent"])
        self.assertEqual(record["task"], 123)
        self.assertFalse(daily.review_results("B"))
        self.save(["A"], [], False)
        self.run_day(offset=86400)
        self.assertEqual(len(self.writes), 1)
        del self.held["A"][1]
        record = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(record["state"], "审查已结束")
        self.assertFalse(record["review_info"]["active"])
        self.prices["A"][1][1] = 25
        self.run_day(offset=90000)
        self.assertEqual(self.states("A")[1], "阶段折扣已生效")
        self.assertEqual(len(self.writes), 1)

    def test_conflicting_quarantine_and_preexisting_change(self):
        self.held["A"][6] = self.hold(6)
        self.save(["A"])
        self.run_day()
        self.assertEqual(self.writes, [("A", {1: 25})])
        self.assertEqual(self.states("A")[6], "已跳过")
        self.held["A"][1] = self.hold(1, 25)
        record = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(record["state"], "审查需核对")
        self.assertFalse(record["review_info"]["matchesIntent"])
        self.history_errors[1] = "Price Quarantine"
        self.held["A"][1]["newPrice"] = 120
        record = daily.recheck_review(self.shops["A"], 1)
        self.assertFalse(record["review_info"]["matchesIntent"])
        self.held["A"][1] = self.hold(1, 40)
        record = daily.recheck_review(self.shops["A"], 1)
        self.assertFalse(record["review_info"]["matchesIntent"])
        self.assertEqual(len(self.writes), 1)

    def test_legacy_quarantine_and_pagination(self):
        with daily.database() as c:
            c.execute(
                "CREATE TABLE listings(store_id TEXT,nm INTEGER,vendor TEXT,stage TEXT,task INTEGER,detail TEXT,updated INTEGER)"
            )
            c.execute("INSERT INTO listings VALUES('A',1,'ABC-1','折扣失败',123,'Price Quarantine',100)")
        daily.init()
        daily.init()
        self.assertFalse(daily.rule(self.shops["A"])["enabled"])
        self.held["A"] = {n: self.hold(n) for n in range(2, 1002)}
        self.raw_price = 255
        self.prices["A"][1][1] = 0
        self.held["A"][1] = dict(
            self.hold(1, 49), newPrice=None, oldPrice=255, oldDiscount=0, priceDiff=-124.95
        )
        self.history_errors[1] = "Price Quarantine"
        self.history_task = None
        self.run_day()
        self.assertEqual(daily.review_results("A")[0]["state"], "审查需核对")
        self.history_task = 123
        self.run_day(offset=3700)
        record = daily.review_results("A")[0]
        self.assertEqual(record["state"], "价格审查中")
        self.assertEqual(record["target_discount"], 49)
        self.assertEqual(record["review_info"]["effectiveNewBase"], 255)
        self.assertTrue(record["review_info"]["matchesIntent"])
        self.assertTrue(any(path.endswith("offset=1000") for _, path, _ in self.calls))
        self.save(["A"], ["ABC-1"])
        self.run_day(offset=86400)
        self.assertFalse(self.writes)

    def test_sparse_review_matches_difference_then_rechecks_before_release(self):
        self.prices["A"][1][1] = 0
        self.raw_price = 255
        self.save(["A"])
        self.run_day()
        self.history_errors[1] = "New price is in the Price Quarantine"
        self.held["A"][1] = dict(
            self.hold(1, 25), newPrice=None, oldPrice=255, oldDiscount=0, priceDiff=-63.75
        )
        row = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(row["state"], "价格审查中")
        self.assertIsNone(row["review_info"]["newPrice"])
        self.assertEqual(row["review_info"]["effectiveNewBase"], 255)
        self.held["A"][1]["priceDiff"] = -124.5
        row = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(row["state"], "审查需核对")
        del self.held["A"][1]
        self.assertEqual(daily.recheck_review(self.shops["A"], 1)["state"], "审查已结束")
        self.held["A"][1] = self.hold(1)
        with self.assertRaises(ValueError):
            daily.release(self.shops["A"], 1)
        del self.held["A"][1]
        daily.recheck_review(self.shops["A"], 1)
        daily.release(self.shops["A"], 1)
        self.assertEqual(self.states("A")[1], "已人工核对")
        self.assertEqual(len(self.writes), 1)

    def test_size_rows_compare_economic_changes_and_distinct_sizes(self):
        self.save(["A"])
        self.run_day()
        first = dict(self.hold(1, 25), sizeID=77, techSizeName="M")
        second = dict(self.hold(1, 25), sizeID=78, techSizeName="L")
        self.held["A"] = {"M": first, "duplicate": dict(first), "L": second}
        self.history_errors[1] = "Price Quarantine"
        row = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(row["review_info"]["sizeCount"], 2)
        self.assertTrue(row["review_info"]["matchesIntent"])
        second["newDiscount"] = 50
        row = daily.recheck_review(self.shops["A"], 1)
        self.assertTrue(row["review_info"]["ambiguous"])
        self.assertFalse(row["review_info"]["matchesIntent"])

    def test_legacy_tasks_are_checked_in_fair_batches_and_cached(self):
        self.history_task = "dynamic"
        self.save(["A"], [], False)
        with daily.database() as c:
            for nm in range(50, 61):
                vendor = "ABC-" + str(nm)
                c.execute(
                    """INSERT INTO discount_items(store_id,nm,vendor,day,state,task,updated,review_evidence)
                             VALUES('A',?,?,'','价格审查中',?,0,1)""",
                    (nm, vendor, 1000 + nm),
                )
                self.prices["A"][nm] = [vendor, 10]
                self.held["A"][nm] = self.hold(nm)
                self.history_errors[nm] = "Price Quarantine"
        for offset in (0, 35, 70):
            self.run_day(offset=offset)
        records = daily.review_results("A")
        self.assertEqual(len(records), 11)
        self.assertTrue(all(record["review_info"]["matchesIntent"] for record in records))
        self.run_day(offset=400)
        calls = [path for _, path, _ in self.calls if path.startswith("/api/v2/history/tasks?")]
        self.assertEqual(len(calls), 11)
        self.assertEqual(len(set(calls)), 11)
        self.assertFalse(self.writes)

    def test_catalog_price_changed_after_direct_application(self):
        self.prices["A"][1][1] = 30
        self.save(["A"])
        self.run_day()
        self.prices["A"][1][1] = 49
        self.raw_price = 120
        self.run_day(offset=400)
        self.assertEqual(self.states("A")[1], "审查需核对")
        self.raw_price = 110
        record = daily.recheck_review(self.shops["A"], 1)
        self.assertEqual(record["state"], "已生效")
        self.assertEqual(len(self.writes), 1)

    def test_saved_rules_remove_queued_prefix_before_write(self):
        self.save(["A"])
        self.fail_cursor = True
        self.run_day()
        self.save(["A"], ["NEW-"])
        self.run_day(offset=400)
        self.assertEqual(self.writes, [("A", {6: 25})])
        self.assertEqual(self.states("A")[1], "已跳过")

    def test_midnight_during_price_check_does_not_send_yesterdays_step(self):
        self.save(["A"], ["ABC-1"])
        moment = [int(datetime(2030, 1, 1, 23, 59, 58, tzinfo=daily.CN).timestamp())]
        original = daily.wb_ops.wb

        def past_midnight(store, area, path, method="GET", body=None):
            response = original(store, area, path, method, body)
            if path.startswith("/api/v2/quarantine/goods?"):
                moment[0] += 5
            return response

        with patch.object(daily.wb_ops, "wb", past_midnight):
            daily.process_store("A", lambda: moment[0])
        self.assertEqual(self.writes, [])
        self.run_day(offset=86400)
        self.assertEqual(self.writes, [("A", {1: 25})])
        self.prices["A"][1][1] = 25
        self.run_day(offset=86400 + 600)
        self.assertEqual(self.states("A")[1], "阶段折扣已生效")
        self.assertEqual(len(self.writes), 1)

    def test_same_tick_targets_all_selected_shops_and_same_shop_cannot_submit_twice(self):
        self.save(["A", "B"])
        with patch.object(daily.time, "time", return_value=self.at), patch.object(
            daily._workers, "submit"
        ) as submit:
            try:
                daily.tick()
                daily.tick()
                self.assertEqual({call.args[1] for call in submit.call_args_list}, {"A", "B"})
                self.assertEqual(submit.call_count, 2)
            finally:
                daily._active.difference_update({"A", "B"})
        entered, finish = threading.Event(), threading.Event()
        original = daily.wb_ops.wb

        def blocked(store, area, path, method="GET", body=None):
            if path == "/api/v2/upload/task":
                entered.set()
                if not finish.wait(5):
                    raise AssertionError("timed out waiting for concurrent check")
            return original(store, area, path, method, body)

        with patch.object(daily.wb_ops, "wb", blocked):
            first = threading.Thread(target=self.run_day)
            first.start()
            try:
                self.assertTrue(entered.wait(5))
                self.run_day()
                self.assertFalse(self.writes)
            finally:
                finish.set()
                first.join(6)
            self.assertEqual(self.writes, [("A", {1: 25, 6: 25})])

    def test_multi_separator_prefixes_same_day_reschedule_run_now_and_batch_release(self):
        # 1. Splitting on Chinese dunhao, commas, semicolons, and newlines.
        self.assertEqual(
            daily.prefixes("AI-12.1、AI-12.2, AI-12.3，AI-12.4；AI-12.5;AI-12.7\nAI-12.1"),
            ["AI-12.1", "AI-12.2", "AI-12.3", "AI-12.4", "AI-12.5", "AI-12.7"],
        )

        # 2. First save with bad prefix matches 0 and completes today; fixing prefix resets today's run.
        morning_dt = datetime(2030, 1, 1, 9, 0, tzinfo=daily.CN)
        now_dt = datetime(2030, 1, 1, 12, 0, tzinfo=daily.CN)
        daily._save_rules(["A"], {"prefixes": ["NOMATCH-"], "enabled": True, "time": "10:00"}, True, now=morning_dt)
        self.run_day("A")
        self.assertEqual(self.writes, [])
        self.assertEqual(daily.rule(self.shops["A"])["last"]["phase"], "完成")
        self.assertEqual(daily.rule(self.shops["A"])["last"]["matched"], 0)

        res = daily._save_rules(["A"], {"prefixes": ["ABC-、NEW-"], "enabled": True, "time": "12:00"}, True, now=now_dt)
        self.assertEqual(res["rescheduled"], 1)
        self.run_day("A")
        self.assertEqual(self.writes, [("A", {1: 25, 6: 25})])
        self.assertEqual(daily.rule(self.shops["A"])["last"]["submitted"], 2)

        # 2b. Enabling at 12:00 with 10:00 sets first_day to tomorrow; rescheduling to 15:00 today brings first_day back to today.
        daily._save_rules(["C"], {"prefixes": ["ABC-"], "enabled": True, "time": "10:00"}, True, now=now_dt)
        self.assertEqual(daily.rule(self.shops["C"])["firstDay"], "2030-01-02")
        daily._save_rules(["C"], {"prefixes": ["ABC-"], "enabled": True, "time": "15:00"}, True, now=now_dt)
        self.assertEqual(daily.rule(self.shops["C"])["firstDay"], "2030-01-01")

        # 3. run_now runs even before run_time, and skips items already handled today.
        daily._save_rules(["B"], {"prefixes": ["ABC-"], "enabled": True, "time": "23:00"}, True, now=now_dt)
        with patch.object(daily, "tick"):
            daily.run_now(["B"], now=now_dt)
        self.run_day("B")
        self.assertEqual(self.writes[-1], ("B", {1: 25}))

        # 4. Batch-release only clears task-less 待人工核对 items, leaving active tasked items intact.
        with daily.database() as c:
            c.execute(
                "INSERT INTO discount_items(store_id,nm,vendor,day,state,task,updated) VALUES('A',900,'ABC-900','2026-12-01','待人工核对',NULL,0)"
            )
            c.execute(
                "INSERT INTO discount_items(store_id,nm,vendor,day,state,task,updated) VALUES('A',901,'ABC-901','2026-12-01','待人工核对',999,0)"
            )
        out = daily.release_pending("A")
        self.assertEqual(out["released"], 1)
        st = self.states("A")
        self.assertEqual((st[900], st[901]), ("已人工核对", "待人工核对"))


if __name__ == "__main__":
    unittest.main()
