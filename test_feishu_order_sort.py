from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import orders_feishu as fs
import orders_sync
import shared
import feishu_order_sort as sorting


class Sheet:
    id = "tab"
    doc = "book"
    base = "/open-apis/sheets/v2/spreadsheets/book"
    group = "new"
    agent_id = None
    month = None
    mapping = {"order_id": 0, "store_name": 7, "created_at": 3}

    def __init__(self, rows):
        self.rows = [None] + rows
        self.api = self
        self.moves = []
        self.reads = []
        self.lose = ""
        self.before_read = None

    def table_snapshot(self):
        remote, duplicates = {}, set()
        for i, row in enumerate(self.rows[1:], 2):
            if row and row.get("store_name") and row.get("order_id"):
                key = (row["store_name"], row["order_id"])
                if key in remote:
                    duplicates.add(key)
                else:
                    remote[key] = (i, dict(row))
        return remote, duplicates

    def request(self, path, method="GET", body=None):
        if method == "GET":
            if self.before_read:
                self.before_read()
                self.before_read = None
            self.reads.append(path)
            ranges = parse_qs(urlsplit(path).query)["ranges"][0].split(",")
            result = []
            for span in ranges:
                tab, col, start, col2, end = re.fullmatch(r"(\w+)!(\w+?)(\d+):([A-Z]+)(\d+)", span).groups()
                assert col == col2 and tab == self.id and col in ("A", "H")
                name = "order_id" if col == "A" else "store_name"
                result.append(
                    {
                        "range": span,
                        "values": [
                            [(self.rows[i - 1] or {}).get(name)] for i in range(int(start), int(end) + 1)
                        ],
                    }
                )
            return {"data": {"valueRanges": result}}
        assert method == "POST" and path == "/open-apis/sheets/v3/spreadsheets/book/sheets/tab/move_dimension"
        d = body["source"]
        src, end, dest = d["start_index"], d["end_index"] + 1, body["destination_index"]
        assert d["major_dimension"] == "ROWS" and 1 <= dest < src < end <= len(self.rows)
        self.moves.append((src, end, dest))
        if self.lose in ("before", "refused"):
            exc = fs.FeishuError("mock")
            if self.lose == "refused":
                exc.http_status = 429
            raise exc
        self.rows[dest:end] = self.rows[src:end] + self.rows[dest:src]
        if self.lose == "after":
            raise fs.FeishuError("timeout after commit")
        return {"data": {}}


class SortTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = patch.object(shared, "DATA", Path(tmp.name))
        data.start()
        self.addCleanup(data.stop)
        shared.init()
        orders_sync.init_db()
        with closing(shared.db()) as db, db:
            for sid, owner, group in (("A", None, "new"), ("B", 2, "new"), ("C", None, "old")):
                db.execute(
                    """INSERT INTO stores(id,name,sandbox,readonly,scopes,expires,credential,created,owner_agent_id,store_group)
                    VALUES(?,?,0,0,0,9999999999,X'',1,?,?)""",
                    (sid, sid, owner, group),
                )

    def row(self, oid, minutes, store="A", name=None):
        stamp = datetime(2026, 12, 1) + timedelta(minutes=minutes)
        name = name or store
        with closing(shared.db()) as db, db:
            db.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article)
                VALUES(?,?,?,?,?,?)""",
                (store, str(oid), name, stamp.isoformat() + "+08:00", "22", "sku"),
            )
        return {
            "store_name": name,
            "order_id": str(oid),
            "created_at": stamp.isoformat(" "),
            "nm_id": "22",
            "article": "sku",
            "attachment": object(),
            "formula": "=price",
            "buyer_cost": oid,
        }

    def sort(self, sheet):
        return sorting.sort_orders(sheet, *sheet.table_snapshot(), agent_id=None, group="new")

    def test_native_block_move_keeps_entire_rows_and_stable_ties(self):
        rows = [self.row(i, n) for i, n in enumerate((1, 4, 4, 2, 3, 5), 1)]
        sheet = Sheet(rows)
        result = self.sort(sheet)
        self.assertEqual(result["moved"], 2)
        expected = [rows[i] for i in (0, 3, 4, 1, 2, 5)]
        self.assertEqual(sheet.rows[1:], expected)
        self.assertEqual(sheet.moves, [(4, 6, 2)])
        self.assertEqual(result["positions"], {("A", r["order_id"]): i for i, r in enumerate(expected, 2)})
        sheet.moves.clear()
        sheet.reads.clear()
        self.assertEqual(self.sort(sheet)["moved"], 0)
        self.assertEqual(sheet.reads, [])

    def test_foreign_unknown_duplicate_blank_and_manual_rows_are_barriers(self):
        a, b, c, d, e, f, g, h = [self.row(i, 10 - i) for i in range(1, 9)]
        wrong = self.row(19, 0, "B")
        old = self.row(20, 0, "C")
        colliding = self.row(21, 0, name="shared")
        self.row(21, 0, store="B", name="shared")
        manual = {"buyer_cost": "私人记录"}
        dup = dict(f)
        sheet = Sheet([a, b, wrong, c, colliding, None, manual, d, old, e, f, dup, g, h])
        self.sort(sheet)
        self.assertEqual(sheet.rows[1:], [b, a, wrong, c, colliding, None, manual, d, old, e, f, dup, h, g])

    def test_order_keys_rechecked_before_move_and_mid_span_checked_in_chunks(self):
        rows = [self.row(i, i if i != 8 else 0) for i in range(1, 9)]
        sheet = Sheet(rows)
        sheet.before_read = lambda: sheet.rows[4].update(order_id="unrelated")
        with patch.object(sorting, "READ_ROWS", 2), self.assertRaises(fs.FeishuError):
            self.sort(sheet)
        self.assertEqual(sheet.moves, [])
        self.assertGreaterEqual(len(sheet.reads), 2)

    def test_bounded_sort_returns_exact_current_positions_and_resumes(self):
        rows = [self.row(i, i) for i in range(1, 12)]
        sheet = Sheet(list(reversed(rows)))
        with patch.object(sorting, "MAX_MOVES", 2), patch.object(sorting, "MAX_SPAN", 5):
            for _ in range(24):
                old_count = len(sheet.moves)
                result = self.sort(sheet)
                self.assertLessEqual(len(sheet.moves) - old_count, 2)
                self.assertEqual(
                    result["positions"], {("A", r["order_id"]): j for j, r in enumerate(sheet.rows[1:], 2)}
                )
                self.assertTrue(all(end - dest <= 5 for _, end, dest in sheet.moves))
                if not result["remaining"]:
                    break
            self.assertFalse(result["remaining"])
        self.assertEqual(sheet.rows[1:], rows)

    def test_month_group_changes_and_hand_edited_time_are_protected(self):
        a, b, c = [self.row(i, i) for i in (1, 2, 3)]
        outside = self.row(4, -1)
        c["created_at"] = a["created_at"]
        sheet = Sheet([b, c, a, outside])
        sheet.month = "2026-12"
        result = self.sort(sheet)
        self.assertGreater(result["blocked"], 0)
        self.assertEqual(sheet.moves, [])
        sheet = Sheet([b, a])

        def move_store():
            with closing(shared.db()) as db, db:
                db.execute("UPDATE stores SET store_group='old' WHERE id='A'")

        sheet.before_read = move_store
        with self.assertRaisesRegex(fs.FeishuError, "归属或分组"):
            self.sort(sheet)
        self.assertEqual(sheet.moves, [])

    def test_resume_after_unknown_ack_does_not_move_same_coordinates_twice(self):
        rows = [self.row(i, n) for i, n in ((1, 2), (2, 1), (3, 3))]
        sheet = Sheet(rows)
        sheet.lose = "after"
        self.assertEqual(self.sort(sheet)["moved"], 1)
        self.assertEqual(len(sheet.moves), 1)
        sheet.lose = ""
        self.assertEqual(self.sort(sheet)["moved"], 0)
        self.assertEqual(len(sheet.moves), 1)

    def test_preflight_waits_for_late_commit_then_requires_fresh_snapshot(self):
        rows = [self.row(1, 2), self.row(2, 1)]
        sheet = Sheet(rows)
        snapshot = sheet.table_snapshot()

        def settle():
            return sorting.settle_before_write(sheet, *snapshot, agent_id=None, group="new")

        self.assertFalse(settle())
        self.assertEqual(sheet.reads, [])
        sheet.lose = "before"
        with self.assertRaisesRegex(fs.FeishuError, "回执待核对"):
            self.sort(sheet)
        with self.assertRaisesRegex(fs.FeishuError, "回执待核对"):
            settle()
        sheet.agent_id = 3
        with self.assertRaisesRegex(fs.FeishuError, "另一账户"):
            sorting.settle_before_write(sheet, *snapshot, agent_id=3, group="new")
        sheet.agent_id = None
        sheet.rows[1:] = list(reversed(rows))
        self.assertTrue(settle())
        read_count = len(sheet.reads)
        self.assertFalse(settle())
        self.assertEqual(len(sheet.reads), read_count)
        self.assertEqual(len(sheet.moves), 1)

    def test_uncertain_original_order_waits_for_late_commit_and_explicit_429_can_retry(self):
        rows = [self.row(i, n) for i, n in ((1, 2), (2, 1))]
        sheet = Sheet(rows)
        sheet.lose = "refused"
        with self.assertRaises(fs.FeishuError):
            self.sort(sheet)
        sheet.lose = "before"
        with self.assertRaises(fs.FeishuError):
            self.sort(sheet)
        sheet.lose = ""
        with self.assertRaises(fs.FeishuError):
            self.sort(sheet)
        self.assertEqual(len(sheet.moves), 2)
        sheet.rows[1:] = list(reversed(rows))
        self.sort(sheet)
        self.assertEqual(len(sheet.moves), 2)
