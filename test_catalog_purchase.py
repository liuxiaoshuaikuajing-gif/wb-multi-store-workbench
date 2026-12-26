"""Product defaults, FBS snapshots and downstream purchasing, entirely offline."""
import json
import io
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import app
import auth
import catalog_cache
import orders_feishu as feishu
import orders_sync as sync
import procurement
import shared
import wb_catalog
from test_auth import _fake_token
from test_orders_sync import FakeSheet


URL = "https://detail.1688.com/offer/123456789.html"
PDD = "https://mobile.yangkeduo.com/goods.html?goods_id=987"


def entry(cid=101, url=URL, spec="蓝色 M", revision="", **extra):
    return dict(chrtId=cid, url=url, spec=spec, revision=revision, **extra)


class CatalogPurchaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj in (patch.object(shared,"DATA",Path(tmp.name)),
                    patch.object(shared,"_protect",side_effect=lambda b,decrypt=False:bytes(b)),
                    patch.object(shared,"wb",side_effect=AssertionError("no WB requests expected")),
                    patch.object(procurement,"_client",side_effect=AssertionError("no purchase requests expected"))):
            obj.start()
            self.addCleanup(obj.stop)
        shared.init()
        auth.init()
        sync.init_db()
        catalog_cache.init()
        self.agent = {"id":7,"role":"agent"}
        self.admin = {"id":1,"role":"admin"}
        self.sid = shared.save_store("店铺",_fake_token("a"),owner_agent_id=7)
        self.staff = {"id":8,"role":"staff","parentId":7,"permissions":["products"],"allowedStores":[self.sid]}
        self.other = shared.save_store("另一店",_fake_token("b"),owner_agent_id=7)
        self.root = shared.save_store("主店",_fake_token("c"))
        for sid in (self.sid,self.other,self.root):
            self.cache(sid)

    def cache(self,sid,trash=False,observed=None):
        card = dict(nmID=11,vendorCode="sku",sizes=[dict(chrtID=101),dict(chrtId=102)])
        catalog_cache.remember(sid,[card],trash,observed or int(time.time()))

    def save(self,*entries,user=None,sid=None,version=1):
        return app.post_api("catalog/purchase",dict(store=sid or self.sid,nmId=11,connectionVersion=version,
                            entries=list(entries)),user=user or self.agent)["purchaseSources"]

    def load(self,user=None,sid=None,trash=False):
        view = dict(items=[dict(nmId=11,variants=[dict(chrtId=101),dict(chrtId=102)])],trash=trash)
        with patch.object(wb_catalog,"catalog_page",return_value=view), patch.object(app.catalog_queue,"status",return_value={}):
            return app.get_api("catalog",dict(store=sid or self.sid,trash=str(int(trash))),user=user or self.agent)["items"][0]

    def intake(self,oid,cid=101,nm=11,sid=None,store=None):
        order = dict(id=oid,nmId=nm,chrtId=cid,rid="R"+str(oid),article="sku",
                     createdAt="2026-12-24T03:00:00Z")
        sync._intake_page(store or shared.store(sid or self.sid),[order],sync._result())

    def rows(self,sid=None,user=None):
        rows = app.get_api("orders",dict(store=sid or self.sid),user=user or self.agent)["items"]
        return {int(r["order_id"]):r["purchase"] for r in rows}

    def test_multiple_skus_and_stores_fill_correct_orders_without_payment_rights(self):
        values=self.save(entry(url=URL+"?from=plugin"),entry(102,PDD,"白色 L"),user=self.staff)
        self.assertEqual(values,self.load(self.staff)["purchaseSources"])
        self.assertEqual(URL,values["101"]["url"])
        self.assertNotIn("purchaseSources",self.load(trash=True))
        self.assertFalse(self.load(sid=self.other)["purchaseSources"])
        self.intake(201)
        self.intake(202,102)
        self.intake(203,103)
        self.intake(204,nm=12)
        self.intake(201,sid=self.other)
        rows=self.rows()
        self.assertEqual((URL,"蓝色 M"),(rows[201]["url"],rows[201]["spec"]))
        self.assertEqual((PDD,"白色 L"),(rows[202]["url"],rows[202]["spec"]))
        for row in rows.values():
            self.assertFalse(row["specId"] or row["lines"] or row["batchReady"] or row["remember"] or row["number"])
        self.assertFalse(rows[203]["url"] or rows[204]["url"] or self.rows(self.other)[201]["url"])
        self.assertEqual(0,app.get_api("orders",dict(store=self.sid,status="可批量采购"),user=self.agent)["total"])
        with self.assertRaisesRegex(ValueError,"具体商品规格"):
            app.post_api("procurement/preview",dict(store=self.sid,orderId="201"),user=self.agent)
        self.assertFalse(procurement._client.called or shared.wb.called)

    def test_preset_cost_is_scoped_and_snapshotted_only_for_new_orders(self):
        self.intake(200)
        data=self.save(entry(cost="18.5"), entry(102,PDD,"白色 L",cost="0"),user=self.staff)
        self.assertEqual(("18.50","0.00"),(data["101"]["cost"],data["102"]["cost"]))
        self.assertEqual(data,self.load(self.staff)["purchaseSources"])
        self.intake(201)
        self.intake(202,102)
        self.intake(203,103)
        self.intake(201,sid=self.other)
        revision=self.save(dict(chrtId=101,revision=data["101"]["revision"],cost="29.99"))["101"]["revision"]
        self.intake(201)
        self.intake(204)
        data=self.save(entry(revision=revision,cost=""))
        self.assertEqual((URL,"蓝色 M",""),tuple(data["101"][k] for k in ("url","spec","cost")))
        self.intake(205)
        with sync.database() as db:
            db.execute("UPDATE wb_orders SET seller_price='100',price_source='order-feed/CNY'")
            db.execute("""INSERT INTO wb_profit_products(owner,store_id,nm_id,subject,checked,tariff)
                          VALUES(7,?,'11','9',0,'20')""",(self.sid,))
        def rows(**kw):
            return {int(r["order_id"]):r for r in app.get_api("orders",dict(store=self.sid,**kw),user=self.agent)["items"]}
        all_rows=rows()
        self.assertEqual([None,"18.50","0.00",None,"29.99",None],[all_rows[i]["catalog_cost"] for i in range(200,206)])
        self.assertEqual({201,202,204},set(rows(status="预填成本")))
        self.assertEqual(18.5,all_rows[201]["ratio"])
        self.assertEqual("预警",all_rows[204]["warning"])
        self.assertEqual(["61.50","80.00","50.01"],[all_rows[i]["profit"]["amount"] for i in (201,202,204)])
        self.assertTrue(all_rows[201]["purchase"]["canPay"])
        self.assertTrue(all(x["cost"] is None for x in all_rows.values()))
        self.assertIsNone(app.get_api("orders",dict(store=self.other),user=self.agent)["items"][0]["catalog_cost"])
        with sync.database() as db:
            db.execute("UPDATE wb_orders SET cost='33' WHERE order_id='201'")
            db.execute("UPDATE wb_orders SET cost_invalid=1 WHERE order_id='202'")
            db.execute("UPDATE wb_orders SET is_canceled=1 WHERE order_id='204'")
        actual=rows()
        self.assertFalse(rows(status="预填成本"))
        self.assertEqual(("47.00",33.0,False),(actual[201]["profit"]["amount"],actual[201]["ratio"],actual[201]["purchase"]["canPay"]))
        self.assertEqual("待核成本",actual[202]["profit"]["label"])
        self.assertEqual("不适用",actual[204]["profit"]["label"])

    def test_invalid_costs_rollback_batch_and_legacy_saves_preserve_amount(self):
        for amount in ["-1","4.888","NaN","1e8","￥1",True,{},[], "9999999999999"]:
            with self.assertRaisesRegex(ValueError,"采购成本"):
                self.save(entry(cost="1.00"),entry(102,cost=amount))
            self.assertEqual({},self.load()["purchaseSources"])
        old=self.save(entry(cost=12))["101"]
        saved=self.save(entry(spec="仅改规格",revision=old["revision"]))["101"]
        self.assertEqual("12.00",saved["cost"])
        with self.assertRaisesRegex(ValueError,"已被更新"):
            self.save(entry(cost=11,revision=old["revision"]))

    def test_cost_only_does_not_override_verified_purchase_or_grant_product_staff_access(self):
        remembered=dict(url=URL,spec_id="sku",spec="已确认",quantity=2,remember=1)
        with sync.database() as c:
            c.execute("INSERT INTO procurement_templates VALUES(?,?,?,?,?)",(7,self.sid,"11","101",json.dumps(remembered)))
        data=self.save(dict(chrtId=101,cost="24.90"),user=self.staff)["101"]
        self.assertTrue(data["locked"])
        self.assertNotIn("memory",data)
        with self.assertRaises(PermissionError):
            self.save(entry(url=PDD,spec="其他",cost="10.00",revision=data["revision"]),user=self.staff)
        self.intake(201)
        row=app.get_api("orders",dict(store=self.sid),user=self.agent)["items"][0]
        self.assertEqual(("24.90",URL,"sku",2),(row["catalog_cost"],row["purchase"]["url"],
                         row["purchase"]["specId"],row["purchase"]["quantity"]))
        self.assertTrue(row["purchase"]["batchReady"])
        with sync.database() as c:
            self.assertEqual(0,c.execute("SELECT COUNT(*) FROM procurement_orders").fetchone()[0])
            c.execute("UPDATE stores SET owner_agent_id=NULL WHERE id=?",(self.sid,))
        self.assertIsNone(app.get_api("orders",dict(store=self.sid),user=self.admin)["items"][0]["catalog_cost"])

    def test_migrate_existing_catalog_sources_in_place(self):
        with sync.database() as db:
            db.execute("DROP TABLE catalog_purchase_defaults")
            db.execute("""CREATE TABLE catalog_purchase_defaults(owner INTEGER,store_id TEXT,nm_id TEXT,chrt_id TEXT,
                        url TEXT,spec TEXT,revision TEXT,PRIMARY KEY(owner,store_id,nm_id,chrt_id))""")
            db.execute("INSERT INTO catalog_purchase_defaults VALUES(7,?,'11','101',?,'旧资料','rev')",(self.sid,URL))
        procurement.init_db()
        procurement.init_db()
        self.assertEqual(dict(url=URL,spec="旧资料",cost="",revision="rev"),self.load()["purchaseSources"]["101"])

    def test_cost_export_separates_preset_and_actual(self):
        self.save(entry(cost="11.21"))
        self.intake(201)
        def sheet():
            content=app.post_api("orders/export",dict(store=self.sid,scope="matches",columns=["catalog_cost","cost"]),
                                 user=self.agent)
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                return z.read("xl/worksheets/sheet1.xml").decode()
        xml=sheet()
        self.assertIn("11.21",xml)
        self.assertNotIn('r="B2"',xml)
        with sync.database() as db:
            db.execute("UPDATE wb_orders SET cost='12.36'")
        self.assertIn("12.36",sheet())

    def test_only_first_intake_gets_a_snapshot_and_repeated_sync_does_not_replace_saved_data(self):
        self.intake(200)
        v=self.save(entry())["101"]["revision"]
        self.intake(200)
        self.intake(201)
        self.intake(202)
        app.post_api("procurement/save",dict(store=self.sid,orderId="202",url=PDD,spec="人工修改"),user=self.agent)
        rev=self.save(entry(url="1234567",spec="新规格",revision=v))["101"]["revision"]
        for oid in (201,202,203):
            self.intake(oid)
        self.assertEqual({},self.save(entry(url="",spec="",revision=rev)))
        self.intake(204)
        rows=self.rows()
        self.assertEqual(["","蓝色 M","人工修改","新规格",""],[rows[k]["spec"] for k in range(200,205)])
        self.assertEqual("https://detail.1688.com/offer/1234567.html",rows[203]["url"])

    def test_store_owner_role_and_live_card_guards(self):
        for user in (self.admin,dict(self.agent,id=9),dict(self.staff,permissions=["orders"]),
                     dict(self.staff,allowedStores=[])):
            with self.assertRaises(PermissionError):
                self.save(entry(),user=user)
        self.assertNotIn("purchaseSources",self.load(self.admin))
        with self.assertRaises(ValueError):
            self.save(entry(),version=7)
        self.cache(self.sid,trash=True)
        with self.assertRaises(ValueError):
            self.save(entry())
        with sync.database() as db:
            db.execute("UPDATE catalog_cards SET trash=0,observed=1")
        with self.assertRaises(ValueError):
            self.save(entry())
        self.cache(self.sid)
        with sync.database() as db:
            db.execute("UPDATE stores SET sandbox=1 WHERE id=?",(self.sid,))
        with self.assertRaises(PermissionError):
            self.save(entry())

    def test_concurrent_updates_invalid_fields_and_atomic_batch(self):
        v=self.save(entry())["101"]["revision"]
        current=self.save(entry(url=URL,spec="新",revision=v))["101"]["revision"]
        for invalid in (entry(revision=v), entry(555),entry(101, "javascript:alert(1)",revision=current),
                        entry(101,"https://1688.com.fake/offer/123",revision=current),
                        entry(specId="abc"),entry(spec="超"*151,revision=current),entry(url=123,revision=current),entry(102)):
            with self.assertRaises(ValueError):
                self.save(entry(102),invalid)
            data=self.load()["purchaseSources"]
            self.assertNotIn("102",data)
            self.assertEqual("新",data["101"]["spec"])
        self.assertEqual("仅规格",self.save(entry(102,"","仅规格"))["102"]["spec"])

    def test_rebinding_or_transfer_cannot_reuse_other_tenant_defaults(self):
        self.save(entry())
        before=shared.store(self.sid)
        with sync.database() as db:
            db.execute("UPDATE stores SET owner_agent_id=NULL,connection_version=2 WHERE id=?",(self.sid,))
        self.assertEqual({},self.load(user=self.admin)["purchaseSources"])
        with self.assertRaisesRegex(ValueError,"同步商品"):
            self.save(entry(),user=self.admin,version=2)
        self.cache(self.sid)
        self.save(entry(url=PDD,spec="主店资料"),user=self.admin,version=2)
        self.intake(201,store=before)
        self.intake(202)
        rows=self.rows(user=self.admin)
        self.assertFalse(rows[201]["url"])
        self.assertEqual(PDD,rows[202]["url"])

    def test_confirmed_memory_needs_explicit_override_and_is_restored_after_clear(self):
        remembered=dict(url=URL,spec_id="sku",spec="已确认",quantity=2,remember=1)
        with sync.database() as c:
            c.execute("INSERT INTO procurement_templates VALUES(?,?,?,?,?)",(7,self.sid,"11","101",json.dumps(remembered)))
        locked=self.load(self.staff)["purchaseSources"]["101"]
        self.assertTrue(locked["locked"])
        self.assertNotIn("memory",locked)
        with self.assertRaises(PermissionError):
            self.save(entry(),user=self.staff)
        v=self.load()["purchaseSources"]["101"]["revision"]
        with self.assertRaisesRegex(ValueError,"确认"):
            self.save(entry(revision=v))
        rev=self.save(entry(revision=v,overrideMemory=True))["101"]["revision"]
        self.intake(201)
        self.save(entry(url="",spec="",revision=rev))
        self.intake(202)
        self.assertFalse(self.rows()[201]["batchReady"])
        self.assertEqual("已确认",self.rows()[202]["spec"])
        self.assertTrue(self.rows()[202]["batchReady"])

    def test_scheduled_feishu_export_fills_both_and_preserves_manual_edits(self):
        api=FakeSheet()
        api.tab="TARGET"
        shared.set_setting("feishu_sheet_id","TARGET")
        self.save(entry(cost="15.60"),user=self.admin,sid=self.root)
        self.intake(201,sid=self.root)
        with patch.object(feishu,"SheetClient",return_value=api):
            self.assertFalse(sync.sync_feishu()["errors"])
            cols={v:i for (i,r),v in api.cells.items() if r==1}
            self.assertEqual(URL,api.cells[cols["采购链接"],2])
            self.assertEqual("蓝色 M",api.cells[cols["采购规格"],2])
            self.assertIn(api.cells.get((cols["采购成本（元）"],2)),("",None))
            api.cells[cols["采购规格"],2]="人工保留"
            api.cells[cols["采购成本（元）"],2]=16.77
            sync.sync_feishu()
            self.assertEqual("人工保留",api.cells[cols["采购规格"],2])
            order=app.get_api("orders",dict(store=self.root),user=self.admin)["items"][0]
            self.assertEqual("16.77",order["cost"])
            self.assertFalse(order["using_catalog_cost"])

    def test_fbs_explicit_memory_can_replace_only_the_latest_catalog_default(self):
        revision=self.save(entry(cost="9.50"))["101"]["revision"]
        self.intake(201)
        before=self.rows()[201]
        self.assertEqual(revision,before["catalogRevision"])
        self.save(entry(spec="手填变更",revision=revision))
        selection=dict(store=self.sid,orderId="201",url=URL,specId="checked",quantity=1,remember=True,
                       catalogRevision=revision)
        with patch.object(procurement,"_account",return_value={"credential":b"fake"}), \
                patch.object(procurement,"_read",return_value=[]),patch.object(procurement,"_client"), \
                patch.object(procurement,"_product",return_value={"specs":[dict(specId="checked",spec="蓝色 M / 单件")]}):
            with self.assertRaisesRegex(ValueError,"商品页采购资料已变更"):
                app.post_api("procurement/save",selection,user=self.agent)
            self.assertEqual("手填变更",self.load()["purchaseSources"]["101"]["spec"])
            selection["catalogRevision"]=self.rows()[201]["catalogRevision"]
            app.post_api("procurement/save",selection,user=self.agent)
        self.intake(202)
        purchase=self.rows()[202]
        self.assertTrue(purchase["batchReady"])
        self.assertEqual(("checked","蓝色 M / 单件"),(purchase["specId"],purchase["spec"]))
        self.assertEqual("",self.load()["purchaseSources"]["101"]["spec"])
        self.assertEqual("9.50",self.load()["purchaseSources"]["101"]["cost"])
        self.assertEqual("9.50",app.get_api("orders",dict(store=self.sid,search="202"),user=self.agent)["items"][0]["catalog_cost"])

    def test_paid_order_retained_on_import_even_if_local_order_row_missing(self):
        self.save(entry())
        with sync.database() as c:
            c.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,status,number,url,spec,updated)
                        VALUES(?,'201',7,'paid','8811','old','原规格',1)""",(self.sid,))
        self.intake(201)
        row=self.rows()[201]
        self.assertEqual(("paid","8811","old","原规格"),(row["status"],row["number"],row["url"],row["spec"]))
