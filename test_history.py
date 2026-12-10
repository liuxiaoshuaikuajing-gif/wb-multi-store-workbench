"""Exercise the history routes against an isolated, populated database."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import orders_sync
import shared
import workflow


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = patch.object(shared, "DATA", Path(tmp.name))
        data.start()
        self.addCleanup(data.stop)
        shared.init()
        workflow.init()
        orders_sync.init_db()
        with closing(shared.db()) as c, c:
            c.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,removed_at)
                   VALUES(?,?,X'',?,0,10,0,0,?)""",
                [
                    ("a", "甲店", 0, None),
                    ("b", "乙店", 0, None),
                    ("s", "沙盒", 1, None),
                    ("r", "已移除", 0, 1),
                ],
            )
            for i in range(161):
                key = "KEY_%s" % i
                store = "a" if i % 2 == 0 else "b"
                c.execute(
                    "INSERT INTO events(at,store_id,level,action,detail) VALUES(1,?,'info','同步',?)",
                    (store, key),
                )
                c.execute("INSERT INTO jobs(kind,state,detail,created) VALUES('订单','完成',?,1)", (key,))
                c.execute(
                    "INSERT INTO order_sync_issues VALUES(?,'同步',?,'待复查','2026-12-02')", (store, key)
                )
                c.execute(
                    """INSERT INTO discount_items(store_id,nm,vendor,day,state,detail,updated,target_discount,task)
                       VALUES(?,?,?,'2026-12-02','已生效','成功',1,25,823456)""",
                    (store, i, key),
                )
            for store in ("b", "r", "s"):
                c.execute(
                    """INSERT INTO discount_items(store_id,nm,vendor,day,state,detail,updated)
                       VALUES(?,160,'tie','','已跳过','',1)""",
                    (store,),
                )
            c.execute("INSERT INTO order_sync_issues VALUES('r','同步','removed','旧','2026-12-02')")

    def test_logs_search_entire_history_and_keep_global_jobs(self):
        legacy = app.get_api("logs", {})
        self.assertEqual([len(legacy[key]) for key in ("events", "jobs", "issues")], [80, 30, 100])
        for section, field in (("events", "detail"), ("jobs", "detail"), ("issues", "item")):
            with self.subTest(section=section):
                params = {"section": section, "search": "key_0", "store": "a"}
                found = app.get_api("logs", params)
                self.assertEqual(found["total"], 1)
                self.assertEqual(found["items"][0][field], "KEY_0")
                if section != "jobs":
                    self.assertEqual(found["items"][0]["store_name"], "甲店")
                params["store"] = "b"
                self.assertEqual(app.get_api("logs", params)["total"], int(section == "jobs"))
                params.update(store="", search="%", page="400")
                self.assertEqual(
                    app.get_api("logs", params), {"items": [], "total": 0, "page": 1, "pageSize": 10}
                )
        for section in ("issues", "events"):
            found = app.get_api("logs", {"section": section, "search": "甲店", "page": 99})
            self.assertEqual((found["page"], found["total"], len(found["items"])), (9, 81, 1))
        for section in ("events", "jobs"):
            for date in ("1970-01-01 08:00:01", "1970/1/1 08:00:01"):
                found = app.get_api("logs", {"section": section, "search": date})
                self.assertEqual(found["total"], 161)
        self.assertEqual(app.get_api("logs", {"section": "issues", "search": "removed"})["total"], 0)

    def test_all_formal_log_scope_and_explicit_sandbox(self):
        with closing(shared.db()) as c, c:
            for store in ("s", "r", "a", ""):
                c.execute(
                    "INSERT INTO events(at,store_id,level,action,detail) VALUES(1,?,'info','范围测试','旧')",
                    (store or None,),
                )
                c.execute(
                    "INSERT INTO order_sync_issues VALUES(?,'范围测试','历史记录','旧','2026-12-02')", (store,)
                )
        for section, expected in (("events", {None, "r", "a"}), ("issues", {"", "a"})):
            params = {"section": section, "search": "范围测试"}
            found = app.get_api("logs", params)
            self.assertEqual({row["store_id"] for row in found["items"]}, expected)
            sandbox = app.get_api("logs", dict(params, store="s"))
            self.assertEqual([row["store_id"] for row in sandbox["items"]], ["s"])

    def test_discount_history_full_search_and_deterministic_order(self):
        self.assertEqual(len(app.get_api("discount/results", {})), 150)
        first = app.get_api("discount/results", {"page": 1, "pageSize": 1})
        second = app.get_api("discount/results", {"page": 2, "pageSize": 1})
        self.assertEqual(first["total"], 162)
        self.assertEqual(
            [(row["store_id"], row["nm"]) for row in first["items"] + second["items"]],
            [("a", 160), ("b", 160)],
        )
        for term in ("甲店", "25%", "823456", "2026-12-02", "2026/12/2"):
            found = app.get_api("discount/results", {"search": term, "store": "a"})
            self.assertEqual(found["total"], 81)
        old = app.get_api("discount/results", {"search": "key_0", "page": 4})
        self.assertEqual((old["page"], old["total"], old["items"][0]["nm"]), (1, 1, 0))
        self.assertNotIn("baseline", old["items"][0])
        self.assertEqual(old["items"][0]["review_info"], {})
        self.assertEqual(app.get_api("discount/results", {"search": "tie"})["total"], 1)
        self.assertEqual(app.get_api("discount/results", {"page": 1, "store": "s"})["total"], 1)
        self.assertEqual(app.get_api("discount/results", {"page": 1, "store": "r"})["total"], 0)

    def test_listing_history_searches_all_rows_and_preserves_store_scope(self):
        with closing(shared.db()) as c, c:
            c.executemany(
                """INSERT INTO listings(store_id,vendor,stage,detail,created,updated,nm)
                   VALUES(?,?,'上架已受理',?,1,1,?)""",
                [("a", f"ROW_{i:03}", "回执成功", 10000 + i) for i in range(211)]
                + [(shop, "ROW_000", "其他店铺", 10000) for shop in ("b", "s", "r")],
            )
        legacy = app.get_api("queue", {"store": "a"})
        self.assertEqual(len(legacy), 200)
        self.assertNotIn("ROW_000", [r["vendor"] for r in legacy])
        result = app.get_api("queue", {"store": "a", "search": "row_00", "status": "上架已受理"})
        self.assertEqual((result["total"], result["pageSize"], result["page"]), (10, 10, 1))
        self.assertEqual(
            [r["vendor"] for r in result["items"]], [f"ROW_{i:03}" for i in reversed(range(10))]
        )
        for params, count in (
            ({"search": "10000"}, 2),
            ({"search": "甲店"}, 211),
            ({"search": "回执成功"}, 211),
            ({"search": "01/01 08:00"}, 212),
            ({"search": "%"}, 0),
            ({"search": "ROW_000", "store": "s"}, 1),
            ({"search": "ROW_000", "store": "r"}, 0),
            ({"search": "ROW_000", "status": "待复核"}, 0),
        ):
            with self.subTest(params=params):
                self.assertEqual(app.get_api("queue", params)["total"], count)
        last = app.get_api("queue", {"store": "a", "page": 999})
        self.assertEqual((last["page"], [r["vendor"] for r in last["items"]]), (22, ["ROW_000"]))

    def test_listing_history_filters_on_visible_review_status_and_time(self):
        with closing(shared.db()) as c, c:
            c.executemany(
                """INSERT INTO listings(store_id,vendor,nm,task,stage,detail,created,updated)
                   VALUES(?,?,?,?,?,'原始详情',1,2)""",
                [
                    ("a", "match", 1000, 31, "折扣失败"),
                    ("b", "match", 1000, 31, "折扣失败"),
                    ("a", "wrong-vendor", 1001, 32, "折扣失败"),
                    ("a", "wrong-task", 1002, 33, "折扣失败"),
                    ("a", "no-evidence", 1003, 34, "折扣失败"),
                    ("a", "other-stage", 1004, 35, "待复核"),
                ],
            )
            c.executemany(
                """INSERT INTO discount_items(store_id,nm,vendor,task,day,state,detail,updated,review_info)
                   VALUES('a',?,?,?,'','价格审查中','核对后的回执',300,?)""",
                [
                    (1000, "match", 31, "{}"),
                    (1001, "other", 32, "{}"),
                    (1002, "wrong-task", 99, "{}"),
                    (1003, "no-evidence", 34, None),
                    (1004, "other-stage", 35, "{}"),
                ],
            )
        page = app.get_api("queue", {"pageSize": 1})
        self.assertEqual(page["total"], 6)
        self.assertEqual((page["items"][0]["vendor"], page["items"][0]["updated"]), ("match", 300))
        for filters, expected in (
            ({"status": "价格审查中", "search": "核对后的回执"}, 1),
            ({"status": "折扣失败"}, 4),
            ({"status": "折扣失败", "store": "b", "search": "match"}, 1),
            ({"status": "待复核", "search": "other-stage"}, 1),
            ({"search": "原始详情"}, 5),
        ):
            with self.subTest(filters=filters):
                self.assertEqual(app.get_api("queue", filters)["total"], expected)


if __name__ == "__main__":
    unittest.main()
