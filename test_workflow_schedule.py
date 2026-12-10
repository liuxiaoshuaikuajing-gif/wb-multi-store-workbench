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

    def test_missed_slot_catches_up_once_before_next_clock_and_excludes_sandbox(self):
        workflow.save_settings({"schedule_enabled": "1"}, self.activation)
        called = []

        def inline_job(label, fn, key):
            called.append(key)
            fn()

        stores = [{"id": "formal", "sandbox": 0}, {"id": "test", "sandbox": 1}]
        with patch.object(shared, "stores", return_value=stores), patch.object(
            workflow, "job", inline_job
        ), patch.object(workflow, "sync", return_value="OK") as sync, patch.object(
            workflow, "poll_costs"
        ) as costs:
            self.tick_at(self.activation)
            self.assertNotIn("order-sync", called)
            costs.assert_called_once_with(["formal"])
            missed = datetime(2026, 12, 2, 7, 0, tzinfo=workflow.CN)
            self.tick_at(missed)
            self.tick_at(missed + timedelta(minutes=1))
            sync.assert_called_once_with(["formal"], since_created="2026-11-30T09:00:00.000+08:00")
            self.assertEqual(shared.setting("last_daily_date"), "2026-12-01")
            self.tick_at(missed.replace(hour=9))
            self.assertEqual(sync.call_count, 2)

    def test_fresh_activation_before_time_schedules_today(self):
        morning = self.activation.replace(hour=7)
        workflow.save_settings({"schedule_enabled": "1"}, morning)
        self.assertEqual(workflow.purchase_status(morning)["purchaseNextRun"], "2026-11-30T09:00:00+08:00")
        self.assertEqual(shared.setting("purchase_since"), "2026-11-29T09:00:00.000+08:00")

    def test_same_workspace_cannot_run_two_schedulers_on_different_ports(self):
        import app

        with app.workspace_lock():
            with self.assertRaisesRegex(RuntimeError, "已有"):
                with app.workspace_lock():
                    self.fail("two schedulers acquired the same local database")
        with app.workspace_lock():
            pass
