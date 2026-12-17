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

    def test_claims_provider_is_store_scoped_and_separate_from_agent_plugin(self):
        import hashlib
        import io
        import zipfile
        base = self._start_server()
        browser = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        service = build_opener()
        self._req(browser,base,"/api/auth/setup",{"username":"owner","password":"owner-pass"})
        code, bundle = self._req(browser,base,"/api/rights/plugin.zip",binary=True)
        self.assertEqual(code,200)
        with zipfile.ZipFile(io.BytesIO(bundle)) as package:
            self.assertIn("arbitration-extension/manifest.json",package.namelist())
        _, normal = self._req(browser,base,"/api/arbitration/token",{"label":"Test"})
        path = "/api/arbitration/heartbeat"
        body = {"store":self.s1_id,"ok":True}
        self.assertEqual(self._req(service,base,path,body,{"Authorization":"Bearer "+normal["token"]})[0],403)
        key = "test-provider-key-" * 3
        headers = {"Authorization":"Bearer "+key}
        with patch.dict(os.environ,{"WB_CLAIMS_PROVIDER_KEYS":json.dumps({self.s1_id:hashlib.sha256(key.encode()).hexdigest()})}):
            _, result = self._req(service,base,"/api/arbitration/status",headers=headers)
            self.assertEqual([r["id"] for r in result["stores"]],[self.s1_id])
            self.assertEqual(self._req(service,base,path,dict(body,store=self.s2_id),headers)[0],403)
            self.assertEqual(self._req(browser,base,"/api/rights/configure",dict(body,enabled=True))[0],200)
            self.assertEqual(self._req(service,base,path,body,headers)[0],200)

    def test_manual_case_routes_share_the_queue_and_enforce_user_store_scope(self):
        base = self._start_server()
        owner = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        staff = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        plugin = build_opener()
        self._req(owner, base, "/api/auth/setup", {"username":"owner","password":"owner-pass"})
        auth.save_user({"username":"clerk","password":"clerk-pass","permissions":["rights"],
                        "storeScope":"selected","allowedStores":[self.s1_id]})
        self._req(staff, base, "/api/auth/login", {"username":"clerk","password":"clerk-pass"})
        _, creds = self._req(staff, base, "/api/arbitration/token", {"label":"Manual test"})
        headers = {"Authorization":"Bearer "+creds["token"]}
        case = {"store":self.s1_id,"caseNo":"WB-1001","nmIds":[12345,67890]}
        manual_path = "/api/arbitration/manual"
        with patch.dict(os.environ,{"WB_CLAIMS_PROVIDER_KEYS":"{}"}), patch.object(wb_ops,"wb") as remote:
            self.assertEqual(self._req(plugin,base,manual_path,case)[0],401)
            self.assertEqual(self._req(staff,base,"/api/rights/manual",dict(case,store=self.s2_id))[0],403)
            self.assertEqual(self._req(plugin,base,manual_path,dict(case,store=self.s2_id),headers)[0],403)
            code, first = self._req(staff,base,"/api/rights/manual",case)
            self.assertEqual(code,200,first)
            self.assertEqual(first["phase"],"manual_processing")
            code, again = self._req(plugin,base,manual_path,dict(case,nmIds=["67890","12345"]),headers)
            self.assertEqual((code,again["store"],again["claim"]),(200,self.s1_id,"WB-1001"))
            status_url = manual_path+"?store="+self.s1_id+"&claimId=WB-1001"
            code, status = self._req(plugin,base,status_url,headers=headers)
            self.assertEqual((code,status["phase"]),(200,"manual_processing"))
            self.assertEqual(self._req(plugin,base,status_url.replace(self.s1_id,self.s2_id),headers=headers)[0],403)
            self.assertEqual(self._req(staff,base,"/api/rights/manual",dict(case,nmIds=[11111]))[0],400)
            remote.assert_not_called()

        trashed = set()
        quantities = {1:{71:4,72:0}, 2:{71:3,72:8}}
        def seller_api(store, area, path, method="GET", body=None, **kwargs):
            self.assertEqual(store["id"], self.s1_id)
            if path.startswith("/content/v2/get/cards/"):
                nm = int(body["settings"]["filter"]["textSearch"])
                present = nm==12345 and path.endswith("/trash")==bool(nm in trashed)
                return {"cards":[{"nmID":nm,"sizes":[{"chrtID":71},{"chrtID":72}]}] if present else []}
            if path == "/api/v3/warehouses":
                return [{"id":w,"deliveryType":1} for w in quantities]
            if path.startswith("/api/v3/stocks/"):
                stock = quantities[int(path.rsplit("/",1)[1])]
                if method=="POST":
                    return {"stocks":[{"chrtId":i,"amount":stock[i]} for i in body["chrtIds"]]}
                self.assertEqual(method,"PUT")
                for item in body["stocks"]:
                    self.assertEqual(item["amount"],0)
                    stock[item["chrtId"]]=0
                return {}
            self.assertEqual((method,path,body),("POST","/content/v2/cards/delete/trash",{"nmIDs":[12345]}))
            self.assertFalse(trashed)
            self.assertTrue(all(n==0 for stock in quantities.values() for n in stock.values()))
            trashed.add(12345)
            return {}

        with patch.object(wb_ops,"wb",side_effect=seller_api):
            for _ in range(4):
                if not app.rights_auto.run_manual_one():
                    break
            code, status = self._req(plugin,base,status_url,headers=headers)
            self.assertEqual((code,status["phase"]),(200,"manual_pdf"),status)
            self.assertEqual([p["state"] for p in status["products"]],["archived","absent"])
            self.assertEqual(trashed,{12345})
        for opener, creds in ((plugin,headers),(staff,None)):
            code, pdf = self._req(opener,base,status["pdfUrl"],headers=creds,binary=True)
            self.assertEqual(code,200)
            self.assertTrue(pdf.startswith(b"%PDF-") and b"%%EOF" in pdf)
        self.assertEqual(self._req(plugin,base,status["pdfUrl"].replace(self.s1_id,self.s2_id),headers=headers)[0],403)

    def test_private_image_validation_checks_permissions_before_serving_cached_bytes(self):
        import catalog_cache
        import image_cache

        catalog_cache.init()
        image_cache.init()
        base = self._start_server()
        owner = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        staff = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.assertEqual(200, self._req(owner, base, "/api/auth/setup", {"username":"owner", "password":"owner-pass"})[0])
        auth.save_user({"username":"worker", "password":"worker-pass", "permissions":["orders", "products"],
                        "storeScope":"selected", "allowedStores":[self.s2_id]})
        self.assertEqual(200, self._req(staff, base, "/api/auth/login", {"username":"worker", "password":"worker-pass"})[0])
        photo = "https://basket-01.wbbasket.ru/vol1/part1/111/images/"
        catalog_cache.remember(self.s1_id, [{"nmID":111, "photos":[{"tm":photo+"tm/1.webp", "big":photo+"big/1.webp"}]}],
                               False, int(time.time()))
        order = "/api/order-image?store=" + self.s1_id + "&order=ord-1&size=thumb"
        product = "/api/product-image?store=" + self.s1_id + "&nm=111&size="
        def fetch(req, limit):
            return b"RIFF0000WEBP" + req.full_url.encode("ascii")
        with patch("orders_feishu._get_bytes", side_effect=fetch) as cdn:
            with owner.open(base + order) as response:
                thumb = response.read()
                tag = response.headers["ETag"]
                self.assertIn("private", response.headers["Cache-Control"])
                self.assertEqual(response.headers["Vary"], "Cookie")
            self.assertIn(b"/tm/", thumb)
            headers = {"If-None-Match":"W/" + tag}
            self.assertEqual(304, self._req(owner, base, product+"thumb", headers=headers, binary=True)[0])
            self.assertEqual(403, self._req(staff, base, order, headers=headers, binary=True)[0])
            self.assertEqual(403, self._req(staff, base, product+"thumb", headers=headers, binary=True)[0])
            self.assertEqual(1, cdn.call_count)
            status, full = self._req(owner, base, product+"full", headers=headers, binary=True)
            self.assertEqual(status, 200)
            self.assertIn(b"/big/", full)
            self.assertEqual(2, cdn.call_count)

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

        # Exercise WB's registration-region check through both agent binding routes.
        with patch.object(shared, "wb", return_value={"country": "hk", "tradeMark": "星海一店"}):
            status, added = self._req(agent_op, base, "/api/stores/add", {"name": "星海一店", "token": self.agent_sid_token, "group": "new"})
        self.assertEqual(200, status)
        agent_sid = added["id"]
        self.assertEqual(agent["id"], shared.store(agent_sid)["owner_agent_id"])
        with patch.object(shared, "wb", return_value={"country": " HK ", "name": "星海一店"}):
            status, checked = self._req(agent_op, base, "/api/stores/check", {"store": agent_sid})
        self.assertEqual((status, checked["message"]), (200, "连接成功 · 星海一店"))
        for region in ("CN", None):
            with self.subTest(region=region), patch.object(shared, "wb", return_value={"country": region}):
                self.assertEqual(shared.check_store({"sandbox": False}), "WB 店铺")
        with patch.object(shared, "wb", return_value={"country": "ru"}):
            foreign = _fake_token("foreign-seller")
            status, _ = self._req(agent_op, base, "/api/stores/add", {"token": foreign})
        self.assertEqual(status, 400)
        self.assertNotIn(shared.token_meta(foreign)["id"], [s["id"] for s in shared.stores()])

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

    def test_agent_orders_overview_and_jobs_never_leak_root_data(self):
        base = self._start_server()
        admin_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        ag1_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        ag2_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        ag1_staff_op = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

        self.assertEqual(200, self._req(admin_op, base, "/api/auth/setup", {"username": "boss", "password": "pw-boss-123"})[0])
        today_str = app.datetime.now(app.workflow.CN).date().isoformat()
        with closing(shared.db()) as c, c:
            c.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article,seller_price,order_amount,cost,is_canceled)
                   VALUES(?,'root-ord-1','总部直营店',?,'111','ROOT-ART','100','90','20',0)""",
                (self.root_sid, f"{today_str}T10:00:00+08:00"),
            )
            c.execute("INSERT INTO jobs(kind,state,detail,created,agent_id) VALUES('总部同步','完成','secret',1000,NULL)")

        status, ag1 = self._req(ag1_op, base, "/api/agents/save", None)  # admin creates both agents
        self.assertEqual(401, status)
        _, ag1 = self._req(admin_op, base, "/api/agents/save", {"username": "agent_a", "displayName": "示例甲", "password": "pw-agent_a-123"})
        _, ag2 = self._req(admin_op, base, "/api/agents/save", {"username": "agent_b", "displayName": "示例乙", "password": "pw-agent_b-123"})

        self.assertEqual(200, self._req(ag1_op, base, "/api/auth/login", {"username": "agent_a", "password": "pw-agent_a-123"})[0])
        self.assertEqual(200, self._req(ag2_op, base, "/api/auth/login", {"username": "agent_b", "password": "pw-agent_b-123"})[0])

        # Agent with 0 stores sees 0 orders, 0 overview counts/costs, and no root jobs
        status, ag2_orders = self._req(ag2_op, base, "/api/orders")
        self.assertEqual(200, status)
        self.assertEqual(0, ag2_orders["total"])
        self.assertEqual([], ag2_orders["items"])
        status, ag2_ov = self._req(ag2_op, base, "/api/overview")
        self.assertEqual(200, status)
        self.assertEqual(0, ag2_ov["period"]["orders"])
        self.assertEqual(0.0, ag2_ov["costSummary"]["totalCost"])
        self.assertEqual([], ag2_ov["recent"])
        status, ag2_logs = self._req(ag2_op, base, "/api/logs")
        self.assertEqual(200, status)
        self.assertEqual([], ag2_logs["events"])
        self.assertEqual([], ag2_logs["jobs"])

        # Agent 1 adds own store and creates an order -> sees only own store, never root store
        with patch.object(shared, "check_store", return_value="示例甲一店"):
            status, added = self._req(ag1_op, base, "/api/stores/add", {"name": "示例甲一店", "token": self.agent_sid_token, "group": "new"})
        self.assertEqual(200, status)
        ag1_sid = added["id"]
        with closing(shared.db()) as c, c:
            c.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article,seller_price,order_amount,cost,is_canceled)
                   VALUES(?,'agent_a-ord-1','示例甲一店',?,'222','TEST-A-ART','80','75','15',0)""",
                (ag1_sid, f"{today_str}T11:00:00+08:00"),
            )

        status, ag1_orders = self._req(ag1_op, base, "/api/orders")
        self.assertEqual(200, status)
        self.assertEqual(1, ag1_orders["total"])
        self.assertEqual(["agent_a-ord-1"], [x["order_id"] for x in ag1_orders["items"]])

        status, ag1_ov = self._req(ag1_op, base, "/api/overview")
        self.assertEqual(200, status)
        self.assertEqual(1, ag1_ov["period"]["orders"])
        self.assertEqual(15.0, ag1_ov["costSummary"]["totalCost"])

        # Agent's sub-account with storeScope="all" is STILL scoped strictly to agent1's tenant!
        status, _ = self._req(
            ag1_op,
            base,
            "/api/users/save",
            {
                "username": "agent_a_all_staff",
                "displayName": "示例甲运营",
                "password": "pw-staff-123",
                "permissions": ["overview", "orders"],
                "storeScope": "all",
            },
        )
        self.assertEqual(200, status)
        self.assertEqual(200, self._req(ag1_staff_op, base, "/api/auth/login", {"username": "agent_a_all_staff", "password": "pw-staff-123"})[0])
        status, st_orders = self._req(ag1_staff_op, base, "/api/orders")
        self.assertEqual(200, status)
        self.assertEqual(["agent_a-ord-1"], [x["order_id"] for x in st_orders["items"]])

        # Admin overview aggregates root + all agents AND can switch cleanly to main / individual agents
        status, admin_all_ov = self._req(admin_op, base, "/api/overview")
        self.assertEqual(200, status)
        self.assertEqual(2, admin_all_ov["period"]["orders"])
        self.assertEqual(35.0, admin_all_ov["costSummary"]["totalCost"])
        summary_by_id = {x["agentId"]: x for x in admin_all_ov["agentSummary"]}
        self.assertEqual(1, summary_by_id["main"]["orders"])
        self.assertEqual(20.0, summary_by_id["main"]["costTotal"])
        self.assertEqual(1, summary_by_id[str(ag1["id"])]["orders"])
        self.assertEqual(15.0, summary_by_id[str(ag1["id"])]["costTotal"])
        self.assertEqual(0, summary_by_id[str(ag2["id"])]["orders"])

        status, admin_main_ov = self._req(admin_op, base, "/api/overview?agentId=main")
        self.assertEqual(200, status)
        self.assertEqual(1, admin_main_ov["period"]["orders"])
        self.assertEqual(20.0, admin_main_ov["costSummary"]["totalCost"])

        status, admin_ag1_ov = self._req(admin_op, base, f"/api/overview?agentId={ag1['id']}")
        self.assertEqual(200, status)
        self.assertEqual(1, admin_ag1_ov["period"]["orders"])
        self.assertEqual(15.0, admin_ag1_ov["costSummary"]["totalCost"])

        status, admin_ag2_ov = self._req(admin_op, base, f"/api/overview?agentId={ag2['id']}")
        self.assertEqual(200, status)
        self.assertEqual(0, admin_ag2_ov["period"]["orders"])
        self.assertEqual(0.0, admin_ag2_ov["costSummary"]["totalCost"])

        # Non-admin cannot switch overview agent scope
        self.assertEqual(403, self._req(ag1_op, base, "/api/overview?agentId=main")[0])
        self.assertEqual(403, self._req(ag1_staff_op, base, "/api/overview?agentId=main")[0])


if __name__ == "__main__":
    unittest.main()
