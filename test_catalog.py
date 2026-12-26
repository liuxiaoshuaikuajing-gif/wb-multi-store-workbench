import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import auth
import catalog_cache as cache
import catalog_sync
import shared
import wb_catalog
import wb_ops


def _tok(seller):
    payload = {"sid": seller, "acc": 1, "t": False, "s": 81662, "exp": 4_000_000_000}
    seg = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "eyJhbGciOiJub25lIn0." + seg + ".sig"


class OnlineCatalogTest(unittest.TestCase):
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
        with wb_catalog._wh_cache_lock:
            wb_catalog._wh_cache.clear()
        wb_catalog.invalidate_catalog_cache()
        app.initialize()
        self.sid = shared.save_store("测试主店", _tok("cat-seller"), checked=True)
        self.other_sid = shared.save_store("未授权店", _tok("other-seller"), checked=True)
        self.store = shared.store(self.sid)

    def test_stock_write_conflict_preserves_only_valid_size_identifiers(self):
        import io
        from urllib.error import HTTPError

        path = "/api/v3/stocks/123"
        errors = [{"code":"NotFound", "message":"Missing sizes",
                   "data":[{"chrtId":211, "unrelated":"hidden"}, {"chrtId":212}]}]
        with patch("urllib.request.build_opener") as opener:
            for payload,expected in ((errors,(211,212)),([dict(errors[0],data=[{"chrtId":211},{}])],())):
                opener.return_value.open.side_effect = HTTPError("https://example.invalid",409,"Conflict",{},
                                                               io.BytesIO(json.dumps(payload).encode()))
                with self.assertRaises(shared.WBError) as caught:
                    shared.wb(self.store,"marketplace",path,"PUT",{"stocks":[]})
                self.assertEqual(caught.exception.status,409)
                self.assertEqual(caught.exception.wb_errors,({"code":"NotFound","message":"Missing sizes","chrtIds":expected},))

    def test_catalog_browse_batch_prices_stocks_trash_and_recover(self):
        stock_state = {(101, 1001): 12, (101, 1002): 5, (102, 1001): 3, (102, 1002): 0}
        trashed = set()
        price_state = {
            2001: {"nmID": 2001, "vendorCode": "ART-A", "discount": 25, "currencyIsoCode4217": "CNY", "sizes": [{"sizeID": 1001, "price": 200, "discountedPrice": 150}]},
            2002: {"nmID": 2002, "vendorCode": "ART-B", "discount": 49, "currencyIsoCode4217": "CNY", "sizes": [{"sizeID": 1002, "price": 300, "discountedPrice": 153}]},
        }
        cards = [
            {
                "nmID": 2001,
                "vendorCode": "ART-A",
                "title": "商品A",
                "photos": [{"c246x328": "https://basket-01.wbbasket.ru/1.webp"}],
                "sizes": [{"chrtID": 1001, "techSize": "M", "skus": ["111"]}],
            },
            {
                "nmID": 2002,
                "vendorCode": "ART-B",
                "title": "商品B",
                "photos": [],
                "sizes": [{"chrtID": 1002, "techSize": "L", "skus": ["222"]}],
            },
        ]
        uploads = []

        def fake_wb(store, area, path, method="GET", body=None, **kwargs):
            if area == "content" and path == "/content/v2/get/cards/list":
                q = str((((body or {}).get("settings") or {}).get("filter") or {}).get("textSearch") or "")
                live = [c for c in cards if c["nmID"] not in trashed and (not q or q in str(c["nmID"]) or q in c["vendorCode"])]
                return {"cards": live, "cursor": {}}
            if area == "content" and path == "/content/v2/get/cards/trash":
                tr = [c for c in cards if c["nmID"] in trashed]
                return {"cards": tr, "cursor": {}}
            if area == "content" and path == "/content/v2/cards/delete/trash" and method == "POST":
                trashed.update(body["nmIDs"])
                return {"error": False}
            if area == "content" and path == "/content/v2/cards/recover" and method == "POST":
                for nm in body["nmIDs"]:
                    trashed.discard(nm)
                return {"error": False}
            if area == "prices" and path == "/api/v2/list/goods/filter" and method == "POST":
                return {"data": {"listGoods": [price_state[n] for n in body["nmList"] if n in price_state]}}
            if area == "prices" and path == "/api/v2/upload/task" and method == "POST":
                uploads.append(body["data"])
                return {"data": {"id": 88001}}
            if area == "prices" and path.startswith("/api/v2/history/tasks"):
                return {"data": {"uploadID": 88001, "status": 3}}
            if area == "marketplace" and path == "/api/v3/warehouses":
                return [
                    {"id": 101, "name": "合肥DPX", "deliveryType": 1, "isDeleting": False},
                    {"id": 102, "name": "香港仓", "deliveryType": 1, "isDeleting": False},
                    {"id": 103, "name": "停用仓", "deliveryType": 2, "isDeleting": True},
                ]
            if area == "marketplace" and path.startswith("/api/v3/stocks/"):
                wid = int(path.rsplit("/", 1)[-1])
                if method == "POST":
                    return {
                        "stocks": [
                            {"chrtId": cid, "amount": stock_state.get((wid, cid), 0)}
                            for cid in body["chrtIds"]
                        ]
                    }
                if method == "PUT":
                    for row in body["stocks"]:
                        stock_state[(wid, int(row["chrtId"]))] = int(row["amount"])
                    return {}
            raise AssertionError((area, path, method, body))

        with patch.object(wb_ops, "wb", side_effect=fake_wb), patch.object(wb_catalog, "sleep", lambda *_: None):
            page = wb_catalog.catalog_page(self.store)
            self.assertEqual(2, len(page["items"]))
            self.assertEqual([101, 102], [w["id"] for w in page["warehouses"]])  # deleted warehouse 103 filtered
            it1 = page["items"][0]
            self.assertEqual(200, it1["price"])
            self.assertEqual(25, it1["discount"])
            self.assertEqual(15, it1["totalStock"])  # 12 + 3

            # Batch update prices: 2002 already discount=49, price=300 -> skipped! 2001 changed!
            pr_res = wb_catalog.batch_update_prices(
                self.store,
                [{"nmId": 2001, "price": 240, "discount": 49}, {"nmId": 2002, "price": 300, "discount": 49}],
            )
            self.assertEqual(1, pr_res["submitted"])
            self.assertEqual(1, pr_res["skipped"])
            self.assertEqual([[{"nmID": 2001, "price": 240, "discount": 49}]], uploads)

            # Batch update stocks in warehouse 101
            st_res = wb_catalog.batch_update_stocks(
                self.store,
                101,
                [{"chrtId": 1001, "amount": 50}, {"chrtId": 1002, "amount": 5}],  # 1002 unchanged
            )
            self.assertEqual(1, st_res["updatedCount"])
            self.assertEqual(1, st_res["skippedCount"])
            self.assertEqual(50, stock_state[(101, 1001)])
            with self.assertRaises(ValueError):
                wb_catalog.batch_update_stocks(self.store, 103, [{"chrtId": 1001, "amount": 1}])

            # Batch trash with zero_stocks=True zeroes 1001 across BOTH 101 & 102 and moves to trash
            tr_res = wb_catalog.batch_trash(self.store, [2001], zero_stocks=True)
            self.assertEqual(1, tr_res["confirmed"])
            self.assertEqual(0, stock_state[(101, 1001)])
            self.assertEqual(0, stock_state[(102, 1001)])
            self.assertIn(2001, trashed)

            # Recover restores 2001
            rec_res = wb_catalog.batch_recover(self.store, [2001])
            self.assertEqual(1, rec_res["recovered"])
            self.assertNotIn(2001, trashed)

    def test_employee_work_counts_only_verified_stock_and_partial_price_receipts(self):
        actor={"id":77,"role":"staff","username":"employee","parentId":None}
        items=[{"chrtId":1,"amount":2},{"chrtId":2,"amount":0},{"chrtId":3,"amount":5}]
        with shared.actor_context(actor), patch.object(wb_catalog,"warehouses",return_value=[{"id":1,"name":"仓"}]), patch.object(
            wb_catalog,"_read_wh_stock",return_value={1:1,2:8,3:5}
        ), patch.object(wb_ops,"wb",return_value={}), patch.object(wb_ops,"_stock",return_value={1:2}):
            result = wb_catalog.batch_update_stocks(self.store,1,items)
            self.assertEqual(result["updatedCount"],2)
        price_meta={"uploadID":443,"status":5,"overAllGoodsNumber":2,"successGoodsNumber":1}
        with shared.actor_context(actor), patch.object(wb_catalog,"_check_upload_task",return_value=(None,{})), patch.object(
            wb_ops,"wb",return_value={"data":{"id":443,"alreadyExists":False}}
        ):
            wb_catalog._submit_price_payload(self.store,[{"nmID":1},{"nmID":2}],7)
        with wb_ops._connection() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT kind,qty,user_id FROM catalog_work_units")],[("stock",1,77)])
        with patch.object(wb_ops,"wb",return_value={"data":price_meta}) as remote:
            import time
            wb_catalog._pending_price_work(int(time.time())+100)
            wb_catalog._pending_price_work(int(time.time())+500)
            self.assertEqual(remote.call_count,1)
        wb_catalog._settle_price_work(self.store,443,price_meta)
        with wb_ops._connection() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT kind,qty,user_id FROM catalog_work_units ORDER BY id")],
                             [("stock",1,77),("price",1,77)])
        with shared.actor_context(dict(actor,id=78)), patch.object(wb_catalog,"_check_upload_task",return_value=(3,dict(price_meta,status=3))), patch.object(
            wb_ops,"wb",return_value={"data":{"id":443,"alreadyExists":True}}
        ):
            wb_catalog._submit_price_payload(self.store,[{"nmID":1},{"nmID":2}],0)
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_work_price_tasks").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT SUM(qty) FROM catalog_work_units").fetchone()[0],2)

    def test_employee_large_trash_counts_transitions_using_bounded_page_reads(self):
        from datetime import datetime,timezone
        import time

        requested=list(range(1,51))
        actor={"id":77,"role":"staff","username":"employee","parentId":None}
        deleted=False
        later=False
        stamp=datetime.now(timezone.utc).isoformat()
        def remote(store,area,path,method,body,**kwargs):
            nonlocal deleted
            if path.endswith("/delete/trash"):
                deleted=True
                return {}
            self.assertEqual(path,"/content/v2/get/cards/trash")
            ids = (requested if later else list(range(1,26))) if deleted else [1,2]
            return {"cards":[{"nmID":i,"trashedAt":stamp} for i in ids],"cursor":{"total":len(ids)}}
        with shared.actor_context(actor),patch.object(wb_ops,"wb",side_effect=remote) as mock:
            result=wb_catalog.batch_trash(self.store,requested,False)
        self.assertEqual((result["confirmed"],mock.call_count),(25,3))
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT SUM(qty) FROM catalog_work_units WHERE kind='trash'").fetchone()[0],23)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_work_trash_pending").fetchone()[0],25)
        later=True
        with patch.object(wb_ops,"wb",side_effect=remote) as mock:
            wb_catalog._pending_trash_work(int(time.time())+61)
            wb_catalog._pending_trash_work(int(time.time())+500)
            self.assertEqual(mock.call_count,1)
            self.assertTrue(mock.call_args.args[2].endswith("/get/cards/trash"))
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT SUM(qty) FROM catalog_work_units WHERE kind='trash'").fetchone()[0],48)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_work_trash_pending").fetchone()[0],0)

    def test_trash_audit_unavailable_does_not_block_submission_and_ambiguous_staff_are_skipped(self):
        from datetime import datetime,timezone
        import time

        submitted=[]
        def remote(store,area,path,method,body,**kwargs):
            if path.endswith("/delete/trash"):
                submitted.append(body["nmIDs"])
                return {}
            raise shared.WBError("稍后重试",429,44)
        actor={"id":77,"role":"staff","username":"employee","parentId":None}
        with shared.actor_context(actor),patch.object(wb_ops,"wb",side_effect=remote):
            result=wb_catalog.batch_trash(self.store,[22,23],False)
            self.assertEqual((submitted,result["confirmed"]),([[22,23]],0))
            self.assertEqual(result["pendingWork"],0)
            self.assertIn("可稍后刷新回收站核对",result["detail"])
        stamp=int(time.time())
        operations = set()
        for uid in (77,78):
            with shared.actor_context(dict(actor,id=uid)):
                operations.add(wb_catalog._queue_trash_work(self.store,shared.catalog_staff(self.store),stamp,{31},{31},{},None,False))
        wb_catalog._settle_trash_work(self.store,{31:{"trashedAt":datetime.fromtimestamp(stamp,timezone.utc).isoformat()}},operations)
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_work_units").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_work_trash_pending").fetchone()[0],0)

    def test_price_receipts_yield_to_active_backoff_and_share_wb_limit(self):
        import time
        now=int(time.time())
        with wb_ops._connection() as db:
            db.execute("""INSERT INTO catalog_work_price_tasks(store_id,task_id,expected,at,agent_id,user_id,
                       actor_name,store_name,due) VALUES(?,44,1,?,NULL,1,'员工','测试',?)""",(self.sid,now,now))
            db.execute("INSERT INTO direct_listing_backoff VALUES(?,'prices',?)",(self.sid,now+25))
        with patch.object(wb_ops,"wb",side_effect=shared.WBError("WB 限流",429,60)) as remote:
            wb_catalog._pending_price_work(now)
            self.assertFalse(remote.called)
            wb_catalog._pending_price_work(now+26)
            self.assertEqual(remote.call_count,1)
        self.assertGreaterEqual(cache.status(self.sid)["retry_at"],now+60)
        with wb_ops._connection() as db:
            self.assertGreaterEqual(db.execute("SELECT retry_at FROM direct_listing_backoff WHERE store_id=? AND bucket='prices'",
                                              (self.sid,)).fetchone()[0],now+60)

    def test_legacy_workload_uses_one_business_record_and_checks_original_price_time(self):
        import time
        from datetime import datetime,timezone

        actor={"id":77,"role":"staff","username":"employee","parentId":None}
        stamp=int(time.time())
        stock="仓库「华东」已更新并核对 8 个规格库存（跳过无变化 2 个）。"
        price="已向「测试主店」提交 2 个商品的批量调价（跳过未变更 0 个，任务号 123）。"
        trash="已将 3 个商品移入回收站（已确认在回收站 2 个；下架前已清零 3 个商品的全仓库存）。"
        with shared.actor_context(actor):
            shared.event("批量调整库存",stock,self.sid)
            shared.event("批量调整库存",stock)
            shared.event("批量调整库存",stock,self.sid,level="error")
            shared.event("批量调价",price,self.sid)
            shared.event("批量调价",price.replace("123","122"),self.sid)
            shared.event("批量调价",price.replace("123","456"),self.sid)
            shared.event("批量调价",price.replace("123","456"),self.sid)
            shared.event("批量下架删除商品",trash,self.sid)
            shared.event("批量下架删除商品",trash.replace("3 个","20 个"),self.sid)
        with wb_ops._connection() as db:
            db.execute("DELETE FROM settings WHERE key IN ('catalog_work_stock_history_v1','catalog_work_receipt_history_v1')")
        shared.init()
        shared.init()
        meta={"uploadID":123,"status":3,"overAllGoodsNumber":2,"successGoodsNumber":2}
        wb_catalog._settle_price_work(self.store,122,dict(meta,uploadID=122,uploadDate="2020-01-01T00:00:00Z"))
        with wb_ops._connection() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT task_id FROM catalog_work_price_tasks")],[123])
            self.assertCountEqual([tuple(r) for r in db.execute("SELECT kind,qty FROM catalog_work_units")],[("stock",8),("trash",2)])
        wb_catalog._settle_price_work(self.store,123,dict(meta,uploadDate=datetime.fromtimestamp(stamp,timezone.utc).isoformat()))
        with wb_ops._connection() as db:
            self.assertEqual(tuple(db.execute("SELECT kind,qty,user_id FROM catalog_work_units WHERE kind='price'").fetchone()),("price",2,77))

    def test_products_permission_and_store_isolation(self):
        staff_no_prod = auth.save_user(
            {
                "username": "u_noprod",
                "password": "password-123",
                "permissions": ["overview", "listings"],
                "storeScope": "selected",
                "allowedStores": [self.sid],
            }
        )
        staff_with_prod = auth.save_user(
            {
                "username": "u_prod",
                "password": "password-123",
                "permissions": ["products"],
                "storeScope": "selected",
                "allowedStores": [self.sid],
            }
        )
        with self.assertRaises(PermissionError):
            app.get_api("catalog", {"store": self.sid}, user=staff_no_prod)
        with self.assertRaises(PermissionError):
            app.post_api("catalog/prices", {"store": self.sid, "items": [{"nmId": 1, "price": 10}]}, user=staff_no_prod)
        with self.assertRaises(PermissionError):
            app.get_api("catalog", {"store": self.other_sid}, user=staff_with_prod)
        with self.assertRaises(PermissionError):
            app.get_api("catalog/status", {"store": self.other_sid}, user=staff_with_prod)
        with self.assertRaises(PermissionError):
            app.post_api("catalog/sync", {"store": self.other_sid}, user=staff_with_prod)
        with self.assertRaises(PermissionError):
            app.post_api("catalog/sync", {"store": self.sid}, user=staff_no_prod)

    def test_price_retry_honors_deadline_keeps_last_price_and_survives_a_closed_page(self):
        now = [1_800_000_000]
        card = {"nmID": 123, "vendorCode": "M-12", "sizes": []}
        price = {"nmID": 123, "discount": 25, "sizes": [{"price": 200, "discountedPrice": 150}]}
        replies = [{"data": {"listGoods": [price]}}, shared.WBError("rate exceeded", 429, 42),
                   {"data": {"listGoods": [{**price, "discount": 10}]}}]
        with patch("time.time", side_effect=lambda: now[0]), patch.object(wb_ops, "_page", return_value=([card], None)), \
             patch.object(wb_catalog, "warehouses", return_value=[]), patch.object(wb_ops, "wb", side_effect=replies) as api:
            page = wb_catalog.catalog_page(self.store)
            self.assertEqual(page["items"][0]["price"], 200)
            observed = now[0]
            now[0] += cache.FRESH + 1
            wb_catalog.invalidate_catalog_cache()
            page = wb_catalog.catalog_page(self.store)
            retry_at = now[0] + 42
            self.assertEqual(retry_at, page["sync"]["retry_at"])
            self.assertEqual((200, observed, True), tuple(page["items"][0][k] for k in ("price","priceAt","priceStale")))
            now[0] += 41
            self.assertEqual(wb_catalog.catalog_page(self.store)["sync"]["retry_at"], retry_at)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(cache.get(self.other_sid, "price", [123]), {})
            now[0] += 1
            with wb_ops._connection() as db:
                db.execute("UPDATE catalog_sync SET phase='idle',due=? WHERE store_id=?", (now[0]+3600, self.sid))
            catalog_sync.run(self.sid)
            self.assertEqual(cache.status(self.sid)["retry_at"], 0)
            result = wb_catalog.catalog_page(self.store)
            self.assertEqual(result["items"][0]["discount"], 10)
            self.assertFalse(result["items"][0]["priceStale"])
            self.assertEqual(api.call_count, 3)
            self.assertFalse(cache.get(self.sid, "retryPrice", [123]))

    def test_interrupted_active_scan_resumes_from_saved_wb_cursor(self):
        cursor = {"updatedAt": "2026-12-12T01:00:00Z", "nmID": 91}
        cache.queue(self.sid)
        revision = cache.status(self.sid)["revision"]
        first_page = ([{"nmID": 91}], cursor)
        with patch.object(wb_ops, "_page", side_effect=[first_page, shared.WBError("limit", 429, 60)]):
            with self.assertRaises(shared.WBError):
                catalog_sync._sync_cards(self.store, revision)
        self.assertEqual(cache.page(self.sid, False, "", 10, 0)[2], 0)
        with patch.object(wb_ops, "_page", side_effect=[([{"nmID": 90}], None), ([], None)]) as fetch:
            catalog_sync._sync_cards(self.store, revision)
            self.assertEqual(fetch.call_args_list[0].args[3], cursor)
        self.assertEqual([c["nmID"] for c in cache.page(self.sid, False, "", 10, 0)[0]], [91, 90])

    def test_complete_snapshot_reconciles_moves_removals_prices_and_stocks(self):
        cards = {False: [{"nmID": 1, "title": "旧", "sizes": [{"chrtID": 11}]}, {"nmID": 2}], True: []}
        prices = {1: 100, 2: 150, 3: 200}
        stocks = {11: 8, 33: 10}
        def fetch(store, area, path, method="GET", body=None, **kwargs):
            if area == "marketplace" and path.endswith("/warehouses"):
                return [{"id": 101, "name": "一仓"}]
            if area == "marketplace":
                return {"stocks": [{"chrtId": cid, "amount": stocks[cid]} for cid in body["chrtIds"]]}
            self.assertEqual(area, "prices")
            return {"data": {"listGoods": [{"nmID": nm, "discount": 0, "sizes": [{"price": prices[nm]}]} for nm in body["nmList"]]}}
        def list_cards(store, search, limit, cursor=None, trash=False):
            return cards[trash], None
        with patch.object(wb_ops, "wb", side_effect=fetch), patch.object(wb_ops, "_page", side_effect=list_cards):
            cache.queue(self.sid)
            catalog_sync.run(self.sid)
            self.assertEqual(cache.status(self.sid)["phase"], "idle")
            self.assertEqual(wb_catalog.catalog_page(self.store, search="旧")["items"][0]["totalStock"], 8)
            cards[False] = [{"nmID": 3, "title":"新", "sizes":[{"chrtID": 33}]}]
            cards[True] = [{"nmID": 1, "title": "已移除"}]
            cache.queue(self.sid)
            with patch.object(wb_ops, "_page", side_effect=[(cards[False],None), shared.WBError("中断", 503)]):
                with self.assertRaises(shared.WBError):
                    catalog_sync.run(self.sid)
            self.assertEqual(cache.page(self.sid,False,"",100,0)[2], 2)
            self.assertEqual(cache.status(self.sid)["cardPages"], 1)
            catalog_sync.run(self.sid)
            result = wb_catalog.catalog_page(self.store)
            self.assertEqual([(it["nmId"],it["price"],it["totalStock"]) for it in result["items"]], [(3,200,10)])
            self.assertEqual([it["nmId"] for it in wb_catalog.catalog_page(self.store,trash=True)["items"]], [1])
            self.assertEqual(wb_catalog.catalog_page(self.store,search="旧")["items"], [])

    def test_cache_retention_uses_observation_time_not_last_view(self):
        now = 1_800_000_000
        with patch("time.time", return_value=now):
            cache.touch(self.sid)
            for nm, at in [(1, now-cache.RETENTION), (2, now-cache.RETENTION+1)]:
                cache.remember(self.sid, [{"nmID":nm}], False, at)
                cache.put(self.sid, "price", {nm: {"price":10}}, at)
                cache.put(self.sid, "stock:9", {nm: 2}, at)
            for _ in range(2):
                self.assertEqual(set(cache.get(self.sid,"price",[1,2])), {2})
            cache.cleanup()
            with wb_ops._connection() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT nm FROM catalog_cards")], [2])
                self.assertEqual(set(map(tuple,db.execute("SELECT item,kind FROM catalog_readings"))),
                                 {(2,"price"),(2,"stock:9"),(2,"known-stock:9")})

    def test_store_wide_price_preview_and_batch_update(self):
        goods = [
            {"nmID": 3001, "vendorCode": "AI-A", "discount": 25, "sizes": [{"price": 200}]},
            {"nmID": 3002, "vendorCode": "AI-B", "discount": 49, "sizes": [{"price": 400}]},
            {"nmID": 3003, "vendorCode": "OTHER-C", "discount": 10, "sizes": [{"price": 100}]},
        ]
        sent = []

        def fake_wb(store, area, path, method="GET", body=None, **kwargs):
            if area == "prices" and path.startswith("/api/v2/list/goods/filter") and method == "GET":
                return {"data": {"listGoods": goods}}
            if area == "prices" and path == "/api/v2/upload/task" and method == "POST":
                sent.append(body["data"])
                return {"data": {"id": 99001}}
            if area == "prices" and path.startswith("/api/v2/history/tasks"):
                return {"data": {"uploadID": 99001, "status": 3}}
            raise AssertionError((area, path, method, body))

        with patch.object(wb_ops, "wb", side_effect=fake_wb), patch.object(wb_catalog, "sleep", lambda *_: None):
            prev = wb_catalog.batch_update_store_prices(
                self.store, price_mode="pct", price_val="10", disc_mode="fixed", disc_val="49", search="AI-", preview_only=True
            )
            self.assertEqual(3, prev["scanned"])
            self.assertEqual(2, prev["matched"])
            self.assertEqual(2, prev["changedCount"])
            self.assertEqual(0, prev["skipped"])
            self.assertEqual(220, prev["preview"][0]["newPrice"])
            self.assertEqual(49, prev["preview"][0]["newDiscount"])
            # OTHER-C unchanged since filtered out; 3002 has price 400 -> 440 even though discount stays 49
            self.assertEqual(440, prev["preview"][1]["newPrice"])
            self.assertIsNone(prev["preview"][1]["newDiscount"])

            res = wb_catalog.batch_update_store_prices(
                self.store, price_mode="pct", price_val="10", disc_mode="fixed", disc_val="49", search="AI-", preview_only=False
            )
            self.assertEqual(2, res["submitted"])
            self.assertEqual(
                [[{"price": 220, "discount": 49, "nmID": 3001}, {"price": 440, "nmID": 3002}]],
                sent,
            )

    def test_fuzzy_prefix_and_title_search_pagination(self):
        goods = [
            {"nmID": 4001, "vendorCode": "AI-12.7-1001", "discount": 10, "sizes": [{"price": 100, "discountedPrice": 90}]},
            {"nmID": 4002, "vendorCode": "AI-12.7-1002", "discount": 15, "sizes": [{"price": 200, "discountedPrice": 170}]},
            {"nmID": 4003, "vendorCode": "AI-12.7-1003", "discount": 20, "sizes": [{"price": 300, "discountedPrice": 240}]},
            {"nmID": 4004, "vendorCode": "AI-12.8-9999", "discount": 5, "sizes": [{"price": 400, "discountedPrice": 380}]},
        ]
        active_cards = [
            {"nmID": 4001, "vendorCode": "AI-12.7-1001", "title": "Шпилька AI-12.7-1001", "sizes": [{"skus": ["SKU4001"]}]},
            {"nmID": 4002, "vendorCode": "AI-12.7-1002", "title": "Шпилька AI-12.7-1002", "sizes": [{"skus": ["SKU4002"]}]},
            {"nmID": 4003, "vendorCode": "AI-12.7-1003", "title": "Шпилька AI-12.7-1003", "sizes": [{"skus": ["SKU4003"]}]},
            {"nmID": 4004, "vendorCode": "AI-12.8-9999", "title": "Усиленный кронштейн AI-12.8", "sizes": [{"skus": ["SKU4004"]}]},
        ]
        trash_cards = [
            {"nmID": 4099, "vendorCode": "AI-12.7-TRASH", "title": "Удалённый товар 12.7", "sizes": [{"skus": ["SKU4099"]}]},
            {"nmID": 4098, "vendorCode": "OTHER-TRASH", "title": "Другой товар", "sizes": [{"skus": ["SKU4098"]}]},
        ]

        def fake_wb(store, area, path, method="GET", body=None, **kwargs):
            if area == "marketplace" and path == "/api/v3/warehouses":
                return []
            if area == "prices" and path.startswith("/api/v2/list/goods/filter"):
                return {"data": {"listGoods": goods}}
            if area == "content" and path == "/content/v2/get/cards/list":
                flt = ((body or {}).get("settings") or {}).get("filter") or {}
                if flt.get("textSearch"):
                    return {"cards": [], "cursor": {"total": 0}}
                return {"cards": active_cards, "cursor": {"total": len(active_cards)}}
            if area == "content" and path == "/content/v2/get/cards/trash":
                return {"cards": trash_cards, "cursor": {"total": len(trash_cards)}}
            if area == "content" and path == "/content/v2/cards/filter":
                wanted = set((body or {}).get("nmID") or [])
                return {"cards": [c for c in active_cards if c["nmID"] in wanted]}
            raise AssertionError((area, path, method, body))

        with patch.object(wb_ops, "wb", side_effect=fake_wb):
            page1 = wb_catalog.catalog_page(self.store, search="AI-12.7", limit=2)
            self.assertEqual(3, page1["totalMatched"])
            self.assertEqual([4001, 4002], [item["nmId"] for item in page1["items"]])
            self.assertEqual({"offset": 2}, page1["cursor"])

            page2 = wb_catalog.catalog_page(self.store, search="AI-12.7", limit=2, cursor=page1["cursor"])
            self.assertEqual(3, page2["totalMatched"])
            self.assertEqual([4003], [item["nmId"] for item in page2["items"]])
            self.assertIsNone(page2["cursor"])

            # Multi-token match and case-insensitive substring fallback on product title
            tok = wb_catalog.catalog_page(self.store, search="ai-12.7 1002", limit=10)
            self.assertEqual([4002], [item["nmId"] for item in tok["items"]])

            title_res = wb_catalog.catalog_page(self.store, search="кронштейн", limit=10)
            self.assertEqual(1, title_res["totalMatched"])
            self.assertEqual([4004], [item["nmId"] for item in title_res["items"]])

            trash_res = wb_catalog.catalog_page(self.store, search="12.7", trash=True, limit=10)
            self.assertEqual(1, trash_res["totalMatched"])
            self.assertEqual([4099], [item["nmId"] for item in trash_res["items"]])


if __name__ == "__main__":
    unittest.main()
