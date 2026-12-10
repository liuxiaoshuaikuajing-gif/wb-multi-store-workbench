import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import shared
import wb_ops


class CaseOperationsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = patch.object(shared, "DATA", Path(temp.name))
        root.start()
        self.addCleanup(root.stop)
        shared.init()
        wb_ops.init_ops()
        self.shop = {"id": "test-a", "name": "沙盒 A"}
        with wb_ops._connection() as conn:
            for sid in ("test-a", "test-b"):
                conn.execute(
                    """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                             VALUES(?,?,X'00',1,0,0,0,0)""",
                    (sid, sid),
                )
        self.case = wb_ops.save_case(self.shop, "CASE-QA", 1234, "测试")

    def test_arbitration_submission_is_per_store_and_independent_of_inventory(self):
        case_id = self.case["id"]
        submitted = wb_ops.set_case_submitted(self.shop, case_id)
        self.assertTrue(submitted["submitted_at"])
        self.assertEqual("open", submitted["status"])
        with self.assertRaises(ValueError):
            wb_ops.set_case_submitted({"id": "test-b"}, case_id, False)
        self.assertIsNone(wb_ops.set_case_submitted(self.shop, case_id, False)["submitted_at"])

    def test_only_one_worker_can_handle_a_store_product(self):
        with wb_ops._withdraw_lock("test-a", 1234):
            with self.assertRaises(ValueError), wb_ops._withdraw_lock("test-a", 1234):
                self.fail("second worker acquired the same product")
            with wb_ops._withdraw_lock("test-b", 1234):
                pass

    def test_external_restock_blocks_success_before_and_after_moving(self):
        for restock_read, expected_status, expected_trashed in (
            (2, "stock_unverified", False),
            (3, "trash_stock_unverified", True),
        ):
            with self.subTest(restock_read=restock_read):
                reads = []
                trash = []
                card = {"nmID": 1234, "sizes": [{"chrtID": 58}]}

                def fake_wb(store, area, path, method="GET", body=None):
                    if path.endswith("/get/cards/list"):
                        return {"cards": [] if trash else [card]}
                    if path.endswith("/get/cards/trash"):
                        return {"cards": [card] if trash else []}
                    if path == "/api/v3/warehouses":
                        return [{"id": 12, "deliveryType": 1}, {"id": 13, "deliveryType": 1}]
                    if path.startswith("/api/v3/stocks/"):
                        self.assertEqual("POST", method)
                        if path.endswith("/12"):
                            reads.append(path)
                        restocked = path.endswith("/12") and len(reads) >= restock_read
                        return {"stocks": [{"chrtId": 58, "amount": 10 if restocked else 0}]}
                    if path.endswith("/cards/delete/trash"):
                        trash.append(body)
                        return {}
                    self.fail("unexpected WB method " + path)

                with patch.object(wb_ops, "wb", fake_wb), self.assertRaises(ValueError):
                    wb_ops.withdraw_case(self.shop, self.case["id"], 1234)
                self.assertEqual(expected_trashed, bool(trash))
                self.assertEqual(expected_status, wb_ops.cases(self.shop)[0]["status"])


if __name__ == "__main__":
    unittest.main()
