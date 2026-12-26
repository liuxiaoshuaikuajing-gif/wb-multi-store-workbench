import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import shared
import workflow


class PurchaseClockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        storage = patch.object(shared, "DATA", Path(folder.name))
        storage.start()
        self.addCleanup(storage.stop)
        shared.init()
        self.activation = datetime(2026, 11, 30, 14, 0, tzinfo=workflow.CN)

    def tick_at(self, when):
        with patch.object(workflow, "datetime", wraps=datetime) as clock:
            clock.now.return_value = when
            workflow.purchase_tick()

    def test_activation_sets_next_slot_and_keeps_cutoff_across_restarts_and_changes(self):
        workflow.save_settings({"schedule_enabled": "1", "daily_time": "09:00"}, self.activation)
        first = workflow.purchase_status(self.activation)
        self.assertEqual(first["purchaseNextRun"], "2026-12-01T09:00:00+08:00")
        self.assertEqual(first["purchaseSince"], "2026-11-30T09:00:00.000+08:00")
        workflow.save_settings({"threshold": "44"}, self.activation + timedelta(minutes=1))
        self.assertEqual(workflow.purchase_status(self.activation), first)
        workflow.save_settings({"schedule_enabled": "0"}, self.activation)
        self.assertEqual(workflow.purchase_status(self.activation)["purchaseNextRun"], "")
        workflow.save_settings(
            {"schedule_enabled": "1", "daily_time": "08:00"}, self.activation + timedelta(days=2)
        )
        after = workflow.purchase_status(self.activation + timedelta(days=2))
        self.assertEqual(after["purchaseNextRun"], "2026-12-03T08:00:00+08:00")
        self.assertEqual(after["purchaseSince"], first["purchaseSince"])

    def test_missed_slot_waits_for_next_clock_and_keeps_old_cutoff(self):
        import orders_sync

        workflow.save_settings({"schedule_enabled": "1"}, self.activation)
        stores = [{"id": "formal", "sandbox": 0}, {"id": "test", "sandbox": 1}]
        with patch.object(shared, "stores", return_value=stores), \
             patch.object(workflow, "job", side_effect=lambda label, fn, key: fn()), \
             patch.object(workflow, "poll_costs") as costs, \
             patch.object(workflow, "_collect_for_reconcile", return_value={}) as wb, \
             patch.object(orders_sync, "sync_feishu", return_value={"errors":[]}) as export:
            self.tick_at(self.activation)
            wb.assert_not_called()
            costs.assert_called_once_with(["formal"])
            missed = datetime(2026, 12, 2, 7, 0, tzinfo=workflow.CN)
            self.tick_at(missed)
            self.tick_at(missed + timedelta(minutes=1))
            export.assert_not_called()
            self.assertEqual(workflow.purchase_status(missed)["purchaseNextRun"], "2026-12-02T09:00:00+08:00")
            self.tick_at(missed.replace(hour=9, second=18))
            self.tick_at(missed.replace(hour=9, second=59))
            export.assert_called_once_with(store_ids=["formal"], since_created="2026-11-30T09:00:00.000+08:00",
                                           reconcile=True, agent_id=None)
            self.assertEqual(shared.setting("last_daily_date"), "2026-12-02")
            self.assertEqual(workflow.purchase_status(missed.replace(hour=9))["purchaseNextRun"],
                             "2026-12-03T09:00:00+08:00")

    def test_fresh_activation_before_time_schedules_today(self):
        morning = self.activation.replace(hour=7)
        workflow.save_settings({"schedule_enabled": "1"}, morning)
        self.assertEqual(workflow.purchase_status(morning)["purchaseNextRun"], "2026-11-30T09:00:00+08:00")
        self.assertEqual(shared.setting("purchase_since"), "2026-11-29T09:00:00.000+08:00")

    def test_only_configured_minute_exports_per_scope_local_and_cost_jobs_never_export(self):
        import orders_sync

        for owner, at in ((None, "08:00"), (7, "09:00")):
            workflow.save_settings(
                {"schedule_enabled": "1", "daily_time": at, "cost_interval": "30",
                 "cost_schedule_enabled": "1", "cost_daily_time": "10:00"},
                self.activation, agent_id=owner,
            )
        shops = [
            {"id": "A", "sandbox": 0}, {"id": "B", "sandbox": 0, "owner_agent_id": 7},
            {"id": "C", "sandbox": 0, "owner_agent_id": 9}, {"id": "test", "sandbox": 1},
        ]
        actors = []
        def submit(label, fn, key):
            if label == "定时导入飞书 FBS 订单":
                actors.append(shared.current_actor()["parentId"])
            return fn()

        first = datetime(2026, 12, 1, 8, 0, tzinfo=workflow.CN)
        with patch.object(shared, "stores", return_value=shops), patch.object(workflow, "job", submit), \
             patch.object(workflow, "poll_costs") as costs, \
             patch.object(workflow, "_collect_for_reconcile", return_value={}) as collect, \
             patch.object(orders_sync, "sync_feishu", return_value={"inserted": 2, "moved": 3, "errors": []}) as export:
            self.tick_at(self.activation)
            self.tick_at(first - timedelta(seconds=1))
            export.assert_not_called()
            self.tick_at(first)
            self.assertEqual(actors, [None])
            self.tick_at(first + timedelta(minutes=30))
            self.assertEqual(collect.call_count, 2)
            self.assertEqual(export.call_count, 1)
            self.assertEqual(collect.call_args.args[0], "A")
            self.assertFalse(collect.call_args.args[-1])
            self.tick_at(first + timedelta(hours=1))
            self.assertEqual(actors, [None, 7])
            cost_runs = costs.call_count
            for minutes in (61, 75, 90, 120, 480, 950):
                self.tick_at(first + timedelta(minutes=minutes))
            self.assertGreater(costs.call_count, cost_runs)
            self.assertEqual(export.call_count, 2)
            self.assertEqual([(c.kwargs["store_ids"], c.kwargs["agent_id"]) for c in export.call_args_list],
                             [(["A"], None), (["B"], 7)])
            self.assertTrue(all(c.kwargs["reconcile"] for c in export.call_args_list))
            status = workflow.purchase_status(first + timedelta(minutes=60), agent_id=7)
            self.assertIn("补单 2", status["purchaseReconcileDetail"])
            self.assertIn("移动 3", status["purchaseReconcileDetail"])
            self.assertTrue(status["purchaseReconcileLastAt"])
            self.assertEqual(workflow.purchase_status(first, agent_id=9)["purchaseReconcileLastAt"], 0)

    def test_failed_import_does_not_replay_after_restart_credential_change_or_half_hour(self):
        import orders_sync

        now = datetime(2026, 12, 1, 9, 0, tzinfo=workflow.CN)
        workflow.save_settings(dict(schedule_enabled="1", feishu_recheck="legacy"), self.activation, agent_id=7)
        with patch.object(shared, "stores", return_value=[{"id":"B","owner_agent_id":7,"sandbox":0}]), \
             patch.object(workflow, "job", side_effect=lambda label, fn, key: fn()), \
             patch.object(workflow, "poll_costs"), patch.object(workflow, "_collect_for_reconcile", return_value={}), \
             patch.object(orders_sync, "sync_feishu", return_value={"inserted":2,"errors":["10014"]}) as export:
            with self.assertRaisesRegex(ValueError, "10014"):
                self.tick_at(now)
            self.assertFalse(shared.setting("last_daily_date", agent_id=7))
            self.assertEqual(workflow.purchase_status(now, 7)["purchaseNextRun"], "2026-12-02T09:00:00+08:00")
            shared.set_setting("feishu_recheck", "another", agent_id=7)
            for seconds in (15, 45, 900, 1800, 3600, 86399):
                self.tick_at(now + timedelta(seconds=seconds))
            self.assertEqual(export.call_count, 1)
            export.return_value = {"errors":[]}
            self.tick_at(now + timedelta(days=1))
            self.assertEqual(export.call_count, 2)
            self.assertEqual(shared.setting("last_daily_date", agent_id=7), "2026-12-02")

    def test_time_change_or_disabling_after_queuing_cancels_the_old_import(self):
        import orders_sync

        slot = datetime(2026, 12, 1, 9, 0, tzinfo=workflow.CN)
        workflow.save_settings({"schedule_enabled":"1"}, self.activation)
        with patch.object(orders_sync, "sync_feishu") as export:
            workflow.save_settings({"daily_time":"10:00"}, slot)
            workflow._daily_import(["A"], None, slot)
            self.assertFalse(shared.setting("last_daily_attempt"))
            def disable(*args, **kwargs):
                workflow.save_settings({"schedule_enabled":"0"}, slot.replace(hour=10))
                return ["A"], 0, 0
            with patch.object(workflow, "_collect_purchase_orders", side_effect=disable):
                workflow._daily_import(["A"], None, slot.replace(hour=10))
            export.assert_not_called()

    def test_reconcile_continues_after_store_failure_and_publishes_safe_scoped_result(self):
        import orders_sync

        workflow.save_settings({"schedule_enabled": "1"}, self.activation, agent_id=7)
        def collect(sid, *args):
            if sid == "BAD":
                raise ValueError("private-store XYZ order 1111")
            return {}

        with patch.object(workflow, "_collect_for_reconcile", side_effect=collect), \
             patch.object(orders_sync, "reconcile_feishu", create=True, return_value={
                 "inserted": 1, "moved": 0, "errors": ["private-sheet 2222, 10014"],
             }) as repair:
            with self.assertRaises(ValueError):
                workflow.reconcile_purchase(["BAD", "GOOD"], agent_id=7)
            self.assertEqual(repair.call_args.args[0], ["GOOD"])
            message = workflow.purchase_status(self.activation, agent_id=7)["purchaseReconcileDetail"]
            self.assertIn("WB", message)
            self.assertIn("App Secret", message)
            self.assertNotIn("private", message)
            self.assertNotIn("2222", message)
            self.assertEqual(workflow.purchase_status(self.activation)["purchaseReconcileDetail"], "")
            repair.reset_mock()
            with self.assertRaises(ValueError):
                workflow.reconcile_purchase(["BAD"], agent_id=7)
            repair.assert_not_called()

    def test_feishu_backlog_leaves_store_workers_available_without_duplicate_imports(self):
        workflow.init()
        queued, completed = [], []
        with patch.object(workflow.purchase_pool, "submit", side_effect=queued.append), \
                patch.object(workflow.pool, "submit", side_effect=lambda run: run()):
            try:
                for key in ("order-sync", "order-sync-agent-7", "feishu-agent-8"):
                    workflow.job("飞书任务", lambda k=key: completed.append(k), key)
                with self.assertRaises(workflow.JobBusy):
                    workflow.job("重复导入", lambda: None, "order-sync")
                workflow.job("普通任务", lambda: completed.append("interactive"), "store-action")
                self.assertEqual(completed, ["interactive"])
                self.assertEqual(len(queued), 3)
            finally:
                for run in queued:
                    run()
        self.assertEqual(len(completed), 4)

    def test_busy_job_does_not_block_other_tenants_or_cost_schedule(self):
        now = (self.activation + timedelta(days=1)).replace(hour=9)
        for owner in (None, 7):
            workflow.save_settings({"schedule_enabled": "1"}, self.activation, agent_id=owner)
        shops = [{"id": "root", "sandbox": 0}, {"id": "agent", "sandbox": 0, "owner_agent_id": 7}]
        busy = ["order-sync"]
        attempts = []
        def submit(label, fn, key):
            if key in busy:
                raise workflow.JobBusy("已有相同任务")
            attempts.append(key)
            if key.startswith("order-sync"):
                fn()

        with patch.object(shared, "stores", return_value=shops), patch.object(workflow, "job", submit), \
             patch.object(workflow, "reconcile_purchase"):
            self.tick_at(now)
            self.assertCountEqual(attempts, ["feishu", "order-sync-agent-7", "feishu-agent-7"])
            self.assertFalse(shared.setting("last_daily_attempt"))
            busy.clear()
            self.tick_at(now + timedelta(seconds=15))
            self.assertEqual(attempts[-1], "order-sync")
            self.assertTrue(shared.setting("last_daily_attempt"))

    def test_partial_sort_reports_separators_and_continuation_without_counting_errors(self):
        import orders_sync

        workflow.save_settings({"schedule_enabled": "1"}, self.activation)
        batch = {"inserted": 0, "moved": 8, "operations": 3, "blocked": 2, "remaining": True, "errors": []}
        with patch.object(workflow, "_collect_for_reconcile", return_value={}), \
             patch.object(orders_sync, "reconcile_feishu", return_value=batch):
            message = workflow.reconcile_purchase(["A"])
            self.assertIn("排序待续", message)
            self.assertIn("2 处时间倒序", message)
            self.assertIn("已确认 3 次移动", message)
            self.assertEqual(workflow.purchase_status()["purchaseReconcileDetail"], message)
            batch.update(remaining=False)
            final = workflow.reconcile_purchase(["A"])
            self.assertIn("2 处时间倒序", final)
            self.assertNotIn("排序待续", final)

    def test_reconcile_intake_enriches_only_new_orders_and_honors_old_store_cutoff(self):
        import orders_sync

        today = self.activation.replace(hour=0)
        now = int(today.timestamp())
        since = (today - timedelta(days=9)).isoformat()
        shared.set_setting("feishu_old_since", (today - timedelta(days=2)).date().isoformat(), agent_id=7)
        store = {"sandbox": 0, "owner_agent_id": 7, "id": "B", "store_group": "old"}
        with patch.object(shared, "store", return_value=store), patch.object(orders_sync, "_collect") as collect, \
             patch.object(orders_sync, "sync_statuses") as statuses, patch.object(orders_sync, "_photos") as photos, \
             patch.object(orders_sync, "_match_prices") as prices, patch.object(orders_sync, "sync_warehouses") as wh:
            workflow._collect_for_reconcile("B", now, since, 7)
            self.assertEqual(collect.call_args.kwargs["history_days"], 2)
            statuses.assert_called_once()
            prices.assert_not_called()
            photos.assert_not_called()
            def insert(_store, _now, result, history_days):
                result["inserted"] = 1
            collect.side_effect = insert
            workflow._collect_for_reconcile("B", now, since, 7)
            prices.assert_called_once()
            photos.assert_called_once()
            wh.assert_called_once()
            with self.assertRaises(ValueError):
                workflow._collect_for_reconcile("B", now, since, None)
            self.assertEqual(collect.call_count, 2)

    def test_same_workspace_cannot_run_two_schedulers_on_different_ports(self):
        import app

        with app.workspace_lock():
            with self.assertRaisesRegex(RuntimeError, "已有"):
                with app.workspace_lock():
                    self.fail("two schedulers acquired the same local database")
        with app.workspace_lock():
            pass

    def test_independent_daily_cost_schedule_and_overview_cost_summary(self):
        import base64
        import json
        import os
        import time
        from contextlib import closing
        import app
        import auth
        import orders_sync

        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
        tok_raw = base64.urlsafe_b64encode(
            json.dumps({"sid": "cost-s1", "acc": 1, "t": False, "s": 81662, "exp": int(time.time()) + 36000}).encode("utf-8")
        ).decode("ascii").rstrip("=")
        token = f"{hdr}.{tok_raw}.sig"

        with patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1"}), patch.object(
            shared, "_protect", side_effect=lambda data, decrypt=False: bytes(data)
        ):
            app.initialize()
            sid = shared.save_store("成本测试店", token, checked=True)

            # Configure daily cost schedule at 22:00 even with daily order import disabled
            morning = datetime(2026, 12, 10, 10, 0, tzinfo=workflow.CN)
            workflow.save_settings({"schedule_enabled": "0", "cost_schedule_enabled": "1", "cost_daily_time": "22:00"}, morning)
            st = workflow.purchase_status(morning)
            self.assertEqual("2026-12-10T22:00:00+08:00", st["costNextRun"])

            ran = []

            def inline_job(label, fn, key):
                ran.append((label, key))
                return fn()

            with patch.object(workflow, "job", inline_job), patch.object(
                orders_sync, "poll_costs", return_value={"costs_read": 3, "errors": []}
            ) as mock_poll:
                # Before 22:00: does not trigger
                self.tick_at(datetime(2026, 12, 10, 21, 55, tzinfo=workflow.CN))
                self.assertEqual([], ran)

                # After 22:00: triggers once for the day and records last_cost_sync_*
                self.tick_at(datetime(2026, 12, 10, 22, 1, tzinfo=workflow.CN))
                self.assertEqual(1, len(ran))
                self.assertEqual("定时拉取每日采购成本", ran[0][0])
                mock_poll.assert_called_once_with([sid])

                # Same slot does not trigger a second time
                self.tick_at(datetime(2026, 12, 10, 22, 30, tzinfo=workflow.CN))
                self.assertEqual(1, len(ran))

            st_after = workflow.purchase_status(datetime(2026, 12, 10, 22, 30, tzinfo=workflow.CN))
            self.assertEqual("2026-12-11T22:00:00+08:00", st_after["costNextRun"])
            self.assertGreater(st_after["costLastSync"], 0)
            self.assertIn("3", st_after["costLastDetail"])

            # Insert orders across two days (one valid filled, one unfilled, one canceled) and verify overview costSummary
            today_str = datetime.now(workflow.CN).date().isoformat()
            yest_str = (datetime.now(workflow.CN).date() - timedelta(days=1)).isoformat()
            with closing(shared.db()) as c, c:
                c.executemany(
                    """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,seller_price,order_amount,cost,cost_invalid,is_canceled)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    [
                        (sid, "c-1", "成本测试店", f"{today_str}T09:00:00+08:00", "100", "80", "30", 0, 0),  # ratio 30% >= 25% warn
                        (sid, "c-2", "成本测试店", f"{today_str}T10:00:00+08:00", "200", "150", None, 0, 0),  # pending cost
                        (sid, "c-3", "成本测试店", f"{yest_str}T11:00:00+08:00", "100", "90", "20", 0, 0),  # ratio 20% normal
                        (sid, "c-4", "成本测试店", f"{today_str}T12:00:00+08:00", "50", "50", "15", 0, 1),   # canceled excluded
                    ],
                )
            ov = app.overview(sid, start_date=yest_str, end_date=today_str)
            cs = ov["costSummary"]
            self.assertEqual(50.0, cs["totalCost"])
            self.assertEqual(30.0, cs["todayCost"])
            self.assertEqual(2, cs["filledCount"])
            self.assertEqual(1, cs["pendingCount"])
            self.assertEqual(1, cs["warningCount"])
            self.assertEqual(3, cs["orderCount"])
            # Ratio computed strictly over cost-filled+priced orders: (30 + 20) / (100 + 100) = 25.0%
            self.assertEqual(25.0, cs["costRatio"])
            self.assertEqual([today_str, yest_str], [r["day"] for r in cs["byDay"]])
            self.assertEqual(1, len(cs["byStore"]))
            self.assertEqual(30.0, cs["byStore"][0]["todayCost"])
            self.assertEqual(50.0, cs["byStore"][0]["cost"])
            self.assertFalse(cs["dateRange"]["custom"])

            # Independent cost date filter (single past day) overrides only costSummary while keeping period totals
            ov_yest = app.overview(
                sid, start_date=yest_str, end_date=today_str, cost_start_date=yest_str, cost_end_date=yest_str
            )
            self.assertEqual(3, ov_yest["period"]["orders"])
            cs_y = ov_yest["costSummary"]
            self.assertTrue(cs_y["dateRange"]["custom"])
            self.assertEqual(yest_str, cs_y["dateRange"]["startDate"])
            self.assertEqual(yest_str, cs_y["dateRange"]["endDate"])
            self.assertEqual(20.0, cs_y["totalCost"])
            self.assertEqual(30.0, cs_y["todayCost"])
            self.assertEqual([yest_str], [r["day"] for r in cs_y["byDay"]])
