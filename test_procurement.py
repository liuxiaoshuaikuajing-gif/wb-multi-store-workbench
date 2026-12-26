"""No real accounts, orders or payments."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

import app
import auth
import shared
import orders_sync
import procurement as p
from test_auth import _fake_token

URL = "https://detail.1688.com/offer/555777999000.html"
NUMBER = "123456789012345678901"
A = dict(id="8", fullName="测试员", provinceText="安徽省", cityText="合肥市", areaText="高新区",
         address="测试路1号", mobile="13000000000", isDefault=True)
MONEY = dict(total="26.00", goods="23.50", freight="2.50")
SPEC = dict(specId="abc", spec="蓝色 L", stock=5, image="", price="11.75")


class ProcurementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for mocker in (patch.object(shared, "DATA", Path(tmp.name)), patch.object(auth, "PBKDF2_ITERS", 10),
                       patch.object(p, "_client"), patch.object(orders_sync, "_wb")):
            mocker.start()
            self.addCleanup(mocker.stop)
        shared.init()
        auth.init()
        orders_sync.init_db()
        self.admin = auth.setup_admin("root","testuser123")
        self.agent = auth.save_user(dict(username="agent1",role="agent",password="testuser123"),acting_user=self.admin)
        self.staff = auth.save_user(dict(username="staff1",role="staff",password="testuser123",storeScope="all"),acting_user=self.agent)
        self.sid = shared.save_store("test",_fake_token("s1"),owner_agent_id=self.agent["id"])
        self.main = shared.save_store("main",_fake_token("s2"))
        with orders_sync.database() as c:
            for sid in (self.sid,self.main):
                for oid in ("101","102","103"):
                    c.execute("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,chrt_id,article)
                             VALUES(?,?,'test','2026-12-17','111',?,'art')""",(sid,oid,"3" if oid=="103" else "2"))
        orders_sync._wb.return_value={"orders":[{"id":101,"supplierStatus":"new","wbStatus":"waiting"}]}
        self.client = p._client.return_value
        self.client.addresses.return_value=[A, dict(A,id="9",address="测试路2号",isDefault=False)]
        self.client.signed.return_value=True
        self.client.product.return_value=dict(offerId="555777999000",title="样品",image="",specs=[SPEC])
        self.client.preview.return_value=MONEY
        self.client.create.return_value=NUMBER
        self.receipt=dict(MONEY,orderId=NUMBER,offerId="555777999000",specId="abc",quantity=2,address=A,status="unpaid",tracking=[])
        self.client.detail.side_effect=lambda n:dict(self.receipt)
        self.client.pay.side_effect=lambda n:self.receipt.update(status="paid")
        self.client.logistics.return_value=[]

    def post(self,action,user=None,**kw):
        return app.post_api("procurement/"+action,dict({"store":self.sid,"orderId":"101"},**kw),user=user or self.agent)

    def connect(self):
        return self.post("connect-official",appKey="demo",appSecret="never-render",accessToken="only-for-one-owner",confirm=True)

    def draft(self):
        self.connect()
        self.post("source",url=URL)
        return self.post("save",url=URL,specId="abc",spec="篡改",quantity=2,note="质检",remember=True)

    def quote(self):
        self.draft()
        return self.post("preview",addressId="8")

    def multi_draft(self):
        self.connect()
        self.client.product.return_value["specs"] = [SPEC,dict(SPEC,specId="def",spec="红色 M",stock=3)]
        self.client.preview_lines.return_value = MONEY
        self.client.create_lines.return_value = NUMBER
        lines = [dict(specId="abc",quantity=2),dict(specId="def",quantity=3)]
        self.receipt.update(specId="",quantity=5,lines=lines[::-1])
        return self.post("save",url=URL,lines=lines,remember=True)

    def test_multi_quick_and_batch_use_all_remembered_specs(self):
        r = self.multi_draft()
        self.assertEqual((r["specId"],r["quantity"],r["spec"]),("",5,"蓝色 L × 2；红色 M × 3"))
        self.assertEqual([x["spec"] for x in r["lines"]],["蓝色 L","红色 M"])
        rows = self.rows()
        self.assertTrue(rows["102"]["purchase"]["batchReady"])
        self.assertFalse(rows["103"]["purchase"]["batchReady"])
        self.assertEqual(rows["102"]["purchase"]["lines"],r["lines"])
        self.assertEqual(self.post("save",note="核对颜色")["lines"],r["lines"])
        args = {k:r[k] for k in ("url","specId","spec","quantity","lines")}
        for lines in ([],[dict(x,quantity=5-x["quantity"]) for x in r["lines"]]):
            with self.assertRaises(ValueError):
                self.post("preview",orderId="102",quick=True,addressId="8",**dict(args,lines=lines))
        q = self.post("preview",orderId="102",quick=True,addressId="8",**args)
        self.assertEqual(q["lines"],r["lines"])
        self.assertEqual(self.rows()["102"]["purchase"]["lines"],r["lines"])
        item = self.batch_preview(**args)
        confirmed = self.batch_confirm([item],total="26.00")
        self.client.create_lines.assert_not_called()
        self.client.pay.assert_not_called()
        paid = self.post("batch-pay",confirm=True,batchId=confirmed["batchId"],**item)
        self.assertEqual((paid["status"],paid["lines"]),("paid",r["lines"]))
        with self.assertRaises(ValueError):
            self.post("batch-pay",confirm=True,batchId=confirmed["batchId"],**item)
        self.client.create_lines.assert_called_once_with("555777999000",r["lines"],A,flow="general")
        self.client.create.assert_not_called()
        self.client.pay.assert_called_once_with(NUMBER)
        self.assertEqual(self.rows()["101"]["cost"],"26.00")
        self.receipt.update(status="shipped",tracking=[dict(company="快递",number="SF321")])
        shipped = self.post("refresh")
        self.assertEqual(shipped["tracking"][0]["number"],"SF321")
        self.assertEqual(shipped["lines"],r["lines"])

    def test_multi_validation_and_editing(self):
        r = self.multi_draft()
        a,b = r["lines"]
        for bad in (None,{},[a,a],[a,dict(b,specId="missing")],[a,dict(b,quantity=4)],
                    [a,dict(b,offerId="555")],[a,1],[dict(a,quantity=0),b],
                    [a,dict(b,quantity=True)],[a,dict(b,quantity=1.5)],[a,dict(b,quantity=10000)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.post("save",url=URL,lines=bad)
        for body in (dict(quantity=3),dict(specId="abc",lines=r["lines"]),
                     dict(lines=r["lines"],quantity=3),
                     dict(url="https://mobile.yangkeduo.com/goods.html?goods_id=123",lines=r["lines"])):
            with self.assertRaises(ValueError):
                self.post("save",**body)
        self.assertEqual(self.rows()["101"]["purchase"]["lines"],r["lines"])
        q = self.post("preview",addressId="8")
        changed = self.post("save",lines=[dict(a,quantity=3,spec="假"),dict(b,quantity=2)],remember=True)
        self.assertEqual(changed["spec"],"蓝色 L × 3；红色 M × 2")
        with self.assertRaises(ValueError):
            self.pay(q)
        self.client.create_lines.assert_not_called()
        single = self.post("save",url=URL,specId="def",quantity=1,lines=[],remember=True)
        self.assertEqual((single["specId"],single["lines"],single["quantity"]),("def",[],1))
        self.assertEqual(self.rows()["102"]["purchase"]["specId"],"def")

    def test_multi_stock_price_or_label_changed_before_create(self):
        self.multi_draft()
        q = self.post("preview",addressId="8")
        second = self.client.product.return_value["specs"][1]
        second.update(stock=2)
        with self.assertRaisesRegex(ValueError,"红色 M"):
            self.pay(q)
        second.update(stock=3,spec="紫色")
        with self.assertRaisesRegex(ValueError,"描述"):
            self.pay(q)
        second.update(spec="红色 M")
        self.client.preview_lines.return_value = dict(MONEY,freight="3.50",total="27.00")
        with self.assertRaisesRegex(ValueError,"报价"):
            self.pay(q)
        self.client.create_lines.assert_not_called()
        self.client.pay.assert_not_called()

    def test_multi_receipt_wrong_quantities_block_payment_even_with_same_total(self):
        self.multi_draft()
        q = self.post("preview",addressId="8")
        expected = self.receipt["lines"]
        self.receipt.update(lines=[dict(x,quantity=5-x["quantity"]) for x in expected])
        stopped = self.pay(q)
        self.assertEqual((stopped["number"],stopped["status"]),(NUMBER,"unpaid"))
        for bad in (expected[1:],expected+expected,[],[dict(expected[0],specId="fake"),expected[1]]):
            self.receipt["lines"] = bad
            with self.assertRaises(ValueError):
                self.post("preview",addressId="8")
        self.client.pay.assert_not_called()
        self.receipt["lines"] = expected
        self.assertEqual(self.pay(self.post("preview",addressId="8"))["status"],"paid")
        self.client.create_lines.assert_called_once()
        self.client.pay.assert_called_once()

    def test_multi_repurchase_archives_lines_and_requires_full_refund(self):
        r = self.multi_draft()
        self.pay(self.post("preview",addressId="8"))
        self.receipt.update(status="refunded",fullRefund=False)
        original = self.post("refresh")
        check = dict(number=NUMBER,revision=original["revision"],confirm=True)
        with self.assertRaisesRegex(ValueError,"全额退款"):
            self.post("repurchase",**check)
        self.receipt.update(fullRefund=True)
        again = self.post("repurchase",**check)
        self.assertEqual(again["history"][0]["lines"],r["lines"])
        self.assertEqual(again["lines"],[])
        self.assertFalse(self.rows()["102"]["purchase"]["batchReady"])
        self.client.pay.assert_called_once()

    def test_legacy_order_and_template_keep_single_spec_after_migration(self):
        self.draft()
        with p._database() as c:
            c.execute("ALTER TABLE procurement_orders DROP COLUMN spec_lines")
            c.execute("ALTER TABLE procurement_orders DROP COLUMN buy_mode")
            c.execute("ALTER TABLE procurement_orders DROP COLUMN order_flow")
            old = json.loads(c.execute("SELECT item FROM procurement_templates").fetchone()[0])
            del old["spec_lines"]
            del old["buy_mode"]
            c.execute("UPDATE procurement_templates SET item=?", (json.dumps(old),))
        p.init_db()
        p.init_db()
        for key in ("101","102"):
            purchase = self.rows()[key]["purchase"]
            self.assertEqual(purchase["buyMode"],"auto")
            self.assertEqual((purchase["lines"],purchase["specId"],purchase["batchReady"]),([],"abc",True))
        self.assertEqual(self.pay(self.post("preview",addressId="8"))["status"],"paid")
        self.client.create.assert_called_once()

    def pay(self,q):
        return self.post("pay",previewId=q["previewId"],confirm=True,total=q["total"])

    def test_catalog_cost_does_not_block_quote_or_enter_payment_total(self):
        with orders_sync.database() as c:
            c.execute("""INSERT INTO catalog_order_costs(store_id,order_id,owner,nm_id,chrt_id,cost)
                         VALUES(?,'101',?,'111','2','12.55')""",(self.sid,self.agent["id"]))
        pending=self.rows()["101"]
        self.assertIsNone(pending["cost"])
        self.assertTrue(pending["using_catalog_cost"])
        quote=self.quote()
        self.assertEqual("26.00",quote["total"])
        self.assertEqual("paid",self.pay(quote)["status"])
        paid=self.rows()["101"]
        self.assertEqual("26.00",paid["cost"])
        self.assertFalse(paid["using_catalog_cost"])

    def rows(self):
        return {r["order_id"]:r for r in app.get_api("orders",{},user=self.agent)["items"]}

    def refund(self):
        q = self.quote()
        self.assertEqual(self.pay(q)["status"], "paid")
        self.receipt.update(status="refunded",fullRefund=True)
        with p._database() as c:
            c.execute("UPDATE wb_orders SET sheet_managed=1,sheet_purchase_number=? WHERE store_id=? AND order_id='101'",
                      (NUMBER,self.sid))
        r = self.post("refresh")
        self.client.create.reset_mock()
        self.client.pay.reset_mock()
        return dict(number=NUMBER,revision=r["revision"],confirm=True)

    def test_refund_archived_then_new_choice_and_new_confirmation_required(self):
        body = self.refund()
        self.assertTrue(self.rows()["101"]["purchase"]["canRepurchase"])
        r = self.post("repurchase", **body)
        self.assertEqual((r["status"],r["number"],r["specId"],r["spec"],r["quantity"]),("draft","","","",1))
        self.assertFalse(r["remember"] or r["batchReady"] or r["tracking"] or r["total"])
        self.assertEqual(r["history"][0]["number"],NUMBER)
        self.assertEqual(r["history"][0]["total"],"26.00")
        self.assertEqual(r["history"][0]["spec"],SPEC["spec"])
        self.assertNotIn(A["mobile"],json.dumps(r))
        rows=self.rows()
        self.assertIsNone(rows["101"]["cost"])
        self.assertFalse(rows["101"]["sheet_purchase_number"] or rows["102"]["purchase"]["batchReady"])
        self.assertEqual([x["order_id"] for x in app.get_api("orders",{"search":NUMBER},user=self.agent)["items"]],["101"])
        with self.assertRaises(ValueError):
            self.post("repurchase",**body)
        with self.assertRaises(ValueError):
            self.post("preview")
        self.client.product.return_value["specs"] += [dict(SPEC,specId="def",spec="红色 M")]
        saved = self.post("save",url=URL,specId="def",quantity=1,remember=True)
        self.assertEqual(saved["spec"],"红色 M")
        self.assertFalse(saved["batchReady"])
        self.assertTrue(self.rows()["102"]["purchase"]["batchReady"])
        with self.assertRaises(ValueError):
            self.post("batch-preview",addressId="8",url=URL,specId="def",spec="红色 M",quantity=1)
        q=self.post("preview",addressId="8")
        with self.assertRaises(ValueError):
            self.post("pay",previewId=q["previewId"],total=q["total"],confirm=False)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()
        self.client.create.return_value="99887766"
        self.receipt.update(status="unpaid",specId="def",quantity=1,orderId="99887766",fullRefund=False)
        result=self.pay(q)
        self.assertEqual((result["number"],result["status"]),("99887766","paid"))
        self.assertEqual(result["history"][0]["number"],NUMBER)
        self.client.pay.assert_called_once_with("99887766")
        self.assertEqual(self.rows()["101"]["cost"],"26.00")

    def test_refund_rejects_partial_wrong_account_stale_or_canceled_without_mutating(self):
        b = self.refund()
        for user in (self.admin,self.staff):
            with self.assertRaises(PermissionError):
                self.post("repurchase",user,**b)
        for change in (dict(number="9"),dict(revision=-1),dict(confirm=False)):
            with self.assertRaises(ValueError):
                self.post("repurchase",**dict(b,**change))
        for change in (dict(fullRefund=False),dict(status="unknown"),dict(specId="def"),
                       dict(total="25.00",goods="22.50"),dict(orderId="7")):
            self.client.detail.side_effect=lambda n:dict(self.receipt,**change)
            with self.assertRaises(ValueError):
                self.post("repurchase",**b)
        self.client.detail.side_effect=lambda n:dict(self.receipt)
        orders_sync._wb.return_value={"orders":[{"id":101,"supplierStatus":"cancel","wbStatus":"canceled"}]}
        with self.assertRaises(ValueError):
            self.post("repurchase",**b)
        with p._database() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_refunds").fetchone()[0],0)
            c.execute("UPDATE procurement_accounts SET fingerprint='another'")
        with self.assertRaises(ValueError):
            self.post("repurchase",**b)
        self.assertEqual(self.rows()["101"]["cost"],"26.00")
        self.assertEqual(self.rows()["101"]["purchase"]["number"],NUMBER)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_repurchase_double_click_and_archived_number_never_pay_twice(self):
        body = self.refund()
        def submit(_):
            try:
                return self.post("repurchase",**body)["status"]
            except ValueError:
                return "blocked"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(submit,[1,2]),["draft","blocked"])
        self.post("save",url=URL,specId="abc",quantity=2)
        q = self.post("preview",addressId="8")
        result = self.pay(q)
        self.assertEqual(result["status"],"unknown")
        self.assertFalse(result["number"])
        self.client.pay.assert_not_called()

    def test_repurchase_keeps_newer_memory_and_halts_on_new_sheet_conflict(self):
        body=self.refund()
        self.client.product.return_value["specs"] += [dict(SPEC,specId="new",spec="已修正")]
        self.post("save",orderId="102",url=URL,specId="new",quantity=1,remember=True)
        self.post("repurchase",**body)
        self.post("save",url=URL,specId="abc",quantity=2,remember=False)
        self.assertEqual(self.rows()["102"]["purchase"]["specId"], "new")
        self.assertTrue(self.rows()["102"]["purchase"]["batchReady"])
        q=self.post("preview",addressId="8")
        orders_sync._issue(self.sid,"1688采购回填","101","采购单号冲突")
        self.assertFalse(self.rows()["101"]["purchase"]["canPay"])
        with self.assertRaisesRegex(ValueError,"飞书"):
            self.pay(q)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_repurchase_rereads_revision_after_remote_check(self):
        body=self.refund()
        def during_check(number):
            self.post("save",note="其他人刚刚更新")
            return self.receipt
        self.client.detail.side_effect=during_check
        with self.assertRaisesRegex(ValueError,"已变化"):
            self.post("repurchase",**body)
        original=self.rows()["101"]["purchase"]
        self.assertEqual(original["note"],"其他人刚刚更新")
        self.assertEqual(original["status"],"refunded")
        self.assertFalse(original["history"])
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_owner_and_staff_isolation(self):
        settings=self.connect()
        self.assertEqual(settings["addressId"],"8")
        self.assertNotIn("never-render",json.dumps(settings))
        self.assertFalse(app.get_api("procurement/settings",{},user=self.admin)["connected"])
        self.assertFalse(app.get_api("procurement/settings",{},user=self.staff)["addresses"])
        with self.assertRaises(ValueError):
            self.post("connect-official",self.admin,appKey="demo",appSecret="never-render",accessToken="only-for-one-owner",confirm=True)
        for action,user,sid in (("address",self.staff,self.sid),("preview",self.staff,self.sid),
                                ("save",self.agent,self.main),("pay",self.admin,self.sid)):
            with self.assertRaises(PermissionError):
                self.post(action,user,store=sid,addressId="8")
        self.assertEqual(self.post("address",addressId="9")["addressId"],"9")
        with self.assertRaises(ValueError):
            self.post("address",addressId="999")
        self.assertNotIn("purchase_pay",auth.DEFAULT_STAFF_FEATURES)

    def test_status_refresh_is_scoped_and_preserves_data(self):
        q = self.quote()
        self.post("connect-official",self.admin,appKey="test",appSecret="test",accessToken="other",confirm=True)
        with self.assertRaises(PermissionError):
            self.post("sign-status", self.staff)
        with p._database() as c:
            original = p._account(c,self.agent["id"])
        self.client.addresses.reset_mock()
        self.assertTrue(self.post("sign-status")["signed"])
        with p._database() as c:
            self.assertEqual(p._row(c,(self.sid,"101"))["quote_id"],q["previewId"])
        self.client.signed.return_value = False
        status = self.post("sign-status",signed=True,owner=0,addressId="9")
        self.assertFalse(status["signed"] or status["signingIssue"])
        self.assertTrue(p.settings(self.admin)["signed"])
        with p._database() as c:
            current = p._account(c,self.agent["id"])
            for k in ("credential","addresses","address_id","fingerprint"):
                self.assertEqual(current[k],original[k])
            self.assertNotEqual(original["version"],current["version"])
            self.assertFalse(p._row(c,(self.sid,"101"))["quote_id"])
        self.client.signed.side_effect = p.AopError("sensitive")
        s = self.post("sign-status")
        self.assertTrue(s["signingIssue"])
        self.assertNotIn("sensitive",json.dumps(s))
        self.client.signed.side_effect = None
        self.client.signed.return_value = True
        self.assertTrue(self.post("sign-status")["signed"])
        summary = app.get_api("orders",{},user=self.agent)["procurement"]
        self.assertTrue(summary["signed"] and summary["hasDefault"])
        self.assertNotIn("addresses",summary)
        self.assertNotIn("addressId",summary)
        self.client.addresses.assert_not_called()
        with self.assertRaises(ValueError):
            self.pay(q)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_sign_check_never_overwrites_concurrent_update(self):
        self.connect()
        def changed_binding():
            self.post("address",addressId="9")
            return False
        self.client.signed.side_effect = changed_binding
        with self.assertRaisesRegex(ValueError, "绑定信息已变更"):
            self.post("sign-status")
        self.assertEqual(p.settings(self.agent)["addressId"],"9")
        self.assertTrue(p.settings(self.agent)["signed"])

    def test_quick_preview_uses_current_template_without_checkout(self):
        self.draft()
        body = dict(quick=True, addressId="8",url=URL,specId="abc",spec=SPEC["spec"],quantity=2)
        for change in (dict(orderId="103"),dict(specId="fake"),dict(addressId="9"),dict(quantity=3)):
            with self.assertRaises(ValueError):
                self.post("preview", **{**body, "orderId":"102", **change})
        self.client.preview.assert_not_called()
        self.client.preview.side_effect = p.AopError("no quote")
        with self.assertRaises(p.AopError):
            self.post("preview",orderId="102",**body)
        with p._database() as c:
            self.assertFalse(p._row(c,(self.sid,"102")))
        self.client.preview.side_effect = None
        q = self.post("preview",orderId="102",**body)
        self.assertEqual(q["total"],"26.00")
        self.assertEqual(q["specId"],"abc")
        self.assertTrue(self.rows()["102"]["purchase"]["remember"])
        self.assertEqual(self.rows()["101"]["purchase"]["note"],"质检")
        self.post("preview",orderId="101",**body)
        self.assertEqual(self.rows()["101"]["purchase"]["note"],"质检")
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()
        orders_sync._wb.return_value={"orders":[{"id":102,"supplierStatus":"new","wbStatus":"waiting"}]}
        self.assertEqual(self.post("pay",orderId="102",previewId=q["previewId"],confirm=True,total=q["total"])["status"],"paid")
        self.client.create.assert_called_once()
        self.client.pay.assert_called_once()

    def test_quick_preview_stops_on_changed_template(self):
        self.draft()
        def change(*args,**kwargs):
            self.post("save", quantity=3, remember=True)
            return MONEY
        self.client.preview.side_effect = change
        with self.assertRaisesRegex(ValueError,"采购资料已变化"):
            self.post("preview",orderId="102",quick=True,addressId="8",url=URL,specId="abc",spec=SPEC["spec"],quantity=2)
        self.assertEqual(self.rows()["102"]["purchase"]["quantity"],3)
        self.client.create.assert_not_called()

    def batch_preview(self, oid="101", **kw):
        body = dict(orderId=oid, addressId="8",url=URL,specId="abc",spec=SPEC["spec"],quantity=2)
        v = self.post("batch-preview", **dict(body,**kw))
        return dict(store=self.sid, orderId=oid, previewId=v["previewId"],total=v["total"])

    def batch_confirm(self, items, **kw):
        return self.post("batch-confirm", **dict(dict(confirm=True,addressId="8",items=items,total="52.00"),**kw))

    def test_batch_filter_and_checkout(self):
        self.draft()
        def selected(**kw):
            return app.get_api("orders",dict(status="可批量采购",**kw),user=self.agent)
        self.assertEqual({r["order_id"] for r in selected()["items"]},{"101","102"})
        self.assertTrue(self.rows()["102"]["purchase"]["batchReady"])
        self.assertFalse(self.rows()["103"]["purchase"]["batchReady"])
        self.assertEqual(selected(search="102")["total"],1)
        self.assertEqual(selected(offset="1")["total"],2)
        items = [self.batch_preview(n) for n in ("101","102")]
        receipt = self.batch_confirm(items)
        self.assertEqual(receipt["total"],"52.00")
        self.assertEqual(receipt["count"],2)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()
        for i,item in enumerate(items):
            orders_sync._wb.return_value={"orders":[{"id":int(item["orderId"]),"supplierStatus":"new","wbStatus":"waiting"}]}
            self.client.create.return_value = self.receipt["orderId"] = NUMBER+str(i)
            self.receipt["status"]="unpaid"
            self.assertEqual(self.post("batch-pay",confirm=True,batchId=receipt["batchId"],**item)["status"],"paid")
            with self.assertRaises(ValueError):
                self.post("batch-pay",confirm=True,batchId=receipt["batchId"],**item)
        self.assertEqual(self.client.create.call_count,2)
        self.assertEqual(self.client.pay.call_count,2)
        self.assertEqual(selected()["total"],0)
        self.assertEqual([float(self.rows()[k]["cost"]) for k in ("101","102")],[26,26])

    def test_batch_requires_current_remembered_sku_and_owner(self):
        self.connect()
        self.post("save",url=URL,specId="abc",quantity=2,remember=False)
        with self.assertRaisesRegex(ValueError,"记忆"):
            self.batch_preview()
        self.post("save",remember=True)
        with self.assertRaises(PermissionError):
            self.batch_preview(user=self.staff)
        with self.assertRaises(PermissionError):
            self.batch_preview(store=self.main)
        with self.assertRaises(ValueError):
            self.batch_preview(addressId="9")
        self.post("save",orderId="102",quantity=3,remember=True)
        self.assertFalse(self.rows()["101"]["purchase"]["batchReady"])
        with self.assertRaisesRegex(ValueError,"记忆"):
            self.batch_preview()
        self.client.preview.assert_not_called()

    def test_batch_confirmation_is_atomic_and_bound_to_selection(self):
        self.draft()
        first,second = self.batch_preview(),self.batch_preview("102")
        with self.assertRaises(PermissionError):
            self.batch_confirm([first,second],user=self.staff)
        for invalid in (dict(confirm=False),dict(total="51.99"),dict(addressId="9"),
                        dict(items=[first,first]),dict(items=[]),dict(items=[first]*51),
                        dict(items=[first,dict(second,total="25.99")]),
                        dict(items=[first,dict(second,previewId="stale")])):
            with self.assertRaises(ValueError):
                self.batch_confirm(**dict(dict(items=[first,second]),**invalid))
        with self.assertRaises(ValueError):
            self.post("batch-pay",confirm=True,**first)
        with self.assertRaises(ValueError):
            self.post("pay",confirm=True,**first)
        ticket=self.batch_confirm([first],total="26.00")
        with self.assertRaises(ValueError):
            self.batch_confirm([first],total="26.00")
        for item in (first,second):
            with self.assertRaises(ValueError):
                self.post("batch-pay",confirm=True,batchId="invalid" if item is first else ticket["batchId"],**item)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_batch_rechecks_template_wb_cost_and_price(self):
        self.draft()
        first,second = self.batch_preview(),self.batch_preview("102")
        token=self.batch_confirm([first,second])["batchId"]
        self.client.preview.return_value=dict(MONEY,total="27.00",freight="3.50")
        with self.assertRaisesRegex(ValueError,"报价已变化"):
            self.post("batch-pay",batchId=token,confirm=True,**first)
        self.post("save",quantity=3,remember=True)
        with self.assertRaisesRegex(ValueError,"记忆已变化"):
            self.post("batch-pay",batchId=token,confirm=True,**second)
        with p._database() as c:
            c.execute("UPDATE wb_orders SET cost='23' WHERE order_id='102'")
        with self.assertRaisesRegex(ValueError,"已有采购成本"):
            self.post("batch-pay",batchId=token,confirm=True,**second)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_exact_spec_reuse_payment_and_tracking(self):
        q=self.quote()
        self.assertEqual(q["spec"],"蓝色 L")
        self.assertEqual(q["total"],"26.00")
        rows=self.rows()
        self.assertEqual(rows["102"]["purchase"]["specId"],"abc")
        self.assertFalse(rows["103"]["purchase"]["specId"])
        self.assertEqual(self.pay(q)["status"],"paid")
        self.assertEqual(float(self.rows()["101"]["cost"]),26)
        self.client.pay.assert_called_once_with(NUMBER)
        self.receipt.update(status="shipped",tracking=[dict(number="SF1",company="SF"),dict(number="SF2",company="SF")])
        self.assertEqual(len(self.post("refresh")["tracking"]),2)
        for term in (NUMBER, "sf2"):
            result=app.get_api("orders",dict(status="1688 已发货",search=term),user=self.agent)
            self.assertEqual(result["total"],1)
            self.assertEqual(result["items"][0]["order_id"],"101")
        self.assertFalse(app.get_api("orders",dict(status="1688 待付款"),user=self.agent)["total"])
        self.post("save",note="已核对")
        self.assertEqual(self.rows()["101"]["purchase"]["note"],"已核对")
        with self.assertRaises(ValueError):
            self.pay(q)

    def test_duplicate_click_and_higher_actual_shipping(self):
        q=self.quote()
        self.receipt.update(total="28.00",freight="4.50")
        def click(_):
            try:
                return self.pay(q)
            except ValueError:
                return None
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(click,range(2)))
        self.client.create.assert_called_once()
        self.client.pay.assert_not_called()
        self.assertIsNone(self.rows()["101"]["cost"])
        q2=self.post("preview",addressId="")
        self.assertEqual(q2["total"],"28.00")
        self.assertEqual(self.pay(q2)["number"],NUMBER)
        self.client.create.assert_called_once()
        self.assertEqual(float(self.rows()["101"]["cost"]),28)

    def test_timeout_is_not_a_retry_instruction(self):
        q=self.quote()
        self.client.pay.side_effect=TimeoutError("do-not-print")
        r=self.pay(q)
        self.assertIn(r["status"],("unknown","paying"))
        self.assertNotIn("do-not-print",str(r))
        self.assertEqual(r["number"],NUMBER)
        with self.assertRaises(ValueError):
            self.pay(q)
        self.receipt["status"]="paid"
        self.assertEqual(self.post("refresh")["status"],"paid")
        self.client.pay.assert_called_once()
        self.client.create.assert_called_once()

    def test_missing_create_receipt_is_never_recreated(self):
        q=self.quote()
        self.client.create.side_effect=TimeoutError()
        r=self.pay(q)
        self.assertEqual(r["status"],"unknown")
        with self.assertRaises(ValueError):
            self.post("preview",addressId="8")
        self.client.create.assert_called_once()
        self.client.pay.assert_not_called()

    def test_tamper_and_expired_bindings(self):
        q=self.quote()
        with self.assertRaises(ValueError):
            self.post("pay",previewId=q["previewId"],confirm=True,total="0.01")
        self.post("save",note="新备注")
        with self.assertRaises(ValueError):
            self.pay(q)
        self.client.create.assert_not_called()

    def test_wb_cancel_and_external_cost_never_pay(self):
        q=self.quote()
        orders_sync._wb.return_value={"orders":[{"id":101,"supplierStatus":"cancel","wbStatus":"canceled"}]}
        with self.assertRaises(ValueError):
            self.pay(q)
        canceled = app.get_api("orders", {"cancelMode":"only"}, user=self.agent)["items"]
        self.assertEqual([r["order_id"] for r in canceled], ["101"])
        self.assertFalse(canceled[0]["purchase"]["canPay"])
        with orders_sync.database() as c:
            c.execute("UPDATE wb_orders SET cost='8.00',is_canceled=0,supplier_status='',wb_status=''")
        with self.assertRaises(ValueError):
            self.post("preview",addressId="8")
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_reloading_legacy_address_keeps_draft_and_verifies_phone_before_creation(self):
        self.draft()
        self.client.addresses.return_value=[dict(A,mobile="")]
        self.post("addresses")
        self.assertIn("未取得收货电话",p.settings(self.agent)["addresses"][0]["label"])
        self.client.addresses.return_value=[dict(A,mobile="13000001234",postCode="012345")]
        with self.assertRaisesRegex(ValueError,"地址已变化"):
            self.post("preview",addressId="8")
        settings = self.post("addresses")
        self.assertEqual(settings["addressId"],"8")
        self.assertIn("****1234",settings["addresses"][0]["label"])
        self.assertNotIn("13000001234",json.dumps(settings))
        q = self.post("preview",addressId="8")
        self.assertEqual(q["addressLabel"],settings["addresses"][0]["label"])
        self.assertEqual(self.client.preview.call_args.args[3]["mobile"],"13000001234")
        self.client.addresses.return_value=[dict(A,mobile="13000009876")]
        with self.assertRaisesRegex(ValueError,"地址已变化"):
            self.pay(q)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_wrong_spec_or_address_halts_payment(self):
        q=self.quote()
        self.receipt["address"]=dict(A,address="新地址")
        r=self.pay(q)
        self.assertEqual(r["number"],NUMBER)
        self.assertNotEqual(r["status"],"paid")
        self.client.pay.assert_not_called()

    def test_missing_freight_blocks_confirmation(self):
        self.draft()
        self.client.preview.return_value=dict(total="26.00",goods="26.00")
        with self.assertRaises(ValueError):
            self.post("preview",addressId="8")
        self.client.create.assert_not_called()

    def test_stale_quote_and_permission_revocation(self):
        self.draft()
        staff = auth.save_user(dict(id=self.staff["id"],permissions=["orders","purchase_pay"]),acting_user=self.agent)
        q = self.post("preview",staff,addressId="8")
        with self.assertRaises(ValueError):
            self.pay(q)
        auth.save_user(dict(id=staff["id"], permissions=["orders"]),acting_user=self.agent)
        with self.assertRaises(PermissionError):
            self.post("pay",staff,previewId=q["previewId"],confirm=True,total=q["total"])
        q = self.post("preview",addressId="8")
        with patch.object(p,"_now",return_value=p._now()+301):
            with self.assertRaises(ValueError):
                self.pay(q)
        self.client.create.assert_not_called()

    def test_address_readable_payment_permission_unverified(self):
        from aop1688 import AopError
        self.connect()
        self.client.signed.side_effect=AopError("sensitive")
        settings=self.post("addresses")
        self.assertTrue(settings["connected"])
        self.assertFalse(settings["signed"])
        self.assertTrue(settings["signingIssue"])
        self.assertEqual(settings["addressId"],"8")
        self.assertNotIn("sensitive",str(settings))
        self.post("save",url=URL,specId="abc",quantity=2)
        with self.assertRaises(ValueError):
            self.post("preview",addressId="8")
        self.client.signed.side_effect=None
        self.assertTrue(self.post("addresses")["signed"])
        self.client.pay.assert_not_called()

    def test_late_cancellation_and_renewal(self):
        q=self.quote()
        orders_sync._wb.side_effect=[orders_sync._wb.return_value, {"orders":[{"id":101,
                                                   "supplierStatus":"cancel","wbStatus":"canceled"}]}]
        stopped = self.pay(q)
        self.assertEqual(stopped["status"],"unpaid")
        self.assertTrue(stopped["wbCanceled"])
        self.assertFalse(stopped["canPay"])
        with self.assertRaisesRegex(ValueError,"已取消"):
            self.post("preview",addressId="8")
        self.client.pay.assert_not_called()
        self.client.addresses.return_value=[dict(A,id="20")]
        with self.assertRaises(ValueError):
            self.post("connect-official",appKey="renewed",appSecret="renewed",accessToken="another-buyer",confirm=True)
        self.client.addresses.return_value=[A]
        self.post("connect-official",appKey="renewed",appSecret="renewed",accessToken="renewed",confirm=True)
        self.assertEqual(self.post("refresh")["number"],NUMBER)

    def test_automatic_query_no_pay_or_create(self):
        q=self.quote()
        self.client.pay.side_effect=TimeoutError()
        self.pay(q)
        self.receipt["status"]="paid"
        with patch.object(p,"_now",return_value=p._now()+121):
            keys=p._due()
            self.assertEqual(keys,[(self.sid,"101")])
            p._refresh(keys[0])
        self.assertEqual(self.rows()["101"]["cost"], "26.00")
        self.client.create.assert_called_once()
        self.client.pay.assert_called_once()

    def test_pdd_product_link_is_per_order_and_never_a_1688_offer(self):
        link = "https://mobile.yangkeduo.com/goods2.html?goods_id=123&ps=a%2Bb#sku"
        self.draft()
        self.client.reset_mock()
        saved = self.post("save",url=link,spec="白色",quantity=3,remember=False)
        self.assertEqual((saved["url"],saved["spec"],saved["quantity"]),(link,"白色",3))
        self.assertFalse(saved["remember"] or saved["batchReady"] or saved["specId"] or saved["title"])
        self.assertEqual(self.rows()["101"]["purchase"]["url"],link)
        self.assertEqual(self.rows()["102"]["purchase"]["url"],URL)
        for action in ("preview","batch-preview"):
            with self.assertRaises(ValueError):
                self.post(action,addressId="8")
        with self.assertRaises(ValueError):
            self.post("save",url=link,specId="abc",remember=True)
        for bad in ("http://mobile.yangkeduo.com", "https://mobile.yangkeduo.com.bad.test",
                    "https://user@mobile.yangkeduo.com", "https://mobile.yangkeduo.com:444",
                    "https://mobile.yangkeduo.com/redirect"):
            with self.assertRaises(ValueError):
                self.post("save",url=bad+"/goods.html?goods_id=1")
        self.assertEqual(self.client.mock_calls, [])

    def test_pdd_draft_without_a_1688_account(self):
        link = "https://mobile.yangkeduo.com/goods.html?s2=1"
        self.assertEqual(self.post("save",self.staff,url=link,quantity=1)["url"],link)
        self.assertEqual(self.rows()["101"]["purchase"]["url"],link)
        self.assertFalse(self.rows()["101"]["purchase"]["batchReady"])
        self.assertEqual(self.client.mock_calls, [])

    def test_pdd_labeled_and_wrapped_product_links_never_forward_login_or_order_pages(self):
        from urllib.parse import quote
        link = "https://mobile.yangkeduo.com/goods1.html?goods_id=321&ps=abc"
        wrapper = "https://mobile.yangkeduo.com/login.html?from="
        self.assertEqual(self.post("save",url="拼多多："+link)["url"],link)
        self.assertEqual(self.post("save",url=wrapper+quote(link,safe=""))["url"],
                         "https://mobile.yangkeduo.com/goods.html?goods_id=321")
        for bad in ("https://mobile.yangkeduo.com/order.html?order_id=321",
                    wrapper+quote(link.replace(".com/",".com.invalid/"),safe=""),
                    wrapper+quote(link+"&goods_id=456",safe=""),
                    wrapper+quote(link,safe="")+"&from="+quote(link,safe="")):
            self.assertEqual(p.pdd_product_url(bad),"")
            with self.assertRaises(ValueError):
                self.post("save",url=bad)
        self.assertEqual(self.client.mock_calls, [])

    def test_legacy_link_and_sheet_number(self):
        with orders_sync.database() as c:
            c.execute("""INSERT INTO purchase_links(store_id,article,purchase_url,updated)
                      VALUES(?,'art','https://example.org/legacy',0)""",(self.sid,))
            c.execute("UPDATE wb_orders SET sheet_purchase_number='11111' WHERE order_id='101'")
        self.assertEqual(self.post("save",note="收货检查")["url"],"https://example.org/legacy")
        self.draft()
        self.assertFalse(self.rows()["101"]["purchase"]["canPay"])
        with self.assertRaises(ValueError):
            self.post("preview",addressId="8")

    def test_multi_order_gateway_preview_create_pay_and_reconcile(self):
        import io
        from urllib.parse import parse_qs
        import aop1688
        from test_1688_trade import ADDRESS, DEST, OFFER, SPEC, ORDER, BASE, ITEM

        methods = []
        lines = [dict(specId=SPEC, quantity=2), dict(specId="red", quantity=3)]
        cargo = [dict(x, offerId=int(OFFER)) for x in lines]
        def gateway(req, **kwargs):
            fields = parse_qs(req.data.decode())
            op=req.full_url.split("/")[-2]
            methods.append(op)
            if op in ("alibaba.createOrder.preview", "alibaba.trade.fastCreateOrder"):
                self.assertEqual(json.loads(fields["cargoParamList"][0]), cargo)
            paid = "alibaba.trade.pay.protocolPay.preparePay" in methods
            responses = {
                "alibaba.trade.receiveAddress.get": [ADDRESS],
                "alibaba.trade.pay.protocolPay.isopen": {"signedStatus": True},
                "alibaba.product.simple.get": {"productInfo": {"productID": OFFER, "subject": "样品", "skuInfos": [
                    dict(specId=SPEC, spec="蓝色 L"), dict(specId="red", spec="红色 M")]}},
                "alibaba.createOrder.preview": {"orderPreviewResuslt": [
                    dict(status=True, sumPayment=1008, sumCarriage=200, cargoList=cargo[::-1])]},
                "alibaba.trade.fastCreateOrder": {"orderList": [dict(orderId=ORDER)]},
                "alibaba.trade.get.buyerView": {
                    "baseInfo": dict(BASE, status="waitsellersend" if paid else "waitbuyerpay"),
                    "nativeLogistics": DEST, "productItems": [dict(ITEM, **x) for x in lines[::-1]]},
                "alibaba.trade.pay.protocolPay.preparePay": {"paySuccess": True},
            }
            result=io.BytesIO(json.dumps({"result":responses[op],"success":True}).encode())
            result.status=200
            return result
        with patch.object(aop1688,"_open",side_effect=gateway):
            p._client.side_effect = lambda creds:aop1688.Client(creds)
            self.connect()
            saved = self.post("save",url=OFFER,lines=lines,remember=True)
            q = self.post("preview",addressId="18")
            self.assertEqual(q["lines"],saved["lines"])
            self.assertNotIn("alibaba.trade.fastCreateOrder",methods)
            self.assertEqual(self.pay(q)["status"],"paid")
            self.assertEqual(self.post("refresh")["number"],ORDER)
            self.assertEqual(self.rows()["101"]["cost"],"10.08")
            self.assertEqual(methods.count("alibaba.createOrder.preview"),2)
            self.assertEqual(methods.count("alibaba.trade.fastCreateOrder"),1)
            self.assertEqual(methods.count("alibaba.trade.pay.protocolPay.preparePay"),1)

    def test_tracking_preview_payment_date_and_batch_parcels(self):
        self.assertEqual(self.pay(self.quote())["status"],"paid")
        self.client.reset_mock()
        import datetime as dt
        begin = int(dt.datetime(2026,12,21,tzinfo=orders_sync.BJ).timestamp())
        with p._database() as c:
            c.execute("UPDATE procurement_orders SET pay_at=?,sheet_dirty=0", (begin+86399,))
        def preview(**kw):
            return app.post_api("orders/tracking-preview",kw,user=self.staff)
        window = dict(paidFrom="2026-12-21",paidTo="2026-12-21")
        self.assertEqual(preview(**window)["eligible"],1)
        self.assertEqual(preview(**window,search="not-the-item")["eligible"],0)
        self.assertEqual(preview(**window,startDate="2026-12-20")["eligible"],0)
        self.assertEqual(preview(paidFrom="2026-12-22",paidTo="2026-12-22")["eligible"],0)
        self.assertEqual(preview(status="1688 待取快递单号")["missing"],1)
        self.assertEqual(preview(status="1688 已有快递单号")["eligible"],0)
        self.assertEqual(app.post_api("orders/tracking-preview",{},user=self.admin)["eligible"],0)
        for bad in (dict(paidFrom="2026-12-20"),dict(paidFrom="2026-12-22",paidTo="2026-12-21"),
                    dict(includeTracked="false")):
            with self.assertRaises(ValueError):
                preview(**bad)
        for bad in (dict(agentIds="main"),dict(store=self.main)):
            with self.assertRaises(PermissionError):
                preview(**bad)
        self.client.logistics.assert_not_called()
        self.client.detail.assert_not_called()
        self.client.logistics.return_value = [dict(number="0123",company="顺丰"),dict(number="0123"),
                                              dict(number="YT002",company="圆通"),dict(number="**0")]
        def start(**kw):
            with patch.object(app.workflow,"job",side_effect=lambda kind,fn,key:fn()):
                return app.post_api("orders/tracking",kw,user=self.staff)
        result = start(**window)
        self.assertIn("新增快递单号 2 个", result["detail"])
        self.client.logistics.assert_called_once_with(NUMBER)
        self.assertEqual(preview()["eligible"],0)
        self.assertEqual(preview(includeTracked=True)["existing"],1)
        self.assertEqual(preview()["undated"],1)
        self.assertEqual(app.get_api("orders",dict(status="1688 已有快递单号"),user=self.staff)["total"],1)
        with self.assertRaises(ValueError):
            start()
        self.client.logistics.return_value = [dict(number="0123"),dict(number="333",company="申通")]
        self.assertIn("新增快递单号 1 个",start(includeTracked=True)["detail"])
        self.assertIn("无变化 1 笔",start(includeTracked=True)["detail"])
        purchase = self.rows()["101"]["purchase"]
        self.assertEqual([x["number"] for x in purchase["tracking"]],["0123","YT002","333"])
        self.assertEqual(purchase["tracking"][0]["company"],"顺丰")
        self.assertEqual((purchase["total"],purchase["payAt"]),("26.00",begin+86399))
        with p._database() as c:
            self.assertEqual(c.execute("SELECT sheet_dirty FROM procurement_orders").fetchone()[0],1)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_tracking_revalidates_authority_order_and_account_before_writing(self):
        self.pay(self.quote())
        self.client.reset_mock()
        targets, _ = app._order_results({},self.staff,tracking=True)
        with p._database() as c:
            c.execute("UPDATE users SET permissions='[]' WHERE id=?", (self.staff["id"],))
        self.assertIn("跳过 1 笔",p.pull_tracking(targets,self.staff)["detail"])
        self.client.logistics.assert_not_called()
        def replaced(n):
            with p._database() as c:
                c.execute("UPDATE procurement_orders SET number='1234567',tracking='[]'")
            return [dict(number="obsolete")]
        self.client.logistics.side_effect = replaced
        self.assertIn("跳过 1 笔",p.pull_tracking(targets,self.agent)["detail"])
        self.assertFalse(self.rows()["101"]["purchase"]["tracking"])
        with p._database() as c:
            c.execute("UPDATE procurement_orders SET binding='other'")
        self.assertEqual(app.post_api("orders/tracking-preview",{},user=self.agent)["unbound"],1)
        self.assertEqual(p.pull_tracking(targets,self.agent)["jobState"],"失败")
        self.client.logistics.assert_called_once()

    def test_tracking_shipped_receipt_fallback_and_failure_isolation(self):
        self.pay(self.quote())
        self.client.reset_mock()
        targets,_ = app._order_results({},self.agent,tracking=True)
        self.assertIn("暂未返回 1 笔",p.pull_tracking(targets,self.agent)["detail"])
        self.receipt.update(status="shipped", tracking=[dict(number="TEST1", company="圆通")])
        self.client.logistics.side_effect=p.AopError("invalid credential - do not disclose")
        self.assertIn("更新 1 笔",p.pull_tracking(targets,self.agent)["detail"])
        self.assertEqual(self.rows()["101"]["purchase"]["tracking"][0]["number"],"TEST1")
        self.client.detail.side_effect=TimeoutError("secret")
        targets,_ = app._order_results(dict(includeTracked=True),self.agent,tracking=True)
        result=p.pull_tracking(targets,self.agent)
        self.assertEqual(result["jobState"],"失败")
        self.assertNotIn("secret",result["detail"])
        self.assertEqual(self.rows()["101"]["purchase"]["tracking"][0]["number"],"TEST1")
        self.client.pay.assert_not_called()
        self.client.create.assert_not_called()

    def _export(self,columns,user=None,**kw):
        import io
        import zipfile
        from xml.etree import ElementTree
        body = dict({"scope":"matches","columns":columns},**kw)
        data=app.post_api("orders/export",body,user=user or self.agent)
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            for f in book.namelist():
                ElementTree.fromstring(book.read(f))
            root = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
            self.assertFalse(root.findall(".//{*}f"))
            return [["".join(c.itertext()) for c in row] for row in root.find("{*}sheetData")]

    def test_xlsx_multispec_tracking_literals_amounts_and_no_secrets(self):
        self.multi_draft()
        self.pay(self.post("preview",addressId="8"))
        self.post("save",note="=1+2 & <备注>")
        self.receipt.update(status="shipped",tracking=[dict(number="000123",company="A"),dict(number="456",company="B")])
        self.post("refresh")
        fields=["order_id","purchase_number","spec","quantity","tracking","carrier","note","cost","freight"]
        header,row = self._export(fields,search="000123")
        self.assertEqual(header[4],"采购快递单号")
        self.assertEqual(row,["101",NUMBER,"蓝色 L × 2；红色 M × 3","5","000123\n456","A\nB","=1+2 & <备注>","26.00","2.50"])
        options=app.get_api("orders/export-fields",{},user=self.staff)
        all_columns = [k for g in options["groups"] for k,_ in g["fields"]]
        full = self._export(all_columns,user=self.staff,status="1688 已有快递单号")
        self.assertEqual(len(full),2)
        for hidden in ("never-render","only-for-one-owner","13000000000","测试路1号"):
            self.assertNotIn(hidden,str(full))
        with self.assertRaises(PermissionError):
            self._export(fields,user=dict(self.staff,permissions=[]))
        with self.assertRaises(PermissionError):
            self._export(fields,user=self.staff,store=self.main)
        with self.assertRaises(PermissionError):
            self._export(fields,user=self.agent,agentIds="main")

    def test_xlsx_current_page_or_every_filtered_order_across_pages(self):
        with p._database() as c:
            c.executemany("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,article,seller_price,cost)
                             VALUES(?,?,'test',?,?,'100','42')""",
                          [(self.sid,"long-"+str(i),"2026-12-21T23:59:30.000+08:00","品类A") for i in range(58)])
        filters=dict(search="品类A",startDate="2026-12-21",endDate="2026-12-21T23:59",status="预警",offset=50)
        page=app.get_api("orders",filters,user=self.agent)
        self.assertEqual((page["total"],len(page["items"])),(58,8))
        header,*all_rows=self._export(["order_id","ratio"],**filters)
        self.assertEqual(header,["WB 订单号","成本占比"])
        self.assertEqual(len(all_rows),58)
        self.assertEqual(all_rows[0][1],"0.42")
        self.assertEqual(len(self._export(["order_id"],offset=50)),62)
        self.assertEqual(len(self._export(["order_id"],user=self.admin,agentIds="main")),4)
        self.assertEqual(len(self._export(["order_id"],user=self.admin,agentIds=str(self.agent["id"]))),62)
        self.assertEqual(self._export(["order_id"],scope="page",**filters)[1:],
                         [[x["order_id"]] for x in page["items"]])
        with self.assertRaisesRegex(ValueError,"没有可导出"):
            self._export(["order_id"],**dict(filters,endDate="2026-12-21T23:58"))

    def test_previous_day_only_exports_matching_parcels_not_payment_or_wb_date(self):
        self.pay(self.quote())
        self.client.logistics.return_value = [dict(number="1",company="A",shippedAt="2026-12-20 23:59:59"),
                                              dict(number="2",company="B",shippedAt="2026-12-21 00:00:00"),
                                              dict(number="3",company="C")]
        self.receipt["address"] = dict(A,mobile="****")
        targets,_ = app._order_results({},self.agent,tracking=True)
        self.assertIn("新增快递单号 3 个",p.pull_tracking(targets,self.agent)["detail"])
        self.assertEqual(p._merge_parcels(self.rows()["101"]["purchase"]["tracking"], [dict(number="2")])[1]
                         ["shippedAt"],"2026-12-21 00:00:00")
        fields = ["order_id","tracking","carrier","shipped_at"]
        self.assertEqual(self._export(fields,shipmentDate="2026-12-21")[1],["101","2","B","2026-12-21 00:00:00"])
        self.assertEqual(self._export(fields,status="1688 已有快递单号")[1][1],"1\n2\n3")
        with self.assertRaises(ValueError):
            self._export(fields,shipmentDate="2026-12-17")
        with self.assertRaises(ValueError):
            self._export(fields,shipmentDate="2026-12-42")

    def test_fbs_cancellation_modes_cover_partial_status_and_checkout(self):
        self.draft()
        item = self.batch_preview()
        with p._database() as c:
            c.execute("UPDATE wb_orders SET supplier_status='cancel_carrier' WHERE store_id=? AND order_id='101'",(self.sid,))
            c.execute("UPDATE wb_orders SET wb_status=' Canceled_By_Carrier ' WHERE store_id=? AND order_id='102'",(self.sid,))
            c.execute("UPDATE wb_orders SET is_canceled=1 WHERE store_id=? AND order_id='103'",(self.main,))
        def rows(mode,user=None,**kw):
            return app.get_api("orders",dict(cancelMode=mode,**kw),user=user or self.agent)
        self.assertEqual(rows("hide")["total"],1)
        self.assertEqual(rows("all")["total"],3)
        self.assertEqual(rows("only",self.admin)["total"],3)
        self.assertEqual(rows("only",self.admin,agentIds="main")["total"],1)
        self.assertEqual(rows("only",self.staff,search="101")["total"],1)
        self.assertEqual(app.get_api("orders",dict(status="已取消"),user=self.agent)["total"],2)
        self.assertEqual(rows("all",status="可批量采购")["total"],0)
        self.assertEqual(rows("all",status="待填成本")["total"],1)
        for o in rows("only")["items"]:
            self.assertEqual((o["is_canceled"],o["warning"],o["lifecycleStatus"]),(1,"已取消","canceled"))
            purchase=o["purchase"]
            self.assertTrue(purchase["wbCanceled"])
            self.assertFalse(purchase["canPay"] or purchase["batchReady"] or purchase["canRepurchase"])
        with self.assertRaisesRegex(ValueError,"已取消"):
            self.post("preview",addressId="8")
        with self.assertRaisesRegex(ValueError,"已取消"):
            self.batch_preview("102")
        with self.assertRaisesRegex(ValueError,"已取消"):
            self.batch_confirm([item],total=item["total"])
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_fbs_custom_size_before_and_after_status_filter_export_and_boundaries(self):
        with p._database() as c:
            c.executemany("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,article,is_canceled)
                VALUES(?,?,'测试店铺','2026-12-22T09:01:00+08:00','SIZE',?)""",
                [(self.sid,"row-%03d"%i,int(i%4==0)) for i in range(121)])
        def orders(**params):
            return app.get_api("orders",params,user=self.staff)
        base=dict(search="size",cancelMode="hide",startDate="2026-12-22",endDate="2026-12-22",pageSize="17")
        for status in ("","待填成本"):
            args=dict(base,status=status)
            pages=[orders(**args,offset=i) for i in range(0,90,17)]
            self.assertTrue(all(p["total"]==90 and p["pageSize"]==17 for p in pages))
            self.assertEqual([len(p["items"]) for p in pages],[17,17,17,17,17,5])
            ids=[x["order_id"] for p in pages for x in p["items"]]
            self.assertEqual(len(set(ids)),90)
            self.assertEqual(self._export(["order_id"],scope="page",offset=17,**args)[1:],[[x] for x in ids[17:34]])
            self.assertEqual(self._export(["order_id"],offset=17,**args)[1:],[[x] for x in ids])
        self.assertEqual(len(orders(**dict(base,pageSize=500))["items"]),90)
        self.assertEqual(orders(**dict(base,cancelMode="only"))["total"],31)
        self.assertEqual(len(orders(**dict(base,cancelMode="all",pageSize="100"))["items"]),100)
        self.assertEqual(orders(**dict(base,pageSize=1))["pageSize"],1)
        for bad in (0,-1,"-1",True,2.5,"3.5",501,None,"",[]):
            with self.assertRaises(ValueError):
                orders(pageSize=bad)
        for invalid in ("no",["only"],None):
            with self.assertRaises(ValueError):
                orders(cancelMode=invalid)

    def test_canceled_wb_keeps_paid_order_history_tracking_and_blocks_repurchase(self):
        self.pay(self.quote())
        with p._database() as c:
            c.execute("UPDATE wb_orders SET is_canceled=1 WHERE store_id=? AND order_id='101'",(self.sid,))
        for mode,n in (("hide",0),("all",1),("only",1)):
            args=dict(cancelMode=mode,status="1688 已付款待发货")
            self.assertEqual(app.get_api("orders",args,user=self.agent)["total"],n)
            self.assertEqual(app.post_api("orders/tracking-preview",args,user=self.agent)["eligible"],n)
        order = self.rows()["101"]["purchase"]
        self.assertEqual(order["number"],NUMBER)
        self.assertTrue(order["canRefresh"])
        self.receipt.update(status="refunded",fullRefund=True)
        original=self.post("refresh")
        self.assertFalse(original["canRepurchase"])
        with self.assertRaisesRegex(ValueError,"已取消"):
            self.post("repurchase",number=NUMBER,revision=original["revision"],confirm=True)
        self.assertEqual(self.rows()["101"]["purchase"]["number"],NUMBER)
        self.client.pay.assert_called_once()

    def test_dropship_auto_only_after_minimum_quote_and_no_quantity_change(self):
        self.connect()
        self.post("save",url=URL,specId="abc",quantity=1,remember=True)
        minimum = p.MinimumOrderError("起批数量不足")
        totals = dict(total="4.00",goods="2.10",freight="1.90")
        self.receipt.update(totals,quantity=1)
        self.client.preview.side_effect=[minimum,totals,totals]
        q=self.post("preview",addressId="8")
        self.assertEqual((q["buyMode"],q["flow"],q["quantity"],q["total"]),("auto","saleproxy",1,"4.00"))
        for wrong in ({},dict(flow="general")):
            with self.assertRaisesRegex(ValueError,"下单方式"):
                self.post("pay",previewId=q["previewId"],confirm=True,total=q["total"],**wrong)
        self.client.create.assert_not_called()
        paid=self.post("pay",previewId=q["previewId"],confirm=True,total=q["total"],flow="saleproxy")
        self.assertEqual((paid["status"],paid["flow"],paid["quantity"]),("paid","saleproxy",1))
        self.assertEqual([v.kwargs["flow"] for v in self.client.preview.call_args_list],["general","saleproxy","saleproxy"])
        self.assertTrue(all(v.args[2:]==(1,A) for v in self.client.preview.call_args_list))
        self.client.create.assert_called_once_with("555777999000","abc",1,A,flow="saleproxy")
        self.client.pay.assert_called_once_with(NUMBER)
        self.assertEqual(self.rows()["101"]["cost"],"4.00")
        self.receipt.update(status="refunded",fullRefund=True)
        refunded=self.post("refresh")
        fresh=self.post("repurchase",number=NUMBER,revision=refunded["revision"],confirm=True)
        self.assertEqual(fresh["history"][0]["flow"],"saleproxy")
        self.assertEqual((fresh["buyMode"],fresh["flow"]),("auto",""))

    def test_dropship_no_retry_after_create_or_switch_after_confirm(self):
        self.draft()
        r = self.post("save",buyMode="saleproxy",remember=True)
        self.assertEqual(r["buyMode"],"saleproxy")
        self.assertEqual(self.rows()["102"]["purchase"]["buyMode"],"saleproxy")
        with self.assertRaisesRegex(ValueError,"下单方式"):
            self.batch_preview("102")
        q=self.post("preview",buyMode="saleproxy")
        b=dict(previewId=q["previewId"],confirm=True,total=q["total"],flow=q["flow"])
        self.client.preview.return_value=dict(MONEY,total="27.00",freight="3.50")
        with self.assertRaisesRegex(ValueError,"报价"):
            self.post("pay",**b)
        self.client.create.assert_not_called()
        self.client.preview.return_value=MONEY
        self.client.create.side_effect=TimeoutError()
        self.assertEqual(self.post("pay",**b)["status"],"unknown")
        with self.assertRaises(ValueError):
            self.post("pay",**b)
        self.assertTrue(all(x.kwargs["flow"]=="saleproxy" for x in self.client.preview.call_args_list))
        self.client.create.assert_called_once_with("555777999000","abc",2,A,flow="saleproxy")
        self.client.pay.assert_not_called()

    def test_dropship_multi_batch_pins_mode_memory_and_receipt(self):
        r = self.multi_draft()
        r = self.post("save",lines=r["lines"],buyMode="saleproxy",remember=True)
        args={k:r[k] for k in ("url","specId","spec","quantity","lines","buyMode")}
        q=self.post("batch-preview",orderId="102",addressId="8",**args)
        self.assertEqual(q["flow"],"saleproxy")
        item=dict(store=self.sid,orderId="102",previewId=q["previewId"],total=q["total"])
        with self.assertRaisesRegex(ValueError,"下单方式"):
            self.batch_confirm([item],total=q["total"])
        item["flow"]=q["flow"]
        ticket=self.batch_confirm([item],total=q["total"])
        orders_sync._wb.return_value={"orders":[{"id":102,"supplierStatus":"new","wbStatus":"waiting"}]}
        result=self.post("batch-pay",confirm=True,batchId=ticket["batchId"],**item)
        self.assertEqual((result["status"],result["flow"]),("paid","saleproxy"))
        self.client.create_lines.assert_called_once_with("555777999000",r["lines"],A,flow="saleproxy")
        self.client.create.assert_not_called()
        self.client.pay.assert_called_once_with(NUMBER)

    def test_dropship_does_not_switch_on_unrelated_error_or_forced_wholesale(self):
        self.draft()
        for exc in (TimeoutError(),p.AopError("请核对库存、起批量和收货地区")):
            self.client.preview.reset_mock()
            self.client.preview.side_effect = exc
            with self.assertRaises(type(exc)):
                self.post("preview")
            self.assertEqual(self.client.preview.call_count,1)
        self.post("save",buyMode="general",remember=True)
        self.client.preview.reset_mock()
        self.client.preview.side_effect = p.MinimumOrderError("起批量")
        with self.assertRaisesRegex(ValueError,"普通批发"):
            self.post("preview",buyMode="general")
        self.assertEqual(self.client.preview.call_count,1)
        for bad in ("invalid","",{},None):
            with self.assertRaisesRegex(ValueError,"下单方式"):
                self.post("save",buyMode=bad)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_dropship_existing_order_never_created_again_or_switched(self):
        self.draft()
        self.post("save",buyMode="saleproxy")
        q=self.post("preview")
        self.receipt.update(total="27.00",freight="3.50")
        self.assertEqual(self.post("pay",previewId=q["previewId"],confirm=True,total=q["total"],
                                   flow="saleproxy")["status"],"unpaid")
        with self.assertRaisesRegex(ValueError,"仅可修改备注"):
            self.post("save",buyMode="general")
        pending=self.post("preview")
        self.assertEqual(pending["flow"],"saleproxy")
        self.assertEqual(self.post("pay",previewId=pending["previewId"],confirm=True,total=pending["total"],
                                   flow="saleproxy")["status"],"paid")
        self.client.create.assert_called_once()
        self.client.pay.assert_called_once()
        self.assertEqual(self.client.preview.call_count,2)

    def closed_order(self):
        q = self.quote()
        self.client.pay.side_effect = lambda n: self.receipt.update(status="closed",closedUnpaid=True,
                                                                   duplicateClose=True)
        orig = self.pay(q)
        self.assertEqual(orig["status"],"closed")
        self.assertTrue(orig["canRetryPayment"])
        self.assertFalse(orig["canPay"] or orig["batchReady"] or orig["canRepurchase"])
        self.client.reset_mock()
        return dict(number=NUMBER,revision=orig["revision"])

    def retry_body(self, old):
        q = self.post("retry-preview",**old)
        self.assertEqual(q["number"],old["number"])
        self.assertTrue(q["duplicateClose"])
        self.assertEqual(q["retryRevision"],old["revision"])
        return dict(previewId=q["previewId"], confirm=True, total=q["total"], flow=q["flow"],
                    retryOf=q["retryOf"],retryRevision=q["retryRevision"],notBought=True)

    def closed_pair(self):
        self.closed_order()
        first = dict(self.receipt)
        second_addr = self.client.addresses.return_value[1]
        orders_sync._wb.return_value={"orders":[dict(id=i,supplierStatus="new",wbStatus="waiting")
                                                for i in (101,102)]}
        self.client.product.return_value["specs"].append(dict(SPEC,specId="def",spec="红色 M"))
        lines = [dict(specId="abc",quantity=1),dict(specId="def",quantity=2)]
        self.post("save",orderId="102",url=URL,lines=lines,buyMode="saleproxy",remember=False)
        self.client.preview_lines.return_value = MONEY
        self.client.create_lines.return_value = "202020"
        self.receipt.update(status="unpaid",specId="",lines=lines,quantity=3,address=second_addr,orderId="202020")
        q = self.post("preview",orderId="102",addressId="9")
        self.post("pay",orderId="102",previewId=q["previewId"],confirm=True,total=q["total"],flow=q["flow"])
        self.receipts = {NUMBER:first,"202020":dict(self.receipt,duplicateClose=False)}
        self.client.detail.side_effect = lambda n:dict(self.receipts[n])
        self.client.pay.side_effect = lambda n:self.receipts[n].update(status="paid")
        self.client.reset_mock()
        # These are closed receipts, independent of the current template and default address.
        with p._database() as c:
            c.execute("DELETE FROM procurement_templates")
            c.execute("UPDATE procurement_accounts SET address_id=''")

    def batch_retry_item(self, oid):
        old = self.rows()[oid]["purchase"]
        q = self.post("batch-retry-preview",orderId=oid,number=old["number"],revision=old["revision"])
        return dict(store=self.sid,orderId=oid,previewId=q["previewId"],total=q["total"],flow=q["flow"],
                    retryOf=q["retryOf"],retryRevision=q["retryRevision"],addressId=q["addressId"],
                    confirmDuplicate=q["duplicateClose"])

    def confirm_retries(self, items, **kw):
        return self.post("batch-retry-confirm",**dict(dict(items=items,total="52.00",confirm=True,notBought=True),**kw))

    def test_batch_retry_two_original_addresses_modes_and_one_payment_each(self):
        self.closed_pair()
        filters=dict(status="可批量重新支付")
        self.assertEqual(app.get_api("orders",filters,user=self.agent)["total"],2)
        self.assertEqual(app.get_api("orders",dict(filters,pageSize=1,offset=1),user=self.agent)["items"][0]["order_id"],"102")
        self.assertEqual(app.get_api("orders",filters,user=self.admin)["total"],0)
        self.assertEqual(app.get_api("orders",dict(status="可批量采购"),user=self.agent)["total"],0)
        with self.assertRaises(PermissionError):
            app.get_api("orders",filters,user=self.staff)
        items = [self.batch_retry_item(oid) for oid in ("101","102")]
        self.assertEqual([item["addressId"] for item in items],["8","9"])
        self.assertEqual([item["flow"] for item in items],["general","saleproxy"])
        ticket = self.confirm_retries(items)
        self.assertEqual(ticket["count"],2)
        self.client.create.assert_not_called()
        self.client.create_lines.assert_not_called()
        self.client.pay.assert_not_called()
        for i,item in enumerate(items):
            new = str(99901+i)
            self.receipts[new] = dict(self.receipts[item["retryOf"]],status="unpaid",orderId=new,closedUnpaid=False)
            creator = self.client.create_lines if i else self.client.create
            creator.return_value = new
            result = self.post("batch-retry-pay",batchId=ticket["batchId"],confirm=True,notBought=True,**item)
            self.assertEqual((result["status"],result["number"]),("paid",new))
            self.assertEqual(result["history"][0]["number"],item["retryOf"])
            self.assertEqual(result["history"][0]["status"],"closed")
            self.assertEqual(creator.call_args.args[-1]["id"],item["addressId"])
            self.assertEqual(creator.call_args.kwargs["flow"],item["flow"])
            self.assertEqual(self.rows()[item["orderId"]]["cost"],"26.00")
            with self.assertRaises(ValueError):
                self.post("batch-retry-pay",batchId=ticket["batchId"],confirm=True,notBought=True,**item)
        self.assertEqual([c.args[0] for c in self.client.pay.call_args_list],["99901","99902"])
        self.assertEqual(app.get_api("orders",filters,user=self.agent)["total"],0)

    def test_batch_retry_cannot_mix_paths_change_original_or_bypass_review(self):
        self.closed_pair()
        first,second = [self.batch_retry_item(oid) for oid in ("101","102")]
        for bad in (dict(notBought=False),dict(confirm=False),dict(total="51.99"),dict(items=[first,first]),
                    dict(items=[]),dict(items=[first]*51)):
            with self.assertRaises(ValueError):
                self.confirm_retries(**dict({"items":[first,second]},**bad))
        for change in (dict(retryOf=second["retryOf"]),dict(retryRevision=9999),dict(addressId="9"),
                       dict(total="27.00"),dict(confirmDuplicate=False),dict(flow="saleproxy")):
            with self.assertRaises(ValueError):
                self.confirm_retries([second,dict(first,**change)])
        with self.assertRaises(ValueError):
            self.batch_confirm([first,second])
        with self.assertRaises(PermissionError):
            self.post("batch-retry-preview",user=self.staff,number=NUMBER,revision=first["retryRevision"])
        self.post("connect-official",self.admin,appKey="other",appSecret="other",accessToken="independent-buyer",confirm=True)
        with self.assertRaises(PermissionError):
            self.post("batch-retry-confirm",user=self.admin,items=[first,second],total="52.00",confirm=True,notBought=True)
        ticket=self.confirm_retries([first],total="26.00")
        with self.assertRaises(ValueError):
            self.confirm_retries([first],total="26.00")
        pay=dict(first,confirm=True,notBought=True,batchId=ticket["batchId"])
        for action in ("pay","batch-pay","retry-pay"):
            with self.assertRaises(ValueError):
                self.post(action,**pay)
        for change in (dict(batchId="another"),dict(confirmDuplicate=False),dict(notBought=False),dict(addressId="9"),second):
            with self.assertRaises(ValueError):
                self.post("batch-retry-pay",**dict(pay,**change))
        single = self.retry_body(dict(number=NUMBER,revision=first["retryRevision"]))
        with self.assertRaises(ValueError):
            self.confirm_retries([dict(first,previewId=single["previewId"])],total="26.00")
        self.client.create.assert_not_called()
        self.client.create_lines.assert_not_called()
        self.client.pay.assert_not_called()

    def test_batch_retry_rechecks_old_payment_wb_and_price_after_confirmation(self):
        self.closed_pair()
        rows = [self.batch_retry_item(oid) for oid in ("101","102")]
        ticket=self.confirm_retries(rows)
        def pay(item):
            return self.post("batch-retry-pay",confirm=True,notBought=True,batchId=ticket["batchId"],**item)
        self.receipts[NUMBER].update(status="paid",closedUnpaid=False)
        with self.assertRaisesRegex(ValueError,"未确认原单"):
            pay(rows[0])
        self.client.preview_lines.return_value = dict(MONEY,total="28.00",freight="4.50")
        with self.assertRaisesRegex(ValueError,"报价"):
            pay(rows[1])
        self.client.preview_lines.return_value = MONEY
        orders_sync._wb.return_value={"orders":[dict(id=102,supplierStatus="cancel",wbStatus="canceled")]}
        with self.assertRaisesRegex(ValueError,"取消"):
            pay(rows[1])
        self.assertFalse(self.rows()["102"]["purchase"]["canRetryPayment"])
        self.assertTrue(all(not self.rows()[i]["purchase"]["history"] for i in ("101","102")))
        self.client.create.assert_not_called()
        self.client.create_lines.assert_not_called()
        self.client.pay.assert_not_called()

    def test_batch_retry_expired_approval_and_double_click_cannot_duplicate_orders(self):
        self.closed_pair()
        first,second=[self.batch_retry_item(oid) for oid in ("101","102")]
        ticket=self.confirm_retries([first,second])
        def submit(item):
            return self.post("batch-retry-pay",confirm=True,notBought=True,batchId=ticket["batchId"],**item)
        with patch.object(p,"_now",return_value=p._now()+301):
            with self.assertRaisesRegex(ValueError,"过期"):
                submit(second)
        self.client.create_lines.assert_not_called()
        self.client.create.side_effect = TimeoutError()
        def concurrent(_):
            try:
                return submit(first)["status"]
            except ValueError:
                return "blocked"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(concurrent,range(2))),["unknown","blocked"])
        self.client.create.assert_called_once()
        self.client.pay.assert_not_called()
        pending=self.rows()["102"]["purchase"]
        self.assertEqual((pending["status"],pending["number"],pending["history"]),("closed","202020",[]))
        self.assertEqual(self.rows()["101"]["purchase"]["history"][0]["number"],NUMBER)

    def test_batch_retry_only_includes_locally_eligible_then_live_checks_closed(self):
        self.closed_pair()
        self.receipts[NUMBER].update(closedUnpaid=False)
        with self.assertRaisesRegex(ValueError,"未确认原单"):
            self.batch_retry_item("101")
        with p._database() as c:
            c.execute("UPDATE wb_orders SET cost='10.00' WHERE order_id='102'")
            c.execute("UPDATE wb_orders SET supplier_status='complete' WHERE order_id='101'")
        self.assertEqual(app.get_api("orders",dict(status="可批量重新支付"),user=self.agent)["total"],0)
        for oid in ("101","102"):
            with self.assertRaises(ValueError):
                self.batch_retry_item(oid)
        self.client.pay.assert_not_called()

    def test_closed_preview_preserves_original_until_confirmed_and_never_pays_original(self):
        old = self.closed_order()
        self.post("address",addressId="9")
        with p._database() as c:
            c.execute("UPDATE wb_orders SET sheet_purchase_number=? WHERE store_id=? AND order_id='101'",(NUMBER,self.sid))
        fresh = dict(MONEY,freight="3.00",total="26.50")
        self.client.preview.return_value = fresh
        b = self.retry_body(old)
        self.assertEqual(b["total"],"26.50")
        self.client.preview.assert_called_once_with("555777999000","abc",2,A,flow="general")
        original = self.rows()["101"]["purchase"]
        self.assertEqual((original["number"],original["status"],original["history"]),(NUMBER,"closed",[]))
        self.assertEqual(self.rows()["102"]["purchase"]["specId"],"abc")
        for change in (dict(notBought=False),dict(confirm=False),dict(retryOf="111"),
                       dict(retryRevision=12),dict(total="26.00"),dict(previewId="bad"),dict(flow="saleproxy")):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.post("retry-pay",**dict(b,**change))
        for action in ("pay","batch-pay","preview","repurchase"):
            with self.assertRaises(ValueError):
                self.post(action,**b)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()
        new = dict(self.receipt,**fresh,orderId="778899",status="unpaid",closedUnpaid=False)
        self.client.create.return_value = new["orderId"]
        self.client.detail.side_effect = lambda n:dict(self.receipt if n==NUMBER else new)
        self.client.pay.side_effect = lambda n:new.update(status="paid")
        result = self.post("retry-pay",**b)
        self.assertEqual((result["status"],result["number"],result["quantity"]),("paid","778899",2))
        self.client.create.assert_called_once_with("555777999000","abc",2,A,flow="general")
        self.client.pay.assert_called_once_with("778899")
        earlier,=result["history"]
        self.assertEqual((earlier["status"],earlier["number"],earlier["paidAmount"],earlier["payAt"]),
                         ("closed",NUMBER,"0.00",0))
        self.assertNotIn("destination",earlier)
        self.assertTrue(earlier["duplicateClose"])
        self.assertEqual(self.rows()["101"]["cost"],"26.50")
        self.assertEqual(self.rows()["102"]["purchase"]["specId"],"abc")
        self.assertEqual(app.get_api("orders",dict(search=NUMBER),user=self.agent)["items"][0]["order_id"],"101")
        with self.assertRaises(ValueError):
            self.post("retry-pay",**b)
        self.client.create.assert_called_once()
        self.client.pay.assert_called_once()

    def test_closed_retry_refuses_ambiguous_changed_reassigned_or_canceled_receipt(self):
        old=self.closed_order()
        for user in (self.staff,self.admin):
            with self.assertRaises(PermissionError):
                self.post("retry-preview",user,**old)
        for wrong in (dict(revision=0),dict(number="42"),dict(quick=True)):
            with self.assertRaises(ValueError):
                self.post("retry-preview",**dict(old,**wrong))
        for delta in (dict(closedUnpaid=False),dict(status="unpaid"),dict(status="paid"),
                      dict(status="refunded"),dict(fullRefund=True),dict(quantity=1),dict(specId="wrong"),
                      dict(tracking=[dict(number="SF1")]),dict(address=dict(A,mobile="****")),
                      dict(total="27.00",freight="3.50")):
            self.client.detail.side_effect=lambda n:dict(self.receipt,**delta)
            with self.subTest(delta=delta),self.assertRaises(ValueError):
                self.post("retry-preview",**old)
        self.client.detail.side_effect=lambda n:dict(self.receipt)
        b=self.retry_body(old)
        self.receipt.update(closedUnpaid=False)
        with self.assertRaises(ValueError):
            self.post("retry-pay",**b)
        self.receipt.update(closedUnpaid=True)
        self.client.preview.return_value=dict(MONEY,total="27.00",freight="3.50")
        with self.assertRaisesRegex(ValueError,"报价"):
            self.post("retry-pay",**b)
        self.client.preview.return_value=MONEY
        orders_sync._wb.return_value={"orders":[dict(id=101,supplierStatus="cancel",wbStatus="canceled")]}
        with self.assertRaisesRegex(ValueError,"取消"):
            self.post("retry-pay",**b)
        row=self.rows()["101"]["purchase"]
        self.assertFalse(row["canRetryPayment"])
        self.assertEqual((row["status"],row["number"],row["history"]),("closed",NUMBER,[]))
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_closed_retry_blocks_conflicting_cost_number_or_account(self):
        old=self.closed_order()
        with p._database() as c:
            c.execute("UPDATE wb_orders SET cost='26.00' WHERE order_id='101'")
        self.assertFalse(self.rows()["101"]["purchase"]["canRetryPayment"])
        with self.assertRaisesRegex(ValueError,"成本"):
            self.post("retry-preview",**old)
        with p._database() as c:
            c.execute("UPDATE wb_orders SET cost=NULL,sheet_purchase_number='7777'")
        with self.assertRaisesRegex(ValueError,"采购单号"):
            self.post("retry-preview",**old)
        with p._database() as c:
            c.execute("UPDATE wb_orders SET sheet_purchase_number=''")
            c.execute("UPDATE procurement_accounts SET fingerprint='new-buyer'")
        with self.assertRaisesRegex(ValueError,"买家账号"):
            self.post("retry-preview",**old)
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_closed_retry_concurrent_confirmation_and_missing_receipt_do_not_pay_twice(self):
        old=self.closed_order()
        b=self.retry_body(old)
        self.client.create.side_effect=TimeoutError()
        def submit(_):
            try:
                return self.post("retry-pay",**b)["status"]
            except ValueError:
                return "blocked"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(submit,range(2))),["unknown","blocked"])
        result=self.rows()["101"]["purchase"]
        self.assertFalse(result["canRetryPayment"] or result["number"])
        self.assertEqual(result["history"][0]["number"],NUMBER)
        self.client.create.assert_called_once()
        self.client.pay.assert_not_called()

    def test_closed_retry_reused_supplier_number_never_paid(self):
        old=self.closed_order()
        b=self.retry_body(old)
        result=self.post("retry-pay",**b)
        self.assertEqual(result["status"],"unknown")
        self.assertEqual(result["history"][0]["number"],NUMBER)
        self.client.create.assert_called_once()
        self.client.pay.assert_not_called()

    def test_fbs_sheet_reviews_follow_current_owner_and_block_batch_memory(self):
        self.draft()
        audit = dict(group="new",month="2026-12",row=5,fields=[dict(label="采购规格",sheet="短袖",local="长袖")])
        with p._database() as c:
            c.execute("INSERT INTO procurement_sheet_reviews VALUES(?,?,?,?,?)",
                      (self.agent["id"],self.sid,"101","observed",json.dumps(audit)))
        orders_sync._issue(self.sid,"1688采购回填","101","规格不同")
        params=dict(status="飞书待核对")
        rows=app.get_api("orders",params,user=self.agent)
        self.assertEqual(rows["total"],1)
        self.assertEqual(rows["items"][0]["purchase"]["sheetReview"],audit)
        self.assertFalse(rows["items"][0]["purchase"]["batchReady"])
        cols=["review_row","review_fields","review_sheet","review_local"]
        self.assertEqual(self._export(cols,**params)[1],["新店铺 2026-12 第 5 行","采购规格","短袖","长袖"])
        self.assertEqual(app.get_api("orders",params,user=self.admin)["total"],0)
        restricted=dict(self.staff,storeScope="selected",allowedStores=[])
        self.assertEqual(app.get_api("orders",params,user=restricted)["total"],0)
        self.assertEqual(app.get_api("orders",dict(params,search="102"),user=self.agent)["total"],0)
        with self.assertRaisesRegex(ValueError,"飞书"):
            self.batch_preview()
        self.client.create.assert_not_called()
        self.client.pay.assert_not_called()

    def test_adapter_and_routes_together(self):
        import io
        from urllib.parse import parse_qs
        import aop1688
        from test_1688_trade import ADDRESS, DEST, OFFER, SPEC, ORDER, BASE, ITEM
        methods=[]
        def gateway(req, **kwargs):
            fields=parse_qs(req.data.decode())
            op=req.full_url.split("/")[-2]
            methods.append(op)
            responses={
                "alibaba.trade.receiveAddress.get":[ADDRESS],
                "alibaba.trade.pay.protocolPay.isopen":{"signedStatus":True},
                "alibaba.product.simple.get":{"productInfo":{"productID":OFFER,"subject":"样品","skuInfos":[{"specId":SPEC,"spec":"蓝色"}]}},
                "alibaba.createOrder.preview":{"orderPreviewResuslt":[{"status":True,"sumPayment":1008,"sumCarriage":200}]},
                "alibaba.trade.fastCreateOrder":{"orderId":int(ORDER)},
                "alibaba.trade.get.buyerView":{"baseInfo":dict(BASE,status="waitsellersend"
                        if "alibaba.trade.pay.protocolPay.preparePay" in methods else "waitbuyerpay"),
                        "nativeLogistics":DEST,"productItems":[ITEM]},
                "alibaba.trade.pay.protocolPay.preparePay":{"paySuccess":True},
            }
            result=io.BytesIO(json.dumps({"result":responses[op],"success":True}).encode())
            result.status=200
            return result
        with patch.object(aop1688,"_open",side_effect=gateway):
            p._client.side_effect=lambda creds:aop1688.Client(creds)
            self.connect()
            product=self.post("source",url=OFFER)
            saved=self.post("save",url=OFFER,specId=product["specs"][0]["specId"],quantity=2)
            quote=self.post("preview",addressId="18")
            for k in ("spec","url","specId","quantity","number"):
                self.assertEqual(quote[k],saved[k])
            self.assertEqual(self.pay(quote)["number"],ORDER)
            self.assertEqual(self.rows()["101"]["cost"],"10.08")
            self.assertEqual(methods.count("alibaba.trade.pay.protocolPay.preparePay"),1)

if __name__ == "__main__":
    unittest.main()

