import base64
import http.cookiejar
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

import app
import auth
import orders_sync
import shared
import wb_ops


def _fake_token(seller):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = {"sid": seller, "acc": 1, "t": False, "s": 81662, "exp": 4_000_000_000}
    segment = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return header + "." + segment + ".sig"


class AuthAndMultiStoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for p in (
            patch.object(shared, "DATA", Path(temp.name)),
            patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1"}),
            patch.object(shared, "_protect", side_effect=lambda data, decrypt=False: bytes(data)),
        ):
            p.start()
            self.addCleanup(p.stop)

        with wb_ops._msg_cache_lock:
            wb_ops._msg_cache.clear()
        app.load_thumbnail.cache_clear()

        shared.init()
        auth.init()
        orders_sync.init_db()
        wb_ops.init_ops()

        self.s1_id = shared.save_store("旗舰一店", _fake_token("s1-seller"))
        self.s2_id = shared.save_store("二店", _fake_token("s2-seller"))
        with closing(shared.db()) as conn, conn:
            conn.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article,image_url)
                   VALUES(?,'ord-1','旗舰一店','2026-12-01T10:00:00Z','111','ART-1','https://basket-01.wbbasket.ru/vol1/part1/111/images/c246x328/1.webp')""",
                (self.s1_id,),
            )

    def _start_server(self):
        srv = app.LocalServer(("127.0.0.1", 0), app.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return "http://127.0.0.1:%d" % srv.server_port

    def _req(self, opener, base, path, body=None, headers=None, binary=False):
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            if "Authorization" not in req_headers:
                req_headers.setdefault("X-Workbench", "1")
        req = Request(base + path, data=data, headers=req_headers, method="POST" if body is not None else "GET")
        try:
            with opener.open(req, timeout=5) as resp:
                raw = resp.read()
                return resp.status, (raw if binary else json.loads(raw.decode("utf-8")))
        except HTTPError as exc:
            raw = exc.read()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            return exc.code, payload

    def test_rbac_store_isolation_and_arbitration_http_flow(self):
        base = self._start_server()
        admin_opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        staff_opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

        status, sess = self._req(admin_opener, base, "/api/auth/session")
        self.assertEqual(200, status)
        self.assertTrue(sess["needsSetup"])
        self.assertTrue(sess["user"]["bootstrap"])

        status, setup = self._req(
            admin_opener,
            base,
            "/api/auth/setup",
            {"username": "boss", "displayName": "总账号", "password": "secret-password-1"},
        )
        self.assertEqual(200, status)
        self.assertEqual("admin", setup["user"]["role"])

        status, dup = self._req(
            admin_opener,
            base,
            "/api/auth/setup",
            {"username": "boss2", "password": "secret-password-2"},
        )
        self.assertEqual(400, status)

        status, staff = self._req(
            admin_opener,
            base,
            "/api/users/save",
            {
                "username": "alice",
                "displayName": "客服小王",
                "password": "staff-password-1",
                "permissions": ["overview", "messages", "rights"],
                "storeScope": "selected",
                "allowedStores": [self.s1_id],
            },
        )
        self.assertEqual(200, status)
        self.assertEqual("staff", staff["role"])
        self.assertEqual([self.s1_id], staff["allowedStores"])

        status, unauth = self._req(staff_opener, base, "/api/init")
        self.assertEqual(401, status)

        status, login = self._req(
            staff_opener,
            base,
            "/api/auth/login",
            {"username": "alice", "password": "staff-password-1"},
        )
        self.assertEqual(200, status)
        self.assertEqual("alice", login["user"]["username"])

        status, init_data = self._req(staff_opener, base, "/api/init")
        self.assertEqual(200, status)
        self.assertEqual([self.s1_id], [s["id"] for s in init_data["stores"]])

        # Feature & store isolation checks
        self.assertEqual(403, self._req(staff_opener, base, "/api/users")[0])
        self.assertEqual(403, self._req(staff_opener, base, "/api/orders")[0])
        self.assertEqual(403, self._req(staff_opener, base, "/api/settings", {"threshold": "30"})[0])
        self.assertEqual(403, self._req(staff_opener, base, "/api/discount/rules", {"stores": [self.s1_id]})[0])
        self.assertEqual(403, self._req(staff_opener, base, "/api/messages?store=%s&kind=feedback" % self.s2_id)[0])
        self.assertEqual(
            403,
            self._req(
                staff_opener,
                base,
                "/api/cases/save",
                {"store": self.s2_id, "caseNo": "C2", "nmId": 222, "text": "x"},
            )[0],
        )

        # Arbitration token + recognition + PDF download on authorized store
        status, tok_res = self._req(staff_opener, base, "/api/arbitration/token", {"label": "Browser B"})
        self.assertEqual(200, status)
        bearer = {"Authorization": "Bearer " + tok_res["token"]}

        anon = build_opener()
        status, arb_status = self._req(anon, base, "/api/arbitration/status", headers=bearer)
        self.assertEqual(200, status)
        self.assertEqual([self.s1_id], [s["id"] for s in arb_status["stores"]])

        status, rec = self._req(
            anon,
            base,
            "/api/arbitration/recognize",
            {"storeName": "旗舰一店", "caseNo": "ARB-2026-09", "nmId": "111", "replyText": "Мы сняли товар."},
            headers=bearer,
        )
        self.assertEqual(200, status)
        self.assertEqual(self.s1_id, rec["store"]["id"])
        self.assertEqual("ARB-2026-09", rec["case"]["case_no"])

        status, pdf_bytes = self._req(
            anon,
            base,
            "/api/arbitration/pdf?store=%s&id=%d" % (self.s1_id, rec["case"]["id"]),
            headers=bearer,
            binary=True,
        )
        self.assertEqual(200, status)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

        status, denied_arb = self._req(
            anon,
            base,
            "/api/arbitration/recognize",
            {"storeId": self.s2_id, "caseNo": "ARB-BAD", "nmId": "222", "replyText": "x"},
            headers=bearer,
        )
        self.assertEqual(403, status)

        # Admin disables staff -> both session cookie and arbitration token stop working immediately
        status, _ = self._req(admin_opener, base, "/api/users/save", {"id": staff["id"], "enabled": False})
        self.assertEqual(200, status)
        self.assertEqual(401, self._req(staff_opener, base, "/api/init")[0])
        self.assertEqual(401, self._req(anon, base, "/api/arbitration/status", headers=bearer)[0])

    def test_multistore_messages_aggregation_images_and_cache_invalidation(self):
        calls = []
        replied = []
        s1_id, s2_id = self.s1_id, self.s2_id

        def fake_wb(store, area, path, method="GET", body=None):
            calls.append((store["id"], area, path, method))
            if area == "feedback" and "/api/v1/feedbacks?" in path:
                if store["id"] == s1_id:
                    return {
                        "data": {
                            "countUnanswered": 1,
                            "feedbacks": [
                                {
                                    "id": "fb-s1",
                                    "text": "Отличный товар",
                                    "productValuation": 5,
                                    "createdDate": "2026-12-07T12:00:00Z",
                                    "size": "L",
                                    "color": "чёрный",
                                    "photoLinks": [
                                        {
                                            "fullSize": "https://feedbackphotos.wbstatic.net/f1.jpg",
                                            "miniSize": "https://feedbackphotos.wbstatic.net/m1.jpg",
                                        }
                                    ],
                                    "productDetails": {"nmId": 111, "productName": "灯具 A", "supplierArticle": "ART-1"},
                                }
                            ],
                        }
                    }
                return {
                    "data": {
                        "countUnanswered": 1,
                        "feedbacks": [
                            {
                                "id": "fb-s2",
                                "text": "Упаковка помята",
                                "productValuation": 2,
                                "createdDate": "2026-12-08T08:00:00Z",
                                "productDetails": {"nmId": 222, "productName": "杯子 B", "supplierArticle": "ART-2"},
                            }
                        ],
                    }
                }
            if area == "content" and path == "/content/v2/get/cards/list":
                if store["id"] == s2_id:
                    return {
                        "cards": [
                            {
                                "nmID": 222,
                                "photos": [{"c246x328": "https://basket-02.wbbasket.ru/vol2/part2/222/images/c246x328/1.webp"}],
                            }
                        ]
                    }
                return {"cards": []}
            if area == "feedback" and path == "/api/v1/feedback?id=fb-s1":
                return {"data": {"id": "fb-s1", "answer": {"text": replied[0]} if replied else None}}
            if area == "feedback" and path == "/api/v1/feedbacks/answer" and method == "POST":
                replied.append((body or {}).get("text", ""))
                return {"data": {}}
            raise AssertionError((store["id"], area, path, method))

        s1 = shared.store(s1_id)
        s2 = shared.store(s2_id)
        with patch.object(wb_ops, "wb", side_effect=fake_wb):
            res = wb_ops.all_messages([s1, s2], "feedback", False, page=1, page_size=30)
            self.assertEqual(2, res["total"])
            self.assertEqual(2, res["unanswered"])
            # Sorted newest first: s2 (Dec 08) before s1 (Dec 07)
            self.assertEqual(["fb-s2", "fb-s1"], [i["id"] for i in res["items"]])
            self.assertEqual("https://basket-02.wbbasket.ru/vol2/part2/222/images/c246x328/1.webp", res["items"][0]["imageUrl"])
            self.assertEqual("https://basket-01.wbbasket.ru/vol1/part1/111/images/c246x328/1.webp", res["items"][1]["imageUrl"])
            self.assertEqual(1, len(res["items"][1]["buyerPhotos"]))

            # Star rating filter uses cached store lists without extra feedback API hits
            before_calls = len(calls)
            low = wb_ops.all_messages([s1, s2], "feedback", False, rating="2")
            self.assertEqual(["fb-s2"], [i["id"] for i in low["items"]])
            self.assertEqual(before_calls, len(calls))

            # Reply invalidates only s1 message cache
            wb_ops.reply(s1, "feedback", "fb-s1", "Спасибо!")
            with wb_ops._msg_cache_lock:
                self.assertNotIn((s1_id, "feedback", False, 50, 0), wb_ops._msg_cache)
                self.assertIn((s2_id, "feedback", False, 50, 0), wb_ops._msg_cache)


class LinuxCloudCompatTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patch_data = patch.object(shared, "DATA", Path(temp.name))
        patch_data.start()
        self.addCleanup(patch_data.stop)
        shared.init()
        auth.init()

    def test_portable_credentials_and_pdf_font_env(self):
        import wb_pdf

        with patch.object(shared, "_is_windows", return_value=False):
            blob = shared.protect_text("jwt.token.value")
            self.assertTrue(blob.startswith(shared._PORTABLE_PREFIX))
            self.assertTrue((shared.DATA / ".master.key").is_file())
            self.assertEqual("jwt.token.value", shared.reveal_text(blob))

            tampered = blob[:-1] + bytes([blob[-1] ^ 0xFF])
            with self.assertRaises(RuntimeError):
                shared.reveal_text(tampered)

            # Different explicit master key cannot decrypt file-key ciphertext
            with patch.dict(os.environ, {"WB_MASTER_KEY": "custom-secret-key"}):
                with self.assertRaises(RuntimeError):
                    shared.reveal_text(blob)
                env_blob = shared.protect_text("feishu-secret")
                self.assertEqual("feishu-secret", shared.reveal_text(env_blob))

        # Test POSIX font discovery fallback via WB_PDF_FONT using a real TrueType font if available
        sample_ttf = next(
            (
                p
                for p in (
                    Path(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts", "Deng.ttf"),
                    Path(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts", "simhei.ttf"),
                )
                if p.is_file()
            ),
            None,
        )
        if sample_ttf:
            with patch.object(wb_pdf, "_is_windows", return_value=False), patch.dict(
                os.environ, {"WB_PDF_FONT": str(sample_ttf)}
            ):
                pdf = wb_pdf.reply_pdf("ARB-LINUX", 998877, "CloudShop", "Здравствуйте!\n中文申诉")
                self.assertTrue(pdf.startswith(b"%PDF-"))

    def test_reverse_proxy_blocks_bootstrap_autologin_and_sets_secure_cookie(self):
        srv = app.LocalServer(("127.0.0.1", 0), app.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = "http://127.0.0.1:%d" % srv.server_port

        with patch.dict(os.environ, {"WB_TRUST_PROXY": "1"}):
            req = Request(
                base + "/api/auth/session",
                headers={"Host": "203.0.113.10", "X-Forwarded-For": "203.0.113.9"},
            )
            with build_opener().open(req, timeout=5) as resp:
                sess = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(sess["authenticated"])
            self.assertIsNone(sess["user"])
            self.assertTrue(sess["needsSetup"])

            setup_req = Request(
                base + "/api/auth/setup",
                data=json.dumps({"username": "cloudadmin", "password": "strong-password-1"}).encode("utf-8"),
                headers={
                    "Host": "203.0.113.10",
                    "X-Forwarded-For": "203.0.113.9",
                    "X-Forwarded-Proto": "https",
                    "Content-Type": "application/json",
                    "X-Workbench": "1",
                },
                method="POST",
            )
            with build_opener().open(setup_req, timeout=5) as resp:
                cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)


class SubAccountLogsAndAgentPlatformTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for p in (
            patch.object(shared, "DATA", Path(temp.name)),
            patch.dict(os.environ, {"WB_WORKBENCH_NO_IMPORT": "1", "WB_HOST": "127.0.0.1"}),
            patch.object(shared, "_protect", side_effect=lambda data, decrypt=False: bytes(data)),
        ):
            p.start()
            self.addCleanup(p.stop)
        app.initialize()
        self.root_sid = shared.save_store("主工作台一店", _fake_token("root-seller"), checked=True)
        self.agent_sid_token = _fake_token("agent-seller-1")

    def _start_server(self):
        srv = app.LocalServer(("127.0.0.1", 0), app.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return "http://127.0.0.1:%d" % srv.server_port

    def _req(self, opener, base, path, body=None, headers=None):
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            req_headers.setdefault("X-Workbench", "1")
        req = Request(base + path, data=data, headers=req_headers, method="POST" if body is not None else "GET")
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            raw = exc.read()
            return exc.code, (json.loads(raw.decode("utf-8")) if raw else {})

    def test_subaccount_logs_agent_permissions_whitelabel_and_isolation(self):
        base = self._start_server()
        admin_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        staff_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        agent_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        agent_staff_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

        self.assertEqual(
            200,
            self._req(admin_op, base, "/api/auth/setup", {"username": "root", "displayName": "总管理员", "password": "root-password-1"})[0],
        )
        status, root_staff = self._req(
            admin_op,
            base,
            "/api/users/save",
            {
                "username": "xiaowang",
                "displayName": "小王运营",
                "password": "staff-password-1",
                "permissions": ["overview", "rights", "logs"],
                "storeScope": "selected",
                "allowedStores": [self.root_sid],
            },
        )
        self.assertEqual(200, status)

        # Root sub-account performs an action -> logged with actor_name & role='staff'
        self.assertEqual(200, self._req(staff_op, base, "/api/auth/login", {"username": "xiaowang", "password": "staff-password-1"})[0])
        self.assertEqual(
            200,
            self._req(staff_op, base, "/api/cases/save", {"store": self.root_sid, "caseNo": "CASE-LOG-1", "nmId": 555, "text": "测试"})[0],
        )
        with closing(shared.db()) as c, c:
            with shared.actor_context(root_staff):
                shared.event("回复评价测试", "内容A", self.root_sid)

        # Admin queries sub-account work logs
        status, staff_logs = self._req(admin_op, base, "/api/logs?section=events&actor=staff&search=%E5%B0%8F%E7%8E%8B")
        self.assertEqual(200, status)
        self.assertGreaterEqual(staff_logs["total"], 1)
        self.assertEqual("staff", staff_logs["items"][0]["actor_role"])
        self.assertIn("xiaowang", staff_logs["items"][0]["actor_name"])

        # Admin creates an Agent with white-label branding
        status, agent = self._req(
            admin_op,
            base,
            "/api/agents/save",
            {
                "username": "xinghai_boss",
                "displayName": "星海代理",
                "password": "agent-password-1",
                "brandName": "星海跨境工作台",
                "brandSub": "专属运营台",
                "brandMark": "XH",
                "accentColor": "#1565c0",
                "slug": "xinghai",
                "domain": "xinghai.example.com",
                "footerText": "星海专属空间",
            },
        )
        self.assertEqual(200, status)
        self.assertEqual("agent", agent["role"])
        self.assertEqual("星海跨境工作台", agent["branding"]["brandName"])

        # Before login, ?brand=xinghai and custom Host return the white-label branding
        anon = build_opener()
        status, slug_sess = self._req(anon, base, "/api/auth/session?brand=xinghai")
        self.assertEqual(200, status)
        self.assertEqual("星海跨境工作台", slug_sess["branding"]["brandName"])
        self.assertEqual("#1565c0", slug_sess["branding"]["accentColor"])

        with patch.dict(os.environ, {"WB_TRUST_PROXY": "1", "WB_ALLOWED_HOSTS": "xinghai.example.com"}):
            status, host_sess = self._req(anon, base, "/api/auth/session", headers={"Host": "xinghai.example.com"})
            self.assertEqual(200, status)
            self.assertEqual("XH", host_sess["branding"]["brandMark"])

        # Agent logs in: gets all features + branding + CANNOT see root store or admin-only /api/agents
        self.assertEqual(200, self._req(agent_op, base, "/api/auth/login", {"username": "xinghai_boss", "password": "agent-password-1"})[0])
        status, agent_init = self._req(agent_op, base, "/api/init")
        self.assertEqual(200, status)
        self.assertEqual([], agent_init["stores"])  # root store is hidden!
        self.assertEqual("星海跨境工作台", agent_init["branding"]["brandName"])
        self.assertEqual(403, self._req(agent_op, base, "/api/agents")[0])
        self.assertEqual(403, self._req(agent_op, base, "/api/orders?store=" + self.root_sid)[0])

        # Agent adds a store -> bound to owner_agent_id = agent.id
        with patch.object(shared, "check_store", return_value="星海一店"):
            status, added = self._req(agent_op, base, "/api/stores/add", {"name": "星海一店", "token": self.agent_sid_token, "group": "new"})
        self.assertEqual(200, status)
        agent_sid = added["id"]
        self.assertEqual(agent["id"], shared.store(agent_sid)["owner_agent_id"])

        # Agent configures isolated Feishu URL -> does NOT leak into or overwrite root settings!
        status, ag_cfg = self._req(agent_op, base, "/api/settings", {"feishu_url": "https://abc.feishu.cn/sheets/AGENT123", "threshold": "35"})
        self.assertEqual(200, status)
        self.assertEqual("35", ag_cfg["threshold"])
        self.assertEqual("25", shared.setting("threshold"))
        self.assertNotEqual("https://abc.feishu.cn/sheets/AGENT123", shared.setting("feishu_url"))

        # Agent creates their own sub-account restricted to agent's store
        status, ag_staff = self._req(
            agent_op,
            base,
            "/api/users/save",
            {
                "username": "xh_kefu",
                "displayName": "星海客服",
                "password": "agent-staff-1",
                "permissions": ["overview", "messages", "products"],
                "storeScope": "selected",
                "allowedStores": [agent_sid, self.root_sid],  # attempting to include root_sid must be stripped!
            },
        )
        self.assertEqual(200, status)
        self.assertEqual([agent_sid], ag_staff["allowedStores"])
        self.assertEqual(agent["id"], ag_staff["parentId"])

        self.assertEqual(200, self._req(agent_staff_op, base, "/api/auth/login", {"username": "xh_kefu", "password": "agent-staff-1"})[0])
        status, ag_staff_init = self._req(agent_staff_op, base, "/api/init")
        self.assertEqual(200, status)
        self.assertEqual([agent_sid], [s["id"] for s in ag_staff_init["stores"]])
        self.assertEqual("星海跨境工作台", ag_staff_init["branding"]["brandName"])

        # Admin sees ALL agents' data & logs
        status, agents_res = self._req(admin_op, base, "/api/agents")
        self.assertEqual(200, status)
        self.assertEqual(1, agents_res["agents"][0]["stats"]["stores"])
        self.assertEqual(1, agents_res["agents"][0]["stats"]["staff"])

        status, ag_detail = self._req(admin_op, base, "/api/agents/detail?id=%d" % agent["id"])
        self.assertEqual(200, status)
        self.assertEqual([agent_sid], [s["id"] for s in ag_detail["stores"]])

        status, ag_logs = self._req(admin_op, base, "/api/logs?section=events&agentId=%d" % agent["id"])
        self.assertEqual(200, status)
        self.assertGreaterEqual(ag_logs["total"], 1)

        # Disabling the agent locks out BOTH the agent AND the agent's sub-account immediately!
        self.assertEqual(200, self._req(admin_op, base, "/api/agents/save", {"id": agent["id"], "enabled": False})[0])
        self.assertEqual(401, self._req(agent_op, base, "/api/init")[0])
        self.assertEqual(401, self._req(agent_staff_op, base, "/api/init")[0])


if __name__ == "__main__":
    unittest.main()
