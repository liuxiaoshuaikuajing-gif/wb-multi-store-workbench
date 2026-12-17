"""Unit tests for seller balance snapshots, day-over-day delta, cooldowns, and RBAC."""

import base64
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import app
import auth
import orders_sync
import shared
import wb_finance


def _make_token(sid, *, scopes=(1 << 13) | (1 << 4), sandbox=False, exp_offset=36000):
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    payload = {"sid": sid, "acc": 2 if sandbox else 1, "t": sandbox, "s": scopes, "exp": int(time.time()) + exp_offset}
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{raw}.sig"


class FinanceBalanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (
            patch.object(shared, "DATA", Path(self.tmp.name)),
            patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1"}),
            patch.object(shared, "_protect", side_effect=lambda data, decrypt=False: bytes(data)),
        ):
            p.start()
            self.addCleanup(p.stop)
        app.initialize()
        with wb_finance._BACKOFF_LOCK:
            wb_finance._STORE_BACKOFF.clear()
        self.sid1 = shared.save_store("店A", _make_token("shop-a"), checked=True)
        self.sid2 = shared.save_store("店B", _make_token("shop-b"), checked=True)
        self.sid_sandbox = shared.save_store("沙盒店", _make_token("shop-sbx", sandbox=True), checked=True)

    def test_amount_parsing_minor_units_and_decimals(self):
        self.assertEqual(4560.55, wb_finance.parse_balance_amount(456055))
        self.assertEqual(0.0, wb_finance.parse_balance_amount(0))
        self.assertEqual(-123.45, wb_finance.parse_balance_amount(-12345))
        self.assertEqual(10196.21, wb_finance.parse_balance_amount(10196.21))
        self.assertEqual(6964.61, wb_finance.parse_balance_amount("696461"))
        self.assertEqual(6964.61, wb_finance.parse_balance_amount("6964.61"))

    def test_refresh_yesterday_delta_comparable_baseline_and_cooldown(self):
        today = datetime.now(wb_finance.BJ).date()
        yest = today - timedelta(days=1)
        store_a = shared.store(self.sid1)
        wb_finance._record_snapshot(
            store_a,
            yest.isoformat(),
            {"currency": "CNY", "current": 4000.00, "forWithdraw": 1000.00},
            now=int(time.time()) - 86400,
        )

        calls = []

        def fake_wb(store, area, path, method="GET", body=None):
            calls.append((store["id"], area, path))
            if store["id"] == self.sid1:
                return {"currency": "CNY", "current": 523456, "for_withdraw": 210000}
            return {"currency": "CNY", "current": 300000, "for_withdraw": 50000}

        with patch.object(shared, "wb", side_effect=fake_wb):
            res = app.post_api("balances/refresh", {"force": True}, user=auth.local_bootstrap_admin())
            self.assertEqual(2, res["totalStores"])
            self.assertEqual(2, res["updated"])
            self.assertEqual([], res["errors"])

            # Immediate second forced refresh within 70s cooldown skips WB calls cleanly
            res2 = app.post_api("balances/refresh", {"force": True}, user=auth.local_bootstrap_admin())
            self.assertEqual(0, res2["attempted"])
            self.assertEqual(2, res2["skippedCooldown"])
            self.assertEqual(2, len(calls))

        ov = app.overview("", start_date=today.isoformat(), end_date=today.isoformat())
        bal = ov["balanceSummary"]
        # Store A (5234.56) + Store B (3000.00) = 8234.56; Store A alone has yesterday baseline (4000.00 -> +1234.56)
        self.assertEqual(8234.56, bal["totalCurrent"])
        self.assertEqual(2600.00, bal["totalForWithdraw"])
        self.assertEqual(1234.56, bal["delta"])
        self.assertEqual(4000.00, bal["yesterdayTotal"])
        self.assertEqual(1, bal["comparedStores"])
        self.assertEqual(2, bal["coveredStores"])
        self.assertFalse(bal["needsSync"])

        # Removed store drops out of overview balance summary
        shared.remove_store(self.sid2, 1)
        ov_after = app.overview("", start_date=today.isoformat(), end_date=today.isoformat())
        self.assertEqual(5234.56, ov_after["balanceSummary"]["totalCurrent"])
        self.assertEqual(1, ov_after["balanceSummary"]["totalStores"])

    def test_429_backoff_and_rbac_isolation(self):
        admin = auth.setup_admin("boss", "secret-password-1", "总管理员")
        staff_a = auth.save_user(
            {
                "username": "op_a",
                "displayName": "运营A",
                "password": "secret-password-2",
                "permissions": ["overview"],
                "storeScope": "selected",
                "allowedStores": [self.sid1],
            },
            acting_user=admin,
        )
        staff_no_ov = auth.save_user(
            {
                "username": "op_no",
                "displayName": "仅订单",
                "password": "secret-password-3",
                "permissions": ["orders"],
                "storeScope": "selected",
                "allowedStores": [self.sid1],
            },
            acting_user=admin,
        )

        with self.assertRaises(PermissionError):
            app.post_api("balances/refresh", {}, user=staff_no_ov)
        with self.assertRaises(PermissionError):
            app.post_api("balances/refresh", {"store": self.sid2}, user=staff_a)

        with patch.object(shared, "wb", side_effect=shared.WBError("WB finance · HTTP 429", status=429, retry_after=60)):
            res = app.post_api("balances/refresh", {"force": True}, user=staff_a)
            self.assertEqual(1, res["attempted"])
            self.assertEqual(0, res["updated"])
            self.assertEqual(1, len(res["errors"]))
            # Immediate retry honors 429 backoff without hitting WB again
            res2 = app.post_api("balances/refresh", {"force": True}, user=staff_a)
            self.assertEqual(0, res2["attempted"])
            self.assertEqual(1, res2["skippedCooldown"])


if __name__ == "__main__":
    unittest.main()
