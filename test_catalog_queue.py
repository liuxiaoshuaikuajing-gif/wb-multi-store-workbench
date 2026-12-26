"""Offline tests for the durable WB queue and verified staff attribution."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import auth
import catalog_cache
import catalog_queue as q
import catalog_price_sync
import shared
import wb_ops
import workflow
import worklog


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for p in (patch.object(shared,"DATA",Path(temp.name)), patch.object(wb_ops,"sleep"),
                  patch.object(q,"tick"), patch.object(wb_ops,"wb",side_effect=self.remote)):
            p.start()
            self.addCleanup(p.stop)
        shared.init()
        auth.init()
        catalog_cache.init()
        workflow.init()
        wb_ops.init_ops()
        self.now = int(time.time())
        self.agent = {"id":11,"role":"agent","username":"agent"}
        with wb_ops._connection() as db:
            db.execute("""INSERT INTO stores(id,name,credential,owner_agent_id,readonly,expires,scopes,sandbox,created)
                VALUES('A','店',X'',11,0,4102416000,26,0,1)""")
            db.executemany("""INSERT INTO users(id,parent_id,role,display_name,username,permissions,store_scope,created,updated,password_hash)
                VALUES(?,?,?,'',?,'["products"]','all',1,1,'x')""",
                [(11,None,"agent","owner"),(12,11,"staff","a"),(13,11,"staff","b"),(14,None,"agent","other")])
            self.users = {r["id"]:auth._public_user(r) for r in db.execute("SELECT * FROM users")}
            self.store = dict(db.execute("SELECT * FROM stores WHERE id='A'").fetchone())
        store = patch.object(shared,"store",return_value=self.store)
        store.start()
        self.addCleanup(store.stop)
        self.writes,self.prices,self.stock = [],{1:100,2:100},{1:4,2:8}
        self.failure = None
        self.duplicate = False
        self.pending = False

    def remote(self,store,area,path,method="GET",body=None,**kwargs):
        if path=="/api/v3/warehouses":
            return [{"id":26,"name":"甲仓","deliveryType":1}]
        if path=="/api/v3/stocks/26":
            if method=="PUT":
                self.writes.append(body["stocks"])
                if self.failure:
                    raise self.failure
                self.stock.update({s["chrtId"]:s["amount"] for s in body["stocks"]})
                return {}
            return {"stocks":[{"chrtId":cid,"amount":self.stock[cid]} for cid in body["chrtIds"] if cid in self.stock]}
        if path=="/api/v2/list/goods/filter":
            return {"data":{"listGoods":[{"nmID":nm,"currencyIsoCode4217":"CNY","discount":0,
                "sizes":[{"sizeID":nm,"price":self.prices[nm],"discountedPrice":self.prices[nm]}]}
                for nm in body["nmList"]]}}
        if path=="/api/v2/upload/task":
            self.writes.append(body["data"])
            if self.failure:
                raise self.failure
            self.prices.update({s["nmID"]:s["price"] for s in body["data"]})
            return {"data":{"id":112,"alreadyExists":self.duplicate}}
        if path.startswith("/api/v2/history/tasks?"):
            n = len(self.writes[-1])
            return {"data":{} if self.pending else {"status":3,"uploadID":112,"overAllGoodsNumber":n,"successGoodsNumber":n}}
        self.fail(path)

    def submit(self,uid,cid,amount,kind="stock",**extra):
        if kind=="stock":
            body = {"warehouseId":26,"updates":[{"chrtId":cid,"amount":amount,**extra}],"products":{str(cid):cid+10}}
        else:
            body = {"items":[{"nmId":cid,"price":amount,"currency":"CNY",**extra}]}
        return app.post_api("catalog/"+kind+"s",dict(body,store="A"),user=self.users[uid])

    def dispatch(self,kind="stock",urgent=0):
        q._dispatch(("A",1,kind,26 if kind=="stock" else 0,urgent))

    def report(self):
        return worklog.workload(self.agent,{})

    def view(self,uid=11):
        return q.status(self.store,self.users[uid],{"mode":"items"})

    def test_stock_group_replacement_actor_scope_and_idempotency(self):
        first = self.submit(12,1,5)
        self.submit(12,1,7)
        self.submit(13,2,9)
        self.assertEqual(self.view()["stock"],2)
        self.assertEqual(self.view(12)["stock"],1)
        self.assertEqual(self.report()["pendingStock"],2)
        with self.assertRaises(ValueError):
            self.submit(13,1,33)
        workflow.init()
        self.dispatch()
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.stock,{1:7,2:9})
        with wb_ops._connection() as db:
            q.reconcile(db)
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?",(first["jobId"],)).fetchone()[0],"已撤销")
        self.assertEqual(self.report()["summary"]["stock"],2)
        self.assertEqual({x["userId"]:x["stock"] for x in self.report()["byUser"]},{12:1,13:1})
        self.assertEqual(self.view()["total"],0)

    def test_mixed_price_batch_delayed_receipt_keeps_attribution(self):
        self.pending=True
        self.submit(12,1,88,"price")
        self.submit(13,2,90,"price")
        self.dispatch("price")
        self.assertEqual(self.report()["pendingPriceItems"],2)
        self.assertEqual(self.report()["summary"]["price"],0)
        self.pending=False
        with wb_ops._connection() as db:
            ref = db.execute("SELECT ref FROM catalog_price_batches").fetchone()[0]
        catalog_price_sync._check_batch(self.store,ref,0)
        with wb_ops._connection() as db:
            q.reconcile(db)
            q.reconcile(db)
        self.assertEqual(len(self.writes),1)
        self.assertEqual({r["userId"]:r["price"] for r in self.report()["byUser"]},{12:1,13:1})

    def test_stale_and_unchanged_dont_count_or_block_others(self):
        self.submit(12,1,80,"price",expectedPrice=85)
        self.submit(13,2,81,"price")
        self.dispatch("price")
        self.assertEqual(self.prices,{1:100,2:81})
        self.assertEqual(self.view()["review"],1)
        self.submit(12,1,9,expectedAmount=6)
        self.submit(13,2,8)
        self.dispatch()
        self.assertEqual(self.report()["summary"],{"stock":0,"price":1,"trash":0})
        self.assertEqual(self.view()["review"],2)

    def test_cancel_flush_priority_and_revoke(self):
        self.submit(12,1,55)
        identifier=self.view()["items"][0]["id"]
        with self.assertRaises(ValueError):
            q.command(self.store,self.users[13],{"action":"cancel","id":identifier})
        q.command(self.store,self.agent,{"action":"cancel","id":identifier})
        self.submit(12,1,45)
        self.submit(13,1,0)
        self.assertLessEqual(self.view()["due"],int(time.time()))
        self.dispatch(urgent=1)
        self.submit(12,2,55)
        q.command(self.store,self.agent,{"action":"flush"})
        with wb_ops._connection() as db:
            db.execute("UPDATE users SET enabled=0 WHERE id=12")
        self.dispatch()
        self.assertEqual(self.stock,{1:0,2:8})
        self.assertEqual(len(self.writes),1)

    def test_readback_missing_then_zero_and_repair_idempotency(self):
        self.stock.clear()
        self.submit(12,1,0)
        self.dispatch(urgent=1)
        self.assertEqual(self.report()["summary"]["stock"],1)
        with wb_ops._connection() as db:
            db.execute("UPDATE catalog_stock_checks SET user_id=12,actor_name='a'")
            db.execute("DELETE FROM catalog_work_units")
        worklog.repair_history()
        worklog.repair_history()
        self.assertEqual(self.report()["summary"]["stock"],1)

    def test_stock_limit_and_ambiguous_write(self):
        self.submit(12,1,55)
        self.failure=shared.WBError("限流",429,600)
        self.dispatch()
        self.assertGreaterEqual(self.view()["due"],self.now+600)
        self.assertEqual(self.view()["stock"],1)
        self.dispatch()
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.report()["summary"]["stock"],0)

    def test_ambiguous_price_never_replays_and_duplicate_never_counts(self):
        self.submit(12,1,78,"price")
        self.failure=shared.WBError("读取超时",500)
        self.dispatch("price")
        self.dispatch("price")
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.view()["checking"],1)
        self.failure=None
        self.duplicate=True
        self.submit(12,2,84,"price")
        self.dispatch("price")
        self.assertEqual(self.report()["summary"]["price"],0)

    def test_threshold_and_owner_specific_settings(self):
        body = dict(q.DEFAULTS,price=600,action="settings")
        q.command(self.store,self.agent,body)
        self.assertEqual(q.settings(11)["price"],600)
        self.assertEqual(q.settings(14)["price"],120)
        with self.assertRaises(PermissionError):
            q.command(self.store,self.users[12],body)
        with self.assertRaises(PermissionError):
            app.get_api("catalog/queue",{"store":"A"},user=self.users[14])
        q.enqueue(self.store,self.users[12],"price",{"items":[{"nmId":n,"price":8} for n in range(1,101)]})
        self.assertEqual(self.view()["price"],100)
        self.assertLessEqual(self.view()["due"],int(time.time()))
        q.stop_pending(self.store,[1,2])
        self.assertEqual(self.view()["price"],98)

    def test_stock_preview_change_does_not_replenish_sale(self):
        q.enqueue(self.store,self.users[12],"stock",{"warehouseId":26,
             "updates":[{"chrtId":1,"amount":50}],"products":{"1":11},"baseline":{"1":5}})
        self.submit(13,2,40)
        self.dispatch()
        self.assertEqual(self.stock,{1:4,2:40})
        self.assertEqual(self.view(12)["review"],1)
        self.assertEqual(self.report()["summary"]["stock"],1)

    def test_zero_has_one_owner_even_on_repeated_click_and_different_account(self):
        self.submit(12,1,0)
        with self.assertRaisesRegex(ValueError,"原操作人"):
            self.submit(13,1,0)
        self.dispatch(urgent=1)
        self.assertEqual(self.report()["items"][0]["userId"],12)

    def test_explicit_price_throttle_and_unconfirmed_stock_do_not_replay(self):
        self.submit(12,1,67,"price")
        self.failure=shared.WBError("WB 限流",429,90)
        self.dispatch("price")
        self.assertEqual(self.view()["price"],1)
        self.assertGreaterEqual(self.view()["due"],self.now+90)
        self.dispatch("price")
        self.assertEqual(len(self.writes),1)
        self.failure=shared.WBError("no reply",500)
        self.submit(13,2,5)
        self.dispatch()
        self.dispatch()
        self.assertEqual(len(self.writes),2)
        self.assertEqual(self.view()["checking"],1)
        self.assertEqual(self.report()["summary"]["stock"],0)

    def test_fast_readback_cannot_be_claimed_by_later_store_wide_job(self):
        self.submit(12,1,55,"price")
        self.submit(13,2,80,"price")
        self.dispatch("price")
        with wb_ops._connection() as db:
            ref=db.execute("SELECT ref FROM catalog_price_batches").fetchone()[0]
            self.assertEqual(catalog_price_sync.bind_job(db,ref,15)["jobState"],"已跳过")
            self.assertIsNone(db.execute("SELECT job_id FROM catalog_price_batches").fetchone()[0])
        self.assertEqual(self.report()["summary"]["price"],2)

    def test_late_applied_work_repair_and_confirmed_trash(self):
        with wb_ops._connection() as db:
            db.execute("INSERT INTO jobs(id,kind,user_id,actor_name,agent_id,created) VALUES(1,'批量调价',12,'a',11,?)",(self.now,))
            db.execute("INSERT INTO catalog_price_batches VALUES('later',0,'A',11,1,1,?,0,56,0)",(self.now,))
            db.execute("INSERT INTO catalog_price_targets VALUES('later',0,'A',1,55,NULL,'CNY','applied','')")
            db.execute("INSERT INTO catalog_price_targets VALUES('later',0,'A',2,55,NULL,'CNY','quarantine','')")
            db.execute("INSERT INTO jobs(id,kind,user_id,actor_name,agent_id,created) VALUES(2,'批量下架删除商品',13,'b',11,?)",(self.now,))
            db.execute("INSERT INTO catalog_card_checks VALUES(2,'A',1,11,11,1,?,'confirmed','已核对清零范围内 1 件商品的 FBS 仓库存。')",(self.now,))
        worklog.repair_history()
        worklog.repair_history()
        self.assertEqual(self.report()["summary"],{"stock":0,"price":1,"trash":1})
        catalog_price_sync._save_states("later",0,{2:("applied","")})
        self.assertEqual(self.report()["summary"]["price"],2)
