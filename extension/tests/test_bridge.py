"""Exercise the real local extension endpoints and an old database using synthetic stores."""
import concurrent.futures
from contextlib import closing
import http.client
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import app
import shared
import workflow


class ExtensionHTTPTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="wb-bridge-test-")
        self.addCleanup(directory.cleanup)
        storage = patch.object(shared, "DATA", Path(directory.name))
        storage.start()
        self.addCleanup(storage.stop)
        # This test uses isolated placeholder store entries; no WB or Feishu calls are made.
        fixture = patch.object(shared, "reveal_text", return_value="fixture-only")
        fixture.start()
        self.addCleanup(fixture.stop)
        shared.init()
        with closing(shared.db()) as c, c:
            for name in ("shopA", "shopB"):
                c.execute("INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created) "
                          "VALUES(?,?,?,0,0,26,?,0)", (name, name, b"synthetic", int(time.time()) + 3600))
            c.execute("""CREATE TABLE listings(
                id INTEGER PRIMARY KEY,store_id TEXT,vendor TEXT,stage TEXT,detail TEXT DEFAULT '',
                nm INTEGER,task INTEGER,created INTEGER,updated INTEGER,next_at INTEGER DEFAULT 0,
                UNIQUE(store_id,vendor))""")
            c.execute("INSERT INTO listings(store_id,vendor,stage,created,updated) VALUES('shopA','OLD','提交中',0,0)")
        workflow.init()
        workflow.init()
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, body, token="", origin=None):
        port = self.server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Origin": origin or ("chrome-extension://" + "a"*32 if token else "http://127.0.0.1:" + str(port)),
                   "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        else:
            headers["X-Workbench"] = "1"
        with closing(connection):
            connection.request("POST", "/api/" + path, json.dumps(body), headers)
            r = connection.getresponse()
            return r.status, json.loads(r.read())

    def test_direct_store_scoping_receipt_and_duplicate(self):
        token_a = self.post("listing/launch", {"store": "shopA"})[1]["launchToken"]
        token_b = self.post("listing/launch", {"store": "shopB"})[1]["launchToken"]
        def send(method, extra=None, token=token_a, shop="shopA", origin=None):
            return self.post("extension/" + method, {"shopId": shop, **(extra or {})}, token, origin)
        self.assertEqual(send("session")[1]["route"], "wb-direct")
        self.assertEqual(send("session", shop="shopB")[0], 403)
        self.assertEqual(send("session", origin="https://example.invalid")[0], 403)
        self.assertEqual(send("bind", {"clientId": "101"})[0], 400)
        quote = {"date": "2026-12-15", "rate": 13.05, "source": "测试源", "note": ""}
        with patch("direct_listing.exchange_rate", return_value=quote):
            self.assertEqual(send("exchange-rate"), (200, quote))
            self.assertEqual(send("exchange-rate", shop="shopB")[0], 403)
        with patch("direct_listing.warehouses", return_value=[{"id": 123,"name":"FBS"}]):
            self.assertEqual(send("warehouses")[1]["warehouses"][0]["id"], 123)
        payload = {
            "stock": 12, "warehouseId": 123,
            "goods": {"offer_id":"QA-0017", "currency_code":"CNY",
                      "formData":{"name":"Test", "subject_id":[7,125], "length":10,
                                  "width":10, "height":10, "weightBrutto":"0.2"},
                      "primary_image":"https://example.invalid/a.jpg", "sizes_table":[{"price":99}]}
        }
        self.assertEqual(send("publish", payload, shop="shopB")[0], 403)
        with concurrent.futures.ThreadPoolExecutor(2) as executor:
            calls = [executor.submit(send, "publish", payload) for _ in range(2)]
            results = [future.result()[1] for future in calls]
        self.assertEqual(sorted(r["kind"] for r in results), ["accepted", "skip"])
        self.assertEqual(results[0]["listingId"], results[1]["listingId"])
        self.assertEqual(send("publish", payload, token_b, "shopB")[1]["kind"], "accepted")
        with closing(shared.db()) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM direct_listings").fetchone()[0], 2)
            self.assertEqual(c.execute("SELECT stage FROM listings WHERE vendor='OLD'").fetchone()[0], "待复核")

    def test_cloud_origin_and_extension_zip_download(self):
        port = self.server.server_address[1]
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", "/api/extension/package.zip")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "application/zip")
            raw = response.read()
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = set(zf.namelist())
            manifest = json.loads(zf.read("extension/manifest.json").decode("utf-8"))
            origins_js = zf.read("extension/workbench/origins.js").decode("utf-8")
        self.assertIn("extension/manifest.json", names)
        self.assertIn("extension/workbench/origins.js", names)
        self.assertFalse(any(n.startswith("extension/tests/") for n in names))
        self.assertEqual(manifest["version"], "1.6.1")
        self.assertNotIn("cookies", manifest["permissions"])
        self.assertFalse(any("shopbang" in host for host in manifest["host_permissions"]))
        self.assertIn("extension/lib/wb-workbook.js", names)
        self.assertIn("https://wb.example.com/*", manifest["host_permissions"])
        self.assertIn("https://www.wb.example.com/*", manifest["host_permissions"])
        self.assertIn("https://wb.example.com/*", manifest["content_scripts"][0]["matches"])
        self.assertIn("https://www.wb.example.com/*", manifest["content_scripts"][0]["matches"])
        self.assertIn("'https://wb.example.com'", origins_js)
        self.assertIn("'https://www.wb.example.com'", origins_js)
        token = self.post("listing/launch", {"store": "shopA"})[1]["launchToken"]
        allowed = {"wb.example.com", "www.wb.example.com", "203.0.113.10"}
        with patch.object(app, "_trust_proxy", return_value=True), patch.object(
            app, "_allowed_hosts", return_value=allowed
        ):
            for host in ("203.0.113.10", "wb.example.com", "www.wb.example.com"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                with closing(conn):
                    conn.request(
                        "POST",
                        "/api/extension/session",
                        json.dumps({"shopId": "shopA"}),
                        {
                            "Host": host,
                            "Origin": "chrome-extension://" + "a" * 32,
                            "Authorization": "Bearer " + token,
                            "Content-Type": "application/json",
                        },
                    )
                    res = conn.getresponse()
                    self.assertEqual(res.status, 200)
                    self.assertEqual(json.loads(res.read())["shopId"], "shopA")
            bad_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            with closing(bad_conn):
                bad_conn.request(
                    "POST",
                    "/api/extension/session",
                    json.dumps({"shopId": "shopA"}),
                    {
                        "Host": "evil.invalid",
                        "Origin": "chrome-extension://" + "a" * 32,
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                    },
                )
                self.assertEqual(bad_conn.getresponse().status, 403)


if __name__ == "__main__":
    unittest.main()

