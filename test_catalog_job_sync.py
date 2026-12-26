import unittest
from unittest.mock import patch

import history
import app
import catalog_card_verify
import shared
import wb_catalog
import wb_ops
import workflow


class CatalogJobSyncTests(unittest.TestCase):
    def setUp(self):
        from test_catalog import OnlineCatalogTest
        fixture = OnlineCatalogTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store = fixture.store

    def job(self, kind, fn):
        with patch.object(workflow.pool, "submit", side_effect=lambda run: run()):
            jid = workflow.job(kind, fn)["jobId"]
        return next(j for j in history.log_page("jobs", "", {})["items"] if j["id"] == jid)

    def test_unconfirmed_trash_submission_is_not_completed_in_job_history(self):
        mutations = []
        def wb(store, area, path, method="GET", body=None, **kwargs):
            if path.endswith("/delete/trash"):
                mutations.append(body["nmIDs"])
                return {}
            self.assertTrue(path.endswith("/get/cards/trash"))
            return {"cards": [], "cursor": {"total": 0}}
        with patch.object(wb_ops, "wb", side_effect=wb), patch.object(workflow.pool, "submit", side_effect=lambda run: run()):
            body = {"store":self.store["id"],"nmIds":[123],"confirm":"1","zeroStocks":False}
            jid = app.post_api("catalog/trash", body, {"role":"admin","id":1})["jobId"]
            job = history.log_page("jobs", "", {})["items"][0]
            self.assertEqual(job["id"], jid)
            # Clicking again while WB has yet to show the change does not issue a second write.
            self.assertEqual(wb_catalog.batch_trash(self.store,[123],False)["jobState"],"待复核")
        self.assertEqual(job["state"], "待核实")
        self.assertIn("回收站", job["detail"])
        self.assertEqual(mutations, [[123]])

        # A scan from before this request and a different store connection cannot settle it.
        catalog_card_verify.observe(self.store, [{"nmID":123}], True, started=0)
        catalog_card_verify.observe(dict(self.store,connection_version=self.store["connection_version"]+1),
                                    [{"nmID":123}],True)
        self.assertEqual(history.log_page("jobs", "", {})["items"][0]["state"],"待核实")
        catalog_card_verify.observe(self.store, [{"nmID": 123}], True)
        current = history.log_page("jobs", "", {})["items"][0]
        self.assertEqual(current["state"], "完成")
        self.assertIn("1", current["detail"])

    def test_job_keeps_quarantine_and_partial_results(self):
        for state in ("价格隔离", "部分完成", "待核实", "待复核", "失败"):
            job = self.job("批量调价", lambda: {"jobState": state, "detail": "WB 回执"})
            self.assertEqual((job["state"], job["detail"]), (state, "WB 回执"))
        self.assertEqual(self.job("普通任务", lambda: "已读取")["state"], "完成")

    def test_interactive_operations_queue_per_store_without_occupying_other_workers(self):
        queue, calls = [], []
        key = "catalog-inventory-" + self.store["id"]
        with patch.object(workflow.pool, "submit", side_effect=queue.append):
            first = workflow.job("批量调整仓库库存", lambda: calls.append(workflow.current_job_id()), key)
            second = workflow.job("批量调整仓库库存", lambda: calls.append(workflow.current_job_id()), key)
            self.assertTrue(second["queued"])
            self.assertEqual(len(queue), 1)
            with self.assertRaises(workflow.JobBusy):
                workflow.job("批量下架删除商品", lambda: None, key)
            other = workflow.job("批量调价", lambda: calls.append(workflow.current_job_id()), "catalog-prices-B")
            self.assertEqual(len(queue), 2)
            while queue:
                queue.pop(0)()
        self.assertEqual(calls,[first["jobId"],other["jobId"],second["jobId"]])
        self.assertNotIn(key, workflow.active)

    def test_indexed_page_offset_clamps_after_removal_and_stock_backoff_uses_cache(self):
        import catalog_cache as cache
        import direct_listing
        import time
        sid = self.store["id"]
        cache.touch(sid)
        now = int(time.time())
        cards = [{"nmID":i, "vendorCode":"SKU-123", "sizes":[{"chrtID":i}]} for i in range(1,24)]
        cache.remember(sid,cards,False,now)
        cache.remember(sid,[{"nmID":31,"vendorCode":"OTHER","sizes":[]}],False,now)
        cache.put(sid,"stock:9",{3:7},now-800)
        with wb_ops._connection() as db:
            db.execute("UPDATE catalog_sync SET cards_at=? WHERE store_id=?",(now,sid))
        direct_listing._cooldown(sid,"stocks",55)
        with patch.object(wb_ops,"_page",side_effect=AssertionError("cursor scan")), \
             patch.object(wb_ops,"_stock",side_effect=AssertionError("stock cooldown")), \
             patch.object(wb_catalog,"warehouses",return_value=[{"id":9,"name":"仓库"}]), \
             patch.object(wb_catalog,"_price_map",return_value={}):
            page = wb_catalog.catalog_page(self.store,search="SKU",limit=10,cursor={"offset":80})
        self.assertTrue(page["indexed"])
        self.assertEqual((page["totalMatched"],page["offset"]),(23,20))
        self.assertEqual([i["nmId"] for i in page["items"]],[3,2,1])
        self.assertEqual(page["items"][0]["totalStock"],7)
        self.assertGreaterEqual(page["pageRetryAt"],now+55)

    def test_rate_gate_shared_between_read_and_upload_but_not_shops_or_stock(self):
        clock = [100.]
        with patch.dict(wb_ops._limited_until,{},clear=True), patch.dict(wb_ops._next_request,{},clear=True), \
             patch.object(wb_ops,"monotonic",side_effect=lambda:clock[0]), \
             patch.object(wb_ops,"sleep",side_effect=lambda delay:clock.__setitem__(0,clock[0]+delay)), \
             patch.object(wb_ops,"_call_wb",side_effect=[shared.WBError("429",429,60), {}, {},
                 shared.WBError("429",429,2), {"ok":1},shared.WBError("timeout")]) as remote:
            with self.assertRaises(shared.WBError):
                wb_ops.wb(self.store,"prices","/api/v2/list/goods/filter")
            with self.assertRaisesRegex(shared.WBError,"60 秒"):
                wb_ops.wb(self.store,"prices","/api/v2/upload/task","POST")
            self.assertEqual(remote.call_count,1)
            wb_ops.wb(self.store,"marketplace","/api/v3/stocks/9","POST")
            wb_ops.wb(dict(self.store,id="other"),"prices","/api/v2/list/goods/filter")
            clock[0]+=60
            self.assertEqual(wb_ops.wb(self.store,"prices","/api/v2/upload/task","POST"),{"ok":1})
            with self.assertRaisesRegex(shared.WBError,"timeout"):
                wb_ops.wb(self.store,"prices","/api/v2/upload/task","POST")
            self.assertEqual(remote.call_count,6)

    def test_lost_trash_reply_and_late_read_error_are_followed_without_replaying(self):
        writes = []
        def wb(store, area, path, method="GET", body=None, **kwargs):
            if path.endswith("/delete/trash"):
                writes.append(body["nmIDs"])
                raise shared.WBError("WB 请求超时")
            return {"cards": [], "cursor": {"total": 0}}
        with patch.object(wb_ops, "wb", side_effect=wb), patch.object(
                catalog_card_verify, "observe", side_effect=ValueError("模拟提交后的读取故障")):
            run = lambda: wb_catalog.batch_trash(self.store, [222], False)
            first = self.job("批量下架删除商品", run)
            again = self.job("批量下架删除商品", run)
        self.assertEqual((first["state"], again["state"], writes), ("待核实", "待复核", [[222]]))
        self.assertIn("未取得明确回执", first["detail"])

    def test_connection_change_discards_partially_scanned_catalog(self):
        import catalog_cache
        sid = self.store["id"]
        catalog_cache.touch(sid)
        old = catalog_cache.status(sid)["revision"]
        with wb_ops._connection() as db:
            db.execute("INSERT INTO catalog_card_scan VALUES(?,?,1,0,'',1)", (sid,old))
            db.execute("INSERT INTO catalog_staged_cards VALUES(?,123,0,'','','1')", (sid,))
            db.execute("UPDATE stores SET connection_version=connection_version+1 WHERE id=?", (sid,))
            for table in ("catalog_staged_cards", "catalog_card_scan"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM "+table+" WHERE store_id=?", (sid,)).fetchone()[0],0)
        self.assertGreater(catalog_cache.status(sid)["revision"],old)
