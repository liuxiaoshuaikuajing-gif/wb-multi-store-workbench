from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app
import auth
import shared


class WorklogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = patch.object(shared, "DATA", Path(temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        shared.init()
        auth.init()
        self.begin = int(datetime(2026, 12, 15, 16, tzinfo=timezone.utc).timestamp())
        self.params = {"startDate": "2026-12-16", "endDate": "2026-12-17"}
        self.admin = {"id": 1, "role": "admin"}
        self.agent = {"id": 2, "role": "agent"}
        self.staff = {"id": 12, "role": "staff", "permissions": ["logs"]}
        with closing(shared.db()) as db, db:
            password = auth._hash_password("working-pass")
            db.executemany(
                """INSERT INTO users(id,username,display_name,role,permissions,parent_id,created,updated,password_hash)
                   VALUES(?,?,?,?,'["logs"]',?,?,1,?)""",
                [
                    (uid, name, name, role, owner, created, password)
                    for uid, name, role, owner, created in (
                        (1, "root", "admin", None, 1),
                        (2, "owner_A", "agent", None, self.begin),
                        (3, "owner_B", "agent", None, 1),
                        (12, "worker_A", "staff", 2, self.begin),
                        (13, "worker_B", "staff", 3, 1),
                    )
                ],
            )
            db.executemany(
                """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,owner_agent_id,removed_at)
                   VALUES(?,?,X'',0,0,0,0,1,?,?)""",
                [
                    ("moved", "B 现店名", 3, None),
                    ("removed", "A 已移除店", 2, self.begin + 30),
                    ("old", "旧代理的店", 2, self.begin - 1),
                    ("only-b", "B 专属", 3, None),
                ],
            )
            rows = [
                (-1, 2, 99, "旧租户员工", "old", "旧租户店", "price", 400),
                (0, 2, 12, "同名", "moved", "A 原店名", "stock", 3),
                (86399, 2, 12, "同名", "removed", "A 已移除店", "trash", 2),
                (86400, 2, 14, "同名", "moved", "A 原店名", "price", 4),
                (86400, 3, 13, "B 的员工", "moved", "B 现店名", "price", 9),
                (86402, None, 10, "主子账户", "main", "主店", "price", 1),
                (172800, 2, 12, "同名", "moved", "A 原店名", "price", 700),
            ]
            db.executemany(
                """INSERT INTO catalog_work_units(at,agent_id,user_id,actor_name,actor_role,store_id,store_name,kind,qty,receipt)
                   VALUES(?,?,?,?,'staff',?,?,?,?,?)""",
                [
                    (self.begin + offset, tenant, uid, name, sid, store, kind, qty, str(i))
                    for i, (offset, tenant, uid, name, sid, store, kind, qty) in enumerate(rows)
                ],
            )
            db.execute(
                """INSERT INTO catalog_work_units(at,agent_id,user_id,actor_name,actor_role,store_id,store_name,kind,qty,receipt)
                          VALUES(?,2,12,'自动化','system','removed','A','stock',999,'forbidden')""",
                (self.begin,),
            )

    def report(self, user, **params):
        return app.get_api("logs/workload", {**self.params, **params}, user)

    def test_owner_scope_and_recorded_store_names_survive_reassignment_removal_and_id_reuse(self):
        result = self.report(self.agent, startDate="2026-12-15", store="moved")
        self.assertEqual({"stock": 3, "price": 4, "trash": 0}, result["summary"])
        self.assertEqual({r["storeName"] for r in result["items"]}, {"A 原店名"})
        self.assertEqual({u["userId"] for u in result["byUser"]}, {12, 14})
        self.assertEqual(result["items"][0]["day"], "2026-12-17")
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in (
            "B 现店名",
            "B 专属",
            "worker_B",
            "owner_B",
            "旧租户",
            "旧代理",
            "主子账户",
            "forbidden",
            "receipt",
        ):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(self.report(self.agent, store="removed")["summary"]["trash"], 2)
        with self.assertRaises(PermissionError):
            self.report(self.agent, userId="13")
        with self.assertRaises(PermissionError):
            self.report(self.agent, store="only-b")
        for target in ("all", "main", "3"):
            with self.assertRaises(PermissionError):
                self.report(self.agent, agentId=target)

    def test_beijing_day_boundaries_owner_filters_and_page_totals(self):
        first = self.report(self.admin, agentId="all", pageSize="2")
        self.assertEqual(first["summary"], {"stock": 3, "price": 14, "trash": 2})
        self.assertEqual(
            first["byDay"],
            [
                {"day": "2026-12-17", "stock": 0, "price": 14, "trash": 0},
                {"day": "2026-12-16", "stock": 3, "price": 0, "trash": 2},
            ],
        )
        self.assertEqual(len(first["dailyUsers"]), 4)
        self.assertEqual(first["total"], 5)
        last = self.report(self.admin, pageSize="2", page="9999")
        self.assertEqual(last["page"], 3)
        self.assertEqual(last["summary"], first["summary"])
        self.assertEqual(len(last["items"]), 1)
        self.assertEqual(last["items"][0]["at"], self.begin)
        self.assertEqual(self.report(self.admin, agentId="main")["summary"]["price"], 1)
        self.assertEqual(self.report(self.admin, agentId="3")["summary"]["price"], 9)
        only_a = self.report(self.admin, agentId="2", userId="12", store="moved", endDate="2026-12-16")
        self.assertEqual(only_a["total"], 1)
        self.assertEqual(only_a["items"][0]["storeName"], "A 原店名")
        for args in (
            {"page": "bad"},
            {"userId": "１"},
            {"agentId": "0"},
            {"startDate": "2026-12-18"},
            {"startDate": "2026-02-30"},
        ):
            with self.assertRaises(ValueError):
                self.report(self.admin, **args)

    def test_http_rejects_anonymous_and_staff_even_with_log_permission(self):
        server = app.LocalServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        url = (
            f"http://127.0.0.1:{server.server_port}/api/logs/workload?startDate=2026-12-16&endDate=2026-12-17"
        )
        with self.assertRaises(HTTPError) as anon:
            urlopen(url, timeout=3)
        self.assertEqual(anon.exception.code, 401)
        anon.exception.close()

        def logged(name):
            token, _ = auth.authenticate(name, "working-pass")
            return Request(url, headers={"Cookie": f"{app.COOKIE_NAME}={token}"})

        with self.assertRaises(HTTPError) as forbidden:
            urlopen(logged("worker_A"), timeout=3)
        self.assertEqual(forbidden.exception.code, 403)
        forbidden.exception.close()
        with urlopen(logged("owner_A"), timeout=3) as response:
            self.assertEqual(json.load(response)["total"], 3)

    def test_pending_tasks_keep_scope_and_dates_and_zero_members_appear_from_creation(self):
        with closing(shared.db()) as db, db:
            db.executemany(
                """INSERT INTO users(id,username,display_name,role,parent_id,created,updated,password_hash)
                   VALUES(?,?,'零操作','staff',2,?,1,'')""",
                [(20, "on_shift", self.begin + 86399), (21, "tomorrow", self.begin + 86400)],
            )
            db.executemany(
                """INSERT INTO catalog_work_price_tasks(store_id,task_id,expected,at,agent_id,user_id,actor_name,store_name,due)
                   VALUES(?,?,80,?,?,?,'原员工','原店',0)""",
                [
                    ("pending-only", 101, self.begin, 2, 44),
                    ("pending-only", 102, self.begin + 86400, 2, 44),
                    ("pending-only", 103, self.begin, 3, 13),
                    ("removed", 104, self.begin, 2, 12),
                    ("old", 105, self.begin - 1, 2, 99),
                ],
            )
        result = self.report(self.agent, endDate="2026-12-16")
        members = {row["userId"]: row for row in result["byUser"]}
        self.assertEqual(result["pendingPrices"], 2)
        self.assertEqual(result["summary"]["price"], 0)
        self.assertEqual(members[20]["stock"], 0)
        self.assertNotIn(21, members)
        self.assertNotIn(13, members)
        self.assertEqual(self.report(self.agent, endDate="2026-12-16", userId="20")["byUser"], [members[20]])
        pending_only = self.report(self.agent, endDate="2026-12-16", userId="44", store="pending-only")
        self.assertEqual(pending_only["pendingPrices"], 1)
        self.assertEqual(pending_only["total"], 0)
        self.assertEqual(self.report(self.agent, startDate="0001-01-01", endDate="0001-01-01")["byUser"], [])

    def test_pending_trash_items_obey_actor_store_day_and_reused_owner_boundaries(self):
        with closing(shared.db()) as db, db:
            db.executemany(
                """INSERT INTO catalog_work_trash_pending(store_id,nm,operation,at,agent_id,user_id,actor_name,
                                          store_name,basis,due,version)
                   VALUES(?,?,'attempt',?,?,?,'已离职的经办人','历史下架店','live',0,1)""",
                [
                    ("pending-trash", 1, self.begin + 86399, 2, 63),
                    ("pending-trash", 2, self.begin + 86399, 2, 63),
                    ("pending-trash", 3, self.begin + 86400, 2, 63),
                    ("pending-trash", 4, self.begin, 3, 13),
                    ("pending-trash", 5, self.begin - 1, 2, 63),
                    ("removed", 6, self.begin, 2, 12),
                ],
            )
        agent = self.report(self.agent, startDate="2026-12-15", endDate="2026-12-16")
        self.assertEqual(agent["pendingTrash"], 3)
        selected = self.report(self.agent, store="pending-trash", userId="63", endDate="2026-12-16")
        self.assertEqual(selected["pendingTrash"], 2)
        self.assertEqual(selected["pendingPrices"], 0)
        self.assertEqual(selected["summary"]["trash"], 0)
        self.assertEqual(selected["items"], [])
        self.assertIn({"id": 63, "name": "已离职的经办人", "agentId": 2}, selected["options"]["users"])
        self.assertIn({"id": "pending-trash", "name": "历史下架店"}, selected["options"]["stores"])
        self.assertEqual(self.report(self.admin, startDate="2026-12-15")["pendingTrash"], 6)
        self.assertEqual(self.report(self.admin, agentId="3")["pendingTrash"], 1)
        self.assertEqual(self.report(self.admin, agentId="main")["pendingTrash"], 0)
