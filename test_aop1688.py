"""Direct 1688 adapter and isolated purchase lifecycle. All network calls are fixtures."""
import hashlib
import hmac
import io
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import aop1688 as aop
import app
import auth
import orders_sync
import procurement as p
import shared
from test_auth import _fake_token
from test_1688_trade import ADDRESS, DEST, OFFER, SPEC, ORDER, BASE, ITEM


def response(data):
    f=io.BytesIO(json.dumps(data,ensure_ascii=False).encode())
    f.status=200
    return f


class OfficialTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for mock in (patch.object(shared,"DATA",Path(tmp.name)),patch.object(auth,"PBKDF2_ITERS",10),
                     patch.object(shared,"_protect",side_effect=lambda value,decrypt=False:bytes(value)),
                     patch.object(aop,"_open",side_effect=self.gateway),
                     patch.object(orders_sync,"_wb")):
            mock.start()
            self.addCleanup(mock.stop)
        shared.init()
        auth.init()
        orders_sync.init_db()
        self.admin=auth.setup_admin("administrator","only-a-test123")
        self.sid=shared.save_store("test",_fake_token("buyer"))
        orders_sync._wb.return_value={"orders":[{"id":101,"supplierStatus":"new","wbStatus":"waiting"}]}
        with p._database() as c:
            c.execute("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,nm_id,chrt_id,article)
                        VALUES(?,'101','test','2026-12-24','100','2','SHIRT')""",(self.sid,))
        self.config=dict(confirm=True,appKey="1234567",appSecret="private-test",accessToken="do-not-log",sourceMode="simple")
        self.direct=[]
        self.errors={}
        self.address=ADDRESS
        self.sku=dict(specId=SPEC,attributes=[dict(attributeName="颜色",attributeValue="蓝色")],amountOnSale=5)

    def post(self,action,**body):
        return app.post_api("procurement/"+action,dict(store=self.sid,orderId="101",**body),user=self.admin)

    def gateway(self,req,**kwargs):
        url=urlsplit(req.full_url)
        self.assertEqual(("https","gw.open.1688.com",""),(url.scheme,url.hostname,url.query))
        self.assertEqual(req.get_method(),"POST")
        self.assertNotIn(b"private-test",req.data)
        fields={k:v[0] for k,v in parse_qs(req.data.decode()).items()}
        self.assertEqual(fields["access_token"],"do-not-log")
        signature=fields.pop("_aop_signature")
        signed=url.path[len("/openapi/"):]+''.join(k+fields[k] for k in sorted(fields))
        self.assertEqual(signature,hmac.new(b"private-test",signed.encode(),"sha1").hexdigest().upper())
        name="/".join(url.path.split("/")[4:6])
        self.direct.append(name)
        if name in self.errors:
            return response(self.errors[name])
        data={
            aop._ADDRESS_GET:{"result":{"receiveAddressItems":[self.address]},"success":True},
            aop._SIGN_GET:{"result":{"success":True,"result":{"paymentAgreements":[
                {"payChannel":"ALIPAY","signedStatus":"true","bindingStatus":"true"}]}}},
            aop.SIMPLE:{"productInfo":{"productID":int(OFFER),"subject":"商品","skuInfos":[self.sku]}},
            aop.CROSS:{"result":{"success":True,"result":{"offerId":int(OFFER),"productSkuInfos":[self.sku]}}},
            aop.PREVIEW:{"orderPreviewResuslt":[{"status":True,"sumPayment":1008,"sumCarriage":200}]},
            aop.CREATE:{"result":{"orderId":int(ORDER)}},
            aop.DETAIL:{"result":dict(baseInfo=dict(BASE,status="waitsellersend" if aop.PAY in self.direct else "waitbuyerpay"),
                                      nativeLogistics=DEST,productItems=[ITEM])},
            aop.PAY:{"result":{"paySuccess":True}},
            aop.LOGISTICS:{"result":[{"logisticsBillNo":"SF123","logisticsCompanyName":"快递"}]},
        }
        if name in (aop.CREATE,aop.PREVIEW):
            self.assertEqual(json.loads(fields["cargoParamList"]),[dict(offerId=int(OFFER),specId=SPEC,quantity=2)])
            self.assertEqual(json.loads(fields["addressParam"])["fullName"],ADDRESS["fullName"])
            self.assertEqual(fields["flow"],"general")
        if name==aop.PAY:
            self.assertEqual(json.loads(fields["tradeWithholdPreparePayParam"]),{"orderId":ORDER})
        return response(data[name])

    def quote(self):
        self.post("save",url=OFFER,quantity=2,specId=SPEC,remember=True)
        return self.post("preview",addressId="18")

    def test_direct_order_requires_confirmation_and_real_receipt(self):
        s=self.post("connect-official",**self.config)
        self.assertTrue(s["official"] and s["signed"])
        self.assertNotIn("do-not-log",json.dumps(s))
        self.assertEqual(self.direct,[aop._ADDRESS_GET,aop._SIGN_GET])
        result=self.post("source",url=OFFER)
        self.assertEqual((SPEC,"颜色 蓝色"),(result["specs"][0]["specId"],result["specs"][0]["spec"]))
        q=self.quote()
        self.assertEqual(q["total"],"10.08")
        self.assertNotIn(aop.CREATE,self.direct)
        self.assertNotIn(aop.PAY,self.direct)
        paid=self.post("pay",confirm=True,previewId=q["previewId"],total=q["total"])
        self.assertEqual((paid["status"],paid["number"]),("paid",ORDER))
        self.assertEqual((1,1),(self.direct.count(aop.PAY),self.direct.count(aop.CREATE)))
        with p._database() as c:
            r=c.execute("SELECT cost FROM wb_orders").fetchone()
            self.assertEqual("10.08",r[0])
        self.assertGreater(p.settings(self.admin)["todayCalls"]["trade"],4)

    def test_inaccessible_goods_never_trigger_another_request(self):
        s=self.post("connect-official",**self.config)
        self.assertNotIn("vendorAvailable",s)
        self.errors[aop.SIMPLE]={"error_code":"gw.AppKeyPermissionDenied","error_message":"not permitted"}
        with self.assertRaises(aop.ProductUnavailable):
            self.post("source",url=OFFER)
        self.assertEqual(self.direct,[aop._ADDRESS_GET,aop._SIGN_GET,aop.SIMPLE])
        with self.assertRaises(ValueError):
            self.post("source-mode",sourceMode="vendor")
        self.post("source-mode",sourceMode="cross")
        self.assertIn("跨境",self.post("source",url=OFFER)["sourceLabel"])
        self.assertEqual(self.direct[-1],aop.CROSS)
        for action in ("connect","restore-vendor"):
            with self.assertRaises((PermissionError,ValueError)):
                self.post(action,confirm=True)
        self.assertNotIn("fallback",p.settings(self.admin)["todayCalls"])

    def test_wrong_offer_cannot_fall_back_and_payment_error_never_retries(self):
        self.post("connect-official",**self.config)
        self.errors[aop.SIMPLE]={"productInfo":{"productID":"123","skuInfos":[self.sku]}}
        with self.assertRaisesRegex(ValueError,"不符"):
            self.post("source",url=OFFER)
        self.errors.clear()
        q=self.quote()
        self.errors[aop.PAY]={"error_code":500,"message":"private-test do-not-log"}
        result=self.post("pay",previewId=q["previewId"],total=q["total"],confirm=True)
        self.assertEqual("unknown",result["status"])
        self.assertNotIn("do-not-log",str(result))
        self.assertEqual(self.direct.count(aop.PAY),1)
        with p._database() as c:
            self.assertIsNone(c.execute("SELECT cost FROM wb_orders").fetchone()[0])

    def test_bad_configuration_preserves_existing_binding_and_privacy(self):
        self.post('connect-official',**self.config)
        self.address=dict(ADDRESS,address="other destination")
        with self.assertRaisesRegex(ValueError,"地址"):
            self.post("connect-official",**self.config)
        self.address=ADDRESS
        self.errors[aop._SIGN_GET]={"error_code":"invalid_token","message":"do-not-log private-test"}
        with self.assertRaisesRegex(ValueError,"授权失效") as exc:
            self.post("connect-official",**self.config)
        self.assertNotIn("do-not-log",str(exc.exception))
        self.assertTrue(p.settings(self.admin)["official"])
        with self.assertRaises(PermissionError):
            app.post_api("procurement/connect-official",self.config,user=dict(role="staff",id=100,permissions=["orders"]))
        with self.assertRaisesRegex(ValueError,"请确认"):
            self.post("connect-official",**dict(self.config,confirm=False))
        self.assertNotIn(aop.CREATE,self.direct)
        self.assertNotIn(aop.PAY,self.direct)

    def test_official_binding_guards_prior_orders_and_token_isolation(self):
        self.post('connect-official',**self.config)
        with p._database() as c:
            before=p._account(c,0)
            c.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,url,spec,spec_id,quantity,number,
                status,total,updated,binding) VALUES(?,'101',0,?,'test',?,2,?,'paid','10.08',1,?)""",
                (self.sid,OFFER,SPEC,ORDER,before["fingerprint"]))
        with self.assertRaisesRegex(ValueError,"原买家"):
            self.post("connect-official",**self.config)
        self.errors[aop.DETAIL]={"result":dict(baseInfo=dict(BASE,status="waitsellersend"),nativeLogistics=DEST,productItems=[ITEM])}
        self.post("connect-official",**self.config)
        with p._database() as c:
            self.assertEqual(before["fingerprint"],p._account(c,0)["fingerprint"])
        other=auth.save_user(dict(username="other01",role="agent",password="dummy-test-only"),acting_user=self.admin)
        with self.assertRaisesRegex(ValueError,"其他主体"):
            app.post_api("procurement/connect-official",self.config,user=other)
        self.assertFalse(p.settings(other)["connected"])
        self.assertEqual(self.direct.count(aop.PAY),0)

    def test_order_timeout_stops_at_one_creation(self):
        self.post("connect-official",**self.config)
        q=self.quote()
        self.errors[aop.CREATE]={"result":{"success":False,"message":"uncertain"}}
        r=self.post("pay",previewId=q["previewId"],total=q["total"],confirm=True)
        self.assertEqual("unknown",r["status"])
        self.assertFalse(r["number"])
        self.assertEqual((self.direct.count(aop.CREATE),self.direct.count(aop.PAY)),(1,0))

    def test_traffic_reduction_keeps_manual_and_pending_work(self):
        self.post("connect-official",**self.config)
        q=self.quote()
        self.post("pay",previewId=q["previewId"],total=q["total"],confirm=True)
        with p._database() as c:
            self.assertAlmostEqual(c.execute("SELECT due FROM procurement_orders").fetchone()[0]-p._now(),1800,delta=3)
        self.errors[aop.DETAIL]={"result":dict(baseInfo=dict(BASE,status="waitbuyerreceive"),nativeLogistics=DEST,productItems=[ITEM])}
        result=self.post("refresh")
        self.assertEqual(result["status"],"shipped")
        self.assertEqual(result["tracking"][0]["number"],"SF123")
        with p._database() as c:
            self.assertAlmostEqual(c.execute("SELECT due FROM procurement_orders").fetchone()[0]-p._now(),21600,delta=3)
        self.post("refresh")
        self.assertEqual(self.direct.count(aop.LOGISTICS),2)

    def test_disconnected_provider_does_not_spin_on_already_paid_orders(self):
        self.post("connect-official",**self.config)
        q=self.quote()
        self.post("pay",previewId=q["previewId"],total=q["total"],confirm=True)
        self.errors[aop.DETAIL]={"error_code":"gateway-timeout"}
        for expected in (120,1800):
            with p._database() as c:
                c.execute("UPDATE procurement_orders SET due=1")
            p._refresh((self.sid,"101"))
            with p._database() as c:
                status,due=c.execute("SELECT status,due FROM procurement_orders").fetchone()
                self.assertEqual(status,"paid")
                self.assertAlmostEqual(due-p._now(),expected,delta=3)
        self.errors.clear()
        self.assertEqual("paid",self.post("refresh")["status"])
        self.assertEqual(self.direct.count(aop.PAY),1)

    def test_migrate_mixed_credentials_and_bindings_without_touching_receipts(self):
        self.post("connect-official",**self.config)
        q=self.quote()
        self.post("pay",previewId=q["previewId"],total=q["total"],confirm=True)
        with p._database() as c:
            acc=p._account(c,0)
            cred=p._read(acc["credential"])
            c.execute("ALTER TABLE procurement_aop_accounts ADD COLUMN vendor INTEGER NOT NULL DEFAULT 1")
            c.execute("UPDATE procurement_accounts SET credential=?,fingerprint='old-id'",
                      (p._seal(dict(cred,vendor=["key","old-secret","retired"])),))
            c.execute("UPDATE procurement_orders SET binding='old-id'")
            c.execute("INSERT INTO procurement_aop_usage VALUES(0,?,?,?,?)",("1234567",aop._day(),"fallback",17))
            c.execute("INSERT INTO procurement_accounts VALUES(?,?,?,?,?,?,?)",
                      (22,p._seal(["legacy","only","account"]),"inactive-id",p._seal([]),"",1,"stub"))
        reads=len(self.direct)
        p.init_db()
        p.init_db()
        self.assertEqual(reads,len(self.direct))
        with p._database() as c:
            new=p._account(c,0)
            self.assertEqual(p._read(new["credential"]),cred)
            self.assertEqual(new["fingerprint"],acc["fingerprint"])
            self.assertEqual(new["address_id"],acc["address_id"])
            self.assertEqual(new["signed"],1)
            self.assertEqual(p._account(c,22,False),{})
            self.assertNotIn("vendor",[r[1] for r in c.execute("PRAGMA table_info(procurement_aop_accounts)")])
            row=p._row(c,(self.sid,"101"))
            self.assertEqual((row["number"],row["status"],row["total"],row["binding"]),(ORDER,"paid","10.08",acc["fingerprint"]))
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_aop_usage WHERE kind='fallback'").fetchone()[0],0)
        self.assertEqual(self.post("refresh")["number"],ORDER)
        self.assertEqual(self.direct.count(aop.PAY),1)

    def test_migration_atomic_on_inconsistent_official_token(self):
        self.post("connect-official",**self.config)
        with p._database() as c:
            c.execute("ALTER TABLE procurement_aop_accounts ADD COLUMN vendor INTEGER NOT NULL DEFAULT 1")
            c.execute("UPDATE procurement_aop_accounts SET token_hash='mismatch'")
            before=p._account(c,0)
        with self.assertRaisesRegex(ValueError,"校验未通过"):
            p.init_db()
        with p._database() as c:
            self.assertEqual(p._account(c,0),before)
            self.assertIn("vendor",[r[1] for r in c.execute("PRAGMA table_info(procurement_aop_accounts)")])
