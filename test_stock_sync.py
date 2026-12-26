"""WB inventory writes and subsequent reads through the catalog and takedown entry points."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog_cache
import shared
import wb_catalog
import wb_ops
import workflow


class StockSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for p in (patch.object(shared,"DATA",Path(self.temp.name)),patch.object(wb_ops,"sleep")):
            p.start()
            self.addCleanup(p.stop)
        shared.init()
        catalog_cache.init()
        workflow.init()
        self.store = {"id":"A","name":"甲店","owner_agent_id":None,"connection_version":1,"sandbox":False}
        with wb_ops._connection() as db:
            db.execute("""INSERT INTO stores(id,name,sandbox,readonly,scopes,expires,credential,created)
                VALUES('A','甲店',0,0,0,4102416000,X'',1)""")
        self.writes=[]
        self.reads=[]
        self.after=[]
        self.initial={1:4,2:8}
        self.write_error=None
        self.targets=[{"chrtId":1,"amount":12},{"chrtId":2,"amount":0}]
        self.staff={"id":9,"role":"staff","parentId":None,"username":"经办人"}

    def remote(self,store,area,path,method="GET",body=None,**kwargs):
        if path=="/api/v3/warehouses":
            return [{"id":26,"name":"甲仓","deliveryType":1}]
        self.assertEqual(path,"/api/v3/stocks/26")
        if method=="PUT":
            self.writes.append(body["stocks"])
            if self.write_error:
                raise self.write_error
            return {}
        self.assertEqual(method,"POST")
        self.reads.append(body["chrtIds"])
        values=self.after.pop(0) if self.writes and self.after else self.initial
        if isinstance(values,Exception):
            raise values
        return {"stocks":[{"chrtId":i,"amount":values[i]} for i in body["chrtIds"] if i in values]}

    def test_delayed_stock_converges_with_one_put(self):
        self.after=[{1:4,2:8},{1:12},{2:0}]
        with patch.object(wb_ops,"wb",side_effect=self.remote),shared.actor_context(self.staff):
            result=wb_catalog.batch_update_stocks(self.store,26,self.targets)
        self.assertEqual(result["confirmedCount"],2)
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.reads[-1],[2])
        self.assertEqual(catalog_cache.get("A","stock:26",[1,2])[2][0],0)

    def test_independent_stock_receipts_share_a_single_read_without_resending(self):
        import catalog_stock_verify as verification
        self.after=[{} for _ in range(6)]
        with patch.object(wb_ops,"wb",side_effect=self.remote), patch.object(shared,"store",return_value=self.store):
            results=[wb_catalog.batch_update_stocks(self.store,26,[item]) for item in self.targets]
            self.assertTrue(all(r["jobState"] == "待核实" for r in results))
            self.reads.clear()
            self.after=[{1:12,2:0}]
            verification.poll(int(time.time())+15)
        self.assertEqual(len(self.writes),2)
        self.assertEqual(len(self.reads),1)
        self.assertCountEqual(self.reads[0],[1,2])
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("select count(*) from catalog_stock_targets where state='ok'").fetchone()[0],2)

    def test_absent_zero_waits_restarts_and_counts_observed_once(self):
        import catalog_stock_verify as verification
        self.after=[{1:12},{},{}]
        with patch.object(wb_ops,"wb",side_effect=self.remote),shared.actor_context(self.staff):
            result=wb_catalog.batch_update_stocks(self.store,26,self.targets)
        self.assertEqual((result["jobState"],result["confirmedCount"]),("待核实",1))
        self.assertIsNone(catalog_cache.get("A","stock:26",[2])[2][0])
        self.assertIn(2,catalog_cache.get("A","pending-zero-stock:26",[2]))
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT sum(qty) FROM catalog_work_units").fetchone()[0],1)
            jid=db.execute("INSERT INTO jobs(kind,state,detail,created) VALUES('批量调整仓库库存','待核实','',0)").lastrowid
            verification.bind_job(db,result["stockReceipt"],jid)
        self.after=[{2:0}]
        with patch.object(shared,"store",return_value=self.store),patch.object(wb_ops,"wb",side_effect=self.remote):
            verification.poll(int(time.time())+200)
            verification.poll(int(time.time())+400)
        self.assertEqual(len(self.writes),1)
        self.assertNotIn(2,catalog_cache.get("A","pending-zero-stock:26",[2]))
        with wb_ops._connection() as db:
            self.assertEqual(db.execute("SELECT sum(qty) FROM catalog_work_units").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?",(jid,)).fetchone()[0],"完成")

    def test_zero_before_trash_waits_without_resending_or_moving_card(self):
        self.initial={1:7}
        self.after=[{1:7},{},{}]
        with patch.object(wb_ops,"wb",side_effect=self.remote),patch.object(wb_ops,"_by_id",return_value={"sizes":[{"chrtID":1}]}):
            with self.assertRaises(ValueError) as issue:
                wb_catalog.batch_trash(self.store,[101],True)
        self.assertEqual(getattr(issue.exception,"jobState",None),"待复核")
        self.assertIn("下架",str(issue.exception))
        self.assertEqual(len(self.writes),1)

    def test_takedown_requires_complete_fbs_list_and_preserves_known_positive_stock(self):
        for flag in ("isProcessing", "isDeleting"):
            whs = [{"id":26,"deliveryType":1,"name":"甲仓"},
                   {"id":27,"deliveryType":1,"name":"乙仓",flag:True}]
            with patch.object(wb_ops,"wb",return_value=whs) as calls:
                with self.assertRaisesRegex(ValueError,"变更"):
                    wb_catalog.batch_trash(self.store,[101],True,allow_unlisted=True)
            self.assertEqual(calls.call_count,1)
        catalog_cache.put("A","stock:26",{1:8},int(time.time())-86400)
        self.initial = {}
        with patch.object(wb_ops,"wb",side_effect=self.remote):
            with self.assertRaises(wb_ops.StockUnverified):
                wb_ops._clear_warehouse(self.store,26,[1],allow_unlisted=True)
        self.assertEqual(self.writes,[])

    def test_opted_in_double_absence_is_skipped_only_for_unlisted_sizes(self):
        self.initial={}
        with patch.object(wb_ops,"wb",side_effect=self.remote):
            with self.assertRaises(wb_ops.StockUnverified):
                wb_ops._clear_warehouse(self.store,26,[1])
            self.assertEqual(wb_ops._clear_warehouse(self.store,26,[1],allow_unlisted=True),1)
        self.assertEqual(self.writes,[])
        catalog_cache.put("A","stock:26",{1:6},int(time.time()))
        catalog_cache.put("A","stock:26",{1:None},int(time.time()))
        with patch.object(wb_ops,"wb",side_effect=self.remote), self.assertRaises(wb_ops.StockUnverified):
            wb_ops._clear_warehouse(self.store,26,[1],allow_unlisted=True)
        with patch.object(wb_ops,"_stock",side_effect=[{},shared.WBError("限流",429,90)]), self.assertRaises(wb_ops.StockUnverified):
            wb_ops._clear_warehouse(self.store,26,[2],allow_unlisted=True)
        self.assertEqual(self.writes,[])
        self.initial={2:6}
        self.after=[{},{},{}]
        with patch.object(wb_ops,"wb",side_effect=self.remote), self.assertRaises(wb_ops.StockUnverified):
            wb_ops._clear_warehouse(self.store,26,[2],allow_unlisted=True)
        self.assertEqual(self.writes,[[{"chrtId":2,"amount":0}]])

    def test_relative_stale_and_partial_409_never_resend(self):
        self.write_error=shared.WBError("WB 拒绝",409,wb_errors=({"code":"NotFound","message":"Unknown size","chrtIds":(2,)},))
        with patch.object(wb_ops,"wb",side_effect=self.remote),shared.actor_context(self.staff):
            for prior in (0,5):
                with self.assertRaisesRegex(ValueError,"本批未提交"):
                    wb_catalog.batch_update_stocks(self.store,26,[dict(self.targets[0],expectedAmount=prior)])
            self.assertFalse(self.writes)
            self.after=[{1:12}]
            result=wb_catalog.batch_update_stocks(self.store,26,self.targets)
        self.assertEqual((result["jobState"],result["confirmedCount"],result["failedCount"]),("部分完成",1,1))
        self.assertIn("NotFound",result["detail"])
        self.assertEqual(len(self.writes),1)

    def test_unacknowledged_put_and_limited_reads_never_trigger_another_put(self):
        import catalog_stock_verify as verification
        self.write_error=shared.WBError("连接 WB 结果未知")
        self.after=[shared.WBError("读取限流",429,200)]
        now=int(time.time())
        with patch.object(wb_ops,"wb",side_effect=self.remote),shared.actor_context(self.staff):
            result=wb_catalog.batch_update_stocks(self.store,26,self.targets)
            self.assertEqual(result["jobState"],"待核实")
            self.assertIn("限流",result["detail"])
            with self.assertRaisesRegex(ValueError,"限流"):
                wb_catalog.batch_update_stocks(self.store,26,self.targets)
            with patch.object(shared,"store",return_value=self.store):
                verification.poll(now+100)
                self.assertEqual(len(self.reads),2)
                self.after=[{1:12,2:0}]
                verification.poll(now+250)
        self.assertEqual(len(self.writes),1)
        with wb_ops._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM catalog_work_units").fetchone())

    def test_new_target_supersedes_old_and_store_reconnection_blocks_followup(self):
        import catalog_stock_verify as verification
        with patch.object(wb_ops,"wb",side_effect=self.remote),shared.actor_context(self.staff):
            self.after=[{},{},{}]
            first=wb_catalog.batch_update_stocks(self.store,26,[self.targets[0]])
            self.after=[self.initial,{},{},{}]
            same=wb_catalog.batch_update_stocks(self.store,26,[self.targets[0]])
            self.assertEqual((same["updatedCount"],len(self.writes)),(0,1))
            self.write_error=shared.WBError("WB 拒绝",409)
            rejected=wb_catalog.batch_update_stocks(self.store,26,[{"chrtId":1,"amount":15}])
            self.assertEqual(rejected["jobState"],"失败")
            with wb_ops._connection() as db:
                self.assertEqual(verification._result(db,first["stockReceipt"])["jobState"],"待核实")
            self.write_error=None
            self.after=[self.initial,{},{},{}]
            new=wb_catalog.batch_update_stocks(self.store,26,[{"chrtId":1,"amount":13}])
        with wb_ops._connection() as db:
            self.assertEqual(verification._result(db,first["stockReceipt"])["jobState"],"待复核")
            db.execute("UPDATE stores SET connection_version=2 WHERE id='A'")
        with patch.object(wb_ops,"wb") as calls:
            verification.poll(int(time.time())+900)
            calls.assert_not_called()
        with wb_ops._connection() as db:
            self.assertEqual(verification._result(db,new["stockReceipt"])["jobState"],"待复核")

    def test_all_fbs_warehouses_contribute_and_omission_stays_unknown(self):
        whs = [{"id":i,"name":str(i)} for i in range(1,9)]
        card = {"nmID":111,"sizes":[{"chrtID":1}]}
        with patch.object(wb_ops,"_page",return_value=([card],None)),patch.object(wb_catalog,"_price_map",return_value={}),patch.object(
            wb_catalog,"warehouses",return_value=whs
        ),patch.object(wb_catalog,"_read_wh_stock",side_effect=lambda s,w,ids:{1:w}):
            page = wb_catalog.catalog_page(self.store)
            self.assertEqual(page["items"][0]["totalStock"],36)
            self.assertGreater(page["items"][0]["stockAt"],0)
            self.assertEqual(len(page["items"][0]["stocks"]),8)
        with patch.object(wb_catalog,"_read_wh_stock",return_value={}):
            wb_catalog._stock_readings(self.store,8,[1],force=True)
        with patch.object(wb_ops,"_page",return_value=([card],None)),patch.object(wb_catalog,"_price_map",return_value={}),patch.object(
            wb_catalog,"warehouses",return_value=whs):
            self.assertIsNone(wb_catalog.catalog_page(self.store)["items"][0]["totalStock"])

