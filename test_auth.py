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
    payload = {"sid": seller, "acc": 1, "t": False, "s": 81662, "exp": 4_000_000_000}
    segment = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "eyJhbGciOiJub25lIn0." + segment + ".sig"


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

    def test_fbs_xlsx_download_is_authenticated_and_column_limited(self):
        import io
        import zipfile
        base = self._start_server()
        opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        body = {"scope":"matches","columns":["order_id","article"]}
        auth.setup_admin("owner","owner-pass")
        self.assertEqual(self._req(opener,base,"/api/orders/export",body)[0],401)
        self._req(opener,base,"/api/auth/login",{"username":"owner","password":"owner-pass"})
        req = Request(base+"/api/orders/export", data=json.dumps(body).encode(),
                      headers={"Content-Type":"application/json","X-Workbench":"1"})
        with opener.open(req, timeout=5) as response:
            self.assertEqual(response.status,200)
            self.assertEqual(response.headers.get_content_type(),app.order_export.MIME)
            self.assertIn(".xlsx",response.headers["Content-Disposition"])
            self.assertEqual(response.headers["Cache-Control"],"no-store")
            with zipfile.ZipFile(io.BytesIO(response.read())) as workbook:
                sheet = workbook.read("xl/worksheets/sheet1.xml").decode()
                self.assertIn("ord-1",sheet)
                self.assertIn("ART-1",sheet)
                self.assertNotIn("旗舰一店",sheet)
        for fields in ([], ["order_id","order_id"], ["secret"], ["destination"], ["lease"], [123]):
            self.assertEqual(self._req(opener,base,"/api/orders/export",dict(body,columns=fields))[0],400)

    def test_new_account_cannot_inherit_work_history_from_a_deleted_account(self):
        owner = auth.setup_admin("owner", "owner-password")
        with closing(shared.db()) as conn, conn:
            conn.execute("DROP TABLE IF EXISTS user_id_counter")
            conn.execute(
                "INSERT INTO events(at,level,action,detail,user_id,agent_id) VALUES(1,'info','旧工作记录','',43,52)"
            )
        auth.init()
        def make_agent(name):
            return auth.save_user({"username": name, "password": "agent-password", "role": "agent"}, acting_user=owner)
        first = make_agent("agent-one")
        self.assertGreater(first["id"], 52)
        auth.delete_user(first["id"], acting_user=owner)
        auth.init()
        second = make_agent("agent-two")
        self.assertGreater(second["id"], first["id"])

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
    def test_validate_replacement_feishu_credentials_before_committing_settings(self):
        import orders_feishu
        admin = auth.setup_admin("root","testuser123")
        agent = auth.save_user(dict(username="owneragent",role="agent",password="testuser123"),acting_user=admin)
        aid = agent["id"]
        shared.save_feishu("cli_prior","original-secret",agent_id=aid)
        shared.set_setting("schedule_enabled","1",agent_id=aid)
        body=dict(feishuApp="cli_new",feishuSecret="new-test-secret",threshold="38")
        with patch.object(orders_feishu,"_get_bytes",return_value=b'{"code":10014}'):
            with self.assertRaisesRegex(orders_feishu.FeishuError,"10014"):
                app.post_api("settings",body,user=agent)
        self.assertEqual(shared.feishu_credentials(agent_id=aid),("cli_prior","original-secret"))
        self.assertNotEqual(shared.setting("threshold",agent_id=aid),"38")
        self.assertFalse(shared.setting("feishu_recheck",agent_id=aid))
        with patch.object(orders_feishu,"_get_bytes",return_value=b'{"code":0,"tenant_access_token":"test"}'):
            result=app.post_api("settings",body,user=agent)
        self.assertNotIn("new-test-secret",str(result))
        self.assertNotIn("feishu_auth",result)
        self.assertEqual(shared.feishu_credentials(agent_id=aid),("cli_new","new-test-secret"))
        self.assertFalse(shared.setting("feishu_recheck",agent_id=aid))
        self.assertFalse(shared.setting("feishu_recheck"))
        self.assertEqual(shared.feishu_credentials(),("",""))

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

    def test_order_subjects_warehouses_pagination_and_scoped_manual_sync(self):
        admin = {"id": 1, "role": "admin"}
        agent = {"id": 7, "role": "agent"}
        staff = {"id": 8, "role": "staff", "parentId": 7, "permissions": ["orders"], "allowedStores": []}
        xi = shared.save_store("西安店", self.agent_sid_token, checked=True, owner_agent_id=7)
        he = shared.save_store("河北店", _fake_token("hebei-shop"), checked=True, owner_agent_id=9)
        shared.set_setting("threshold", "15", agent_id=7)
        with closing(shared.db()) as c, c:
            # The same warehouse number identifies different warehouses at different sellers.
            c.executemany("INSERT INTO wb_warehouses(store_id,warehouse_id,name,updated) VALUES(?,'100',?,1)",
                          [(self.root_sid, "合肥DPX"), (xi, "uni-西安店")])
            c.executemany("""INSERT INTO wb_orders(store_id,order_id,warehouse_id,store_name,created_at,nm_id,article,seller_price,cost)
                          VALUES(?,?,?,'店','2026-12-18T10:00:00+08:00','123','ABC','100','20')""",
                          [(self.root_sid,"M","100"), (he,"H","100"), (he,"empty","")] +
                          [(xi, str(i), "100") for i in range(52)])

        def orders(user=admin, **kw):
            return app.get_api("orders", kw, user=user)

        self.assertEqual(55, orders()["total"])
        main = orders(agentIds="main")["items"]
        self.assertEqual([(None, "合肥DPX", "正常")], [(r["owner_agent_id"],r["warehouse_name"],r["warning"]) for r in main])
        self.assertEqual(54, orders(agentIds="7,9,7")["total"])
        self.assertEqual(53, orders(agentIds="main,7")["total"])
        self.assertEqual(0, orders(agentIds="7", store=he)["total"])
        self.assertEqual(0, orders(agentIds="999")["total"])
        self.assertEqual(2, orders(agentId="9")["total"])
        self.assertTrue(all(not r["warehouse_name"] for r in orders(agentIds="9")["items"]))
        self.assertEqual(52, orders(agentIds="7,9", status="预警")["total"])
        self.assertEqual(0, orders(agentIds="7", search="合肥")["total"])
        self.assertEqual(52, orders(agentIds="7,9", search="UNI仓库")["total"])
        first = orders(agentIds="7,9", search="UNI")
        second = orders(agentIds="7,9", search="UNI", offset="50")
        self.assertEqual([52,50,2], [first["total"],len(first["items"]),len(second["items"])])
        self.assertEqual(52, len({r["order_id"] for r in first["items"] + second["items"]}))
        self.assertTrue(all(r["warehouse_name"]=="uni-西安店" and not r["purchase"]["canPay"] for r in first["items"]))
        self.assertEqual(0, orders(staff)["total"])
        staff["allowedStores"] = [xi]
        for who in (agent, staff):
            self.assertEqual(52, orders(who)["total"])
            with self.assertRaises(PermissionError):
                orders(who, agentIds="7,main")
            with self.assertRaises(PermissionError):
                app.post_api("sync", {"agentIds":"7,main"}, user=who)
        for invalid in ("7,", "invalid", "0", "main,all", []):
            with self.assertRaises(ValueError):
                orders(agentIds=invalid)
        with patch.object(app.workflow, "job", side_effect=lambda label,fn,key:fn()), \
             patch.object(app.workflow, "sync", return_value="ok") as sync:
            app.post_api("sync", {"agentIds":"7,9","export":True}, user=admin)
            self.assertCountEqual([xi,he],sync.call_args.args[0])
            self.assertTrue(sync.call_args.kwargs["export"])
            with self.assertRaises(ValueError):
                app.post_api("sync", {"agentIds":"999"}, user=admin)
            self.assertEqual(1,sync.call_count)

    def test_fbs_order_dates_use_beijing_boundaries_before_paging_and_status(self):
        admin = {"id": 1, "role": "admin"}
        other = shared.save_store("代理店", self.agent_sid_token, checked=True, owner_agent_id=7)
        with closing(shared.db()) as c, c:
            c.executemany("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,article)
                             VALUES(?,?,'测试',?,'ABC')""", [
                (self.root_sid, "before", "2026-12-17T23:59:59.999+08:00"),
                (self.root_sid, "first", "2026-12-18T00:00:00.000+08:00"),
                (self.root_sid, "last", "2026-12-18T23:59:59.999+08:00"),
                (self.root_sid, "next", "2026-12-19T00:00:00.000+08:00"),
                (other, "other", "2026-12-18T14:00:00.000+08:00"),
            ] + [(self.root_sid, str(i), "2026-12-18T14:00:59.999+08:00") for i in range(50)])

        def orders(**params):
            return app.get_api("orders", params, user=admin)

        day = dict(startDate="2026-12-18", endDate="2026-12-18")
        self.assertEqual(55, orders()["total"])
        self.assertEqual(53, orders(**day)["total"])
        page = orders(**day, agentIds="main", search="abc", offset="50")
        self.assertEqual(52, page["total"])
        self.assertEqual(2, len(page["items"]))
        self.assertEqual("first", page["items"][-1]["order_id"])
        self.assertEqual(50, orders(store=self.root_sid, startDate="2026-12-18T14:00",
                                    endDate="2026-12-18T14:00", status="待填成本")["total"])
        self.assertEqual(1, orders(startDate="2026-12-19")["total"])
        self.assertEqual(1, orders(endDate="2026-12-17T23:59")["total"])
        self.assertEqual(1, app.get_api("orders", day, user={"id":7, "role":"agent"})["total"])
        for invalid in ("2026-02-30", "2026-12-18T24:00", "bogus", "2026-12-18T13:01"):
            with self.assertRaises(ValueError):
                orders(startDate=invalid, endDate="2026-12-18T13:00")

    def test_feishu_alerts_share_store_scope_and_never_return_provider_details(self):
        sid = shared.save_store("代理店", self.agent_sid_token, checked=True, owner_agent_id=7, store_group="old")
        admin = {"id": 1, "role": "admin"}
        agent = {"id": 7, "role": "agent"}
        staff = {"id": 8, "role": "staff", "parentId": 7, "permissions": ["orders"], "allowedStores": []}
        now = app.datetime.now(app.workflow.CN)
        for aid in (None, 7):
            shared.set_setting("schedule_enabled", "1", agent_id=aid)
            shared.set_setting("daily_time", (now - app.timedelta(minutes=45)).strftime("%H:%M"), agent_id=aid)
        shared.set_setting("feishu_old_since", (now - app.timedelta(days=1)).date().isoformat(), agent_id=7)
        with closing(shared.db()) as c, c:
            for index, (store, minutes, canceled, managed) in enumerate([
                (sid, 80, 0, 0), (sid, 40, 0, 0), (sid, 60, 1, 0), (sid, 45, 0, 1),
                (sid, 6000, 0, 0), (self.root_sid, 50, 0, 0)
            ]):
                c.execute("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article,is_canceled,sheet_managed)
                             VALUES(?,?,'测试',?,'123','X',?,?)""",
                          (store, str(index), (now - app.timedelta(minutes=minutes)).isoformat(), canceled, managed))
        orders_sync._issue(sid, "飞书同步", "老店铺 " + now.strftime("%Y-%m"), "10014 secret-do-not-return")
        alerts = app.get_api("orders", {"search": "无匹配"}, user=agent)["feishuAlerts"]
        self.assertEqual([1], [a["count"] for a in alerts])
        self.assertIn("10014", alerts[0]["hint"])
        self.assertNotIn("secret", str(alerts))
        self.assertTrue(alerts[0]["canConfigure"])
        self.assertEqual([], app.get_api("orders", {}, user=staff)["feishuAlerts"])
        staff["allowedStores"] = [sid]
        self.assertFalse(app.get_api("orders", {}, user=staff)["feishuAlerts"][0]["canConfigure"])
        self.assertEqual(2, len(app.overview(None, user=admin)["feishuAlerts"]))
        self.assertEqual(1, len(app.get_api("orders", {"agentIds":"7"}, user=admin)["feishuAlerts"]))
        self.assertNotIn("10014", str(app.get_api("orders", {"agentIds":"main"}, user=admin)["feishuAlerts"]))
        self.assertNotIn("10014", str(app.overview(user=admin, sid=self.root_sid)["feishuAlerts"]))
        shared.set_setting("daily_time", (now - app.timedelta(minutes=10)).strftime("%H:%M"), agent_id=7)
        self.assertEqual(0, app.get_api("orders", {}, user=agent)["feishuAlerts"][0]["count"])
        shared.set_setting("schedule_enabled", "0", agent_id=7)
        self.assertEqual([], app.get_api("orders", {}, user=agent)["feishuAlerts"])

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
        _, ag1 = self._req(admin_op, base, "/api/agents/save", {"username": "xian", "displayName": "西安", "password": "pw-xian-123"})
        _, ag2 = self._req(admin_op, base, "/api/agents/save", {"username": "hebei", "displayName": "河北", "password": "pw-hebei-123"})

        self.assertEqual(200, self._req(ag1_op, base, "/api/auth/login", {"username": "xian", "password": "pw-xian-123"})[0])
        self.assertEqual(200, self._req(ag2_op, base, "/api/auth/login", {"username": "hebei", "password": "pw-hebei-123"})[0])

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
        with patch.object(shared, "check_store", return_value="西安一店"):
            status, added = self._req(ag1_op, base, "/api/stores/add", {"name": "西安一店", "token": self.agent_sid_token, "group": "new"})
        self.assertEqual(200, status)
        ag1_sid = added["id"]
        with closing(shared.db()) as c, c:
            c.execute(
                """INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,article,seller_price,order_amount,cost,is_canceled)
                   VALUES(?,'xian-ord-1','西安一店',?,'222','XIAN-ART','80','75','15',0)""",
                (ag1_sid, f"{today_str}T11:00:00+08:00"),
            )

        status, ag1_orders = self._req(ag1_op, base, "/api/orders")
        self.assertEqual(200, status)
        self.assertEqual(1, ag1_orders["total"])
        self.assertEqual(["xian-ord-1"], [x["order_id"] for x in ag1_orders["items"]])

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
                "username": "xian_all_staff",
                "displayName": "西安运营",
                "password": "pw-staff-123",
                "permissions": ["overview", "orders"],
                "storeScope": "all",
            },
        )
        self.assertEqual(200, status)
        self.assertEqual(200, self._req(ag1_staff_op, base, "/api/auth/login", {"username": "xian_all_staff", "password": "pw-staff-123"})[0])
        status, st_orders = self._req(ag1_staff_op, base, "/api/orders")
        self.assertEqual(200, status)
        self.assertEqual(["xian-ord-1"], [x["order_id"] for x in st_orders["items"]])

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
        self.assertEqual(403, self._req(ag1_op, base, "/api/orders?agentIds=main")[0])
        self.assertEqual(403, self._req(ag1_staff_op, base, "/api/orders?agentIds=main")[0])
        self.assertEqual(2, self._req(admin_op, base, f"/api/orders?agentIds=main%2C{ag1['id']}")[1]["total"])
        self.assertEqual(0, self._req(admin_op, base, f"/api/orders?agentIds={ag2['id']}")[1]["total"])


if __name__ == "__main__":
    unittest.main()
