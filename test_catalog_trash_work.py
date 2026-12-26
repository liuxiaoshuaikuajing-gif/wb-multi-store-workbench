import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import shared
import wb_catalog
import wb_ops


class EmployeeTrashReceiptTests(unittest.TestCase):
    def setUp(self):
        from test_catalog import OnlineCatalogTest
        fixture = OnlineCatalogTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store = fixture.store
        self.other = shared.store(fixture.other_sid)
        self.now = int(time.time())

    def queue(self, store, uid, *ids):
        actor = {"id": uid, "role": "staff", "username": str(uid), "parentId": store.get("owner_agent_id")}
        with shared.actor_context(actor):
            return wb_catalog._queue_trash_work(
                store, shared.catalog_staff(store), self.now, ids, ids, {}, None, False
            )

    def found(self, nm):
        return {nm: {"nmID": nm, "trashedAt": datetime.fromtimestamp(self.now, timezone.utc).isoformat()}}

    def pending(self):
        with wb_ops._connection() as db:
            return [tuple(r) for r in db.execute(
                "SELECT store_id,nm,version FROM catalog_work_trash_pending ORDER BY store_id,nm"
            )]

    def credited(self):
        with wb_ops._connection() as db:
            return [tuple(r) for r in db.execute("SELECT user_id,qty FROM catalog_work_units WHERE kind='trash' ORDER BY id")]

    def test_connection_replaced_while_remote_read_is_in_flight(self):
        sid = self.store["id"]
        self.queue(self.store, 3, 123)
        def reply(store, wanted, pages):
            with wb_ops._connection() as db:
                db.execute("UPDATE stores SET connection_version=2 WHERE id=?", (sid,))
            self.assertFalse(self.pending())
            self.assertIsNone(self.queue(self.store, 3, 123))
            self.assertIsNotNone(self.queue(shared.store(sid), 5, 123))
            return self.found(123), None, True, None
        with patch.object(wb_catalog, "_trash_snapshot", side_effect=reply):
            wb_catalog._pending_trash_work(self.now+61)
        self.assertEqual(self.pending(), [(sid, 123, 2)])
        self.assertFalse(self.credited())
        with patch.object(wb_catalog, "_trash_snapshot", return_value=(self.found(123), None, True, None)):
            wb_catalog._pending_trash_work(self.now+120)
        self.assertEqual(self.credited(), [(5, 1)])

    def test_explicit_recovery_cancels_only_affected_uncredited_work(self):
        op = self.queue(self.store, 3, 1, 2, 3)
        self.queue(self.other, 5, 1)
        wb_catalog._settle_trash_work(self.store, self.found(2), {op})
        with patch.object(wb_ops, "_by_id", return_value=None), patch.object(wb_ops, "wb", return_value={}):
            wb_catalog.batch_recover(self.store, [1, 2])
        self.assertEqual(set(self.pending()), {(self.store["id"], 3, 1), (self.other["id"], 1, 1)})
        new = self.queue(self.store, 7, 1)
        wb_catalog._settle_trash_work(self.store, self.found(1), {op})
        self.assertEqual(self.credited(), [(3, 1)])
        wb_catalog._settle_trash_work(self.store, self.found(1), {new})
        self.assertEqual(self.credited(), [(3, 1), (7, 1)])

    def test_recovery_with_unknown_outcome_retains_unverified_work(self):
        self.queue(self.store, 3, 1)
        with patch.object(wb_ops, "_by_id", return_value=None), patch.object(wb_ops, "wb", side_effect=TimeoutError()):
            wb_catalog.batch_recover(self.store, [1])
        self.assertEqual(self.pending(), [(self.store["id"], 1, 1)])
        self.assertEqual(self.credited(), [])

    def test_legacy_migration_keeps_only_demonstrably_unchanged_connection(self):
        with wb_ops._connection() as db:
            db.execute("UPDATE stores SET connection_version=2,checked=? WHERE id=?", (self.now+30, self.other["id"]))
            db.execute("DROP TRIGGER clear_stale_employee_trash")
            db.execute("DROP TABLE catalog_work_trash_pending")
            db.execute("""CREATE TABLE catalog_work_trash_pending(
                store_id TEXT,nm INTEGER,operation TEXT,at INTEGER,agent_id INTEGER,user_id INTEGER,
                actor_name TEXT,store_name TEXT,basis TEXT,edge REAL,due INTEGER,PRIMARY KEY(store_id,nm,operation))""")
            db.executemany("""INSERT INTO catalog_work_trash_pending VALUES(?,?,'legacy',?,?,7,'员工','店','live',NULL,0)""",
                [(self.store["id"], 1, self.now, None), (self.store["id"], 2, 0, None),
                 (self.store["id"], 3, self.now, 9), (self.other["id"], 4, self.now, None),
                 (self.other["id"], 5, self.now+30, None), (self.other["id"], 6, self.now+31, None)])
        shared.init()
        shared.init()
        self.assertEqual(set(self.pending()), {(self.store["id"], 1, 1), (self.other["id"], 6, 2)})
        with wb_ops._connection() as db:
            db.execute("UPDATE stores SET owner_agent_id=9 WHERE id=?", (self.store["id"],))
        self.assertEqual(self.pending(), [(self.other["id"], 6, 2)])
