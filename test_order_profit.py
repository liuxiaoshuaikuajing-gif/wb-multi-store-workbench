from decimal import Decimal
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

import app
import auth
import order_export
import order_profit as profit
import orders_sync
import shared


def bill(rid="old", op="销售", **kw):
    base = dict(rrdId=1, srid=rid, nmId=123, vendorCode="ABC", currency="cny",
                sellerOperName=op, docTypeName="销售" if op == "销售" else "",
                orderDt="2026-12-01T02:00:00Z", saleDt="2026-12-10T11:10:00Z", rrDate="2026-12-10",
                quantity=1, retailPriceWithDisc="80.81", commissionPercent=25, forPay="60.6",
                deliveryAmount=1, returnAmount=0, deliveryService="19.4", bonusTypeName="销售时给客户")
    return dict(base, **kw)


class ProfitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = patch.object(shared, "DATA", Path(tmp.name))
        data.start()
        self.addCleanup(data.stop)
        shared.init()
        auth.init()
        orders_sync.init_db()
        self.c = shared.db()
        self.addCleanup(self.c.close)
        self.now = profit._epoch("2026-12-23T09:00:00+08:00")
        self.store = dict(id="s", owner_agent_id=7, connection_version=1, sandbox=0)
        self.order = dict(owner_agent_id=7, store_id="s", order_id="1000", rid="new", nm_id="123",
                          created_at="2026-12-21T12:00:00+08:00", article="ABC", chrt_id="100",
                          seller_price="100", price_source="order-feed/CNY", order_amount="3000", currency="RUB",
                          cost="22.55", purchase={"freight":"5.00"})
        with self.c as c:
            c.execute("""INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,owner_agent_id)
                         VALUES('s','店',X'',0,1,8196,4000000000,0,7)""")
            c.execute("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,rid,nm_id,article,
                         seller_price,cost) VALUES('s','1000','店','2026-12-21T12:00:00+08:00','new','123','ABC','100','22.55')""")

    def add(self, *rows):
        with self.c:
            profit._merge(self.c, (7,"s"), [v for v in map(profit._bill, rows) if v])

    def result(self, **kw):
        return next(profit.with_profit(self.c,[dict(self.order, **kw)]))["profit"]

    def test_paged_delivery_merges_idempotently_and_applies_rate_to_current_price(self):
        self.add(bill(op="物流"))
        self.assertIsNone(self.result()["shipping"])
        self.add(bill(), bill(op="配送"), bill())
        p = self.result()
        self.assertEqual(("33.05","25.00","19.4","同店同货号账单"),
                         (p["amount"],p["commission"],p["shipping"],p["rateSource"]))
        self.assertEqual("-4.40",self.result(cost="60")["amount"])
        self.assertEqual("0.00",self.result(cost="55.6")["amount"])
        self.assertEqual("55.60",self.result(cost="0")["amount"])
        self.assertEqual(1,self.c.execute("SELECT count(*) FROM wb_profit_samples").fetchone()[0])

    def test_actual_payout_precedes_history_only_when_price_matches(self):
        self.add(bill(commissionPercent=10),bill("new"),bill("new","配送",deliveryService="12.30"))
        p=self.result(seller_price="80.81")
        self.assertEqual(("本单账单","20.21","25.75"),(p["rateSource"],p["commission"],p["amount"]))
        self.assertEqual("25.00",self.result()["commission"])
        self.add(bill("new","退货"))
        self.assertEqual("不适用",self.result()["label"])

    def test_reversals_returns_currency_and_ineligible_delivery_are_excluded(self):
        self.add(bill(currency="RUB"), bill(op="罚款及附加费用"), bill(deliveryMethod="FBW"),
                 bill("a"), bill("a","退货"), bill("b","销售冲销"), bill("b"),
                 bill("later",orderDt="2026-12-22T00:00:00Z"))
        self.assertEqual("待核佣金",self.result()["label"])
        self.add(bill(),bill(op="配送",bonusTypeName="取消时给客户"),bill(op="配送",returnAmount=1),
                 bill(op="配送",deliveryService="0"),bill(op="配送",currency="RUB"),bill("stray","配送"))
        self.assertEqual("预计利润（未减运费）",self.result()["label"])
        self.assertIsNone(self.result()["shipping"])
        self.assertEqual("52.45",self.result()["amount"])
        self.add(bill(op="配送",nmId=777))
        self.assertIsNone(self.result()["amount"])

    def test_tenant_store_article_product_and_variant(self):
        self.add(bill(),bill(op="配送"),bill("other", saleDt="2026-12-12", commissionPercent=33),
                 bill("other","配送",deliveryService="7"))
        self.assertEqual("7",self.result()["shipping"])
        self.c.execute("""INSERT INTO wb_orders(store_id,order_id,store_name,created_at,rid,nm_id,chrt_id)
                          VALUES('s','111','店','2026-12-01','old','123','100')""")
        self.assertEqual("19.4",self.result()["shipping"])
        for kw in [dict(owner_agent_id=None),dict(owner_agent_id=8),dict(store_id="t"),
                   dict(article="ABC-1"),dict(nm_id="999"),dict(article="")]:
            self.assertIsNone(self.result(**kw)["amount"])

    def test_missing_data_cancel_returns_and_fractional_rate(self):
        self.add(bill(commissionPercent=23.25))
        self.assertEqual("4.60", self.result(seller_price="6",cost="0")["amount"])
        for kw in [dict(cost=None),dict(cost_invalid=1),dict(cost="NaN"),dict(cost=-1),
                   dict(seller_price=None),dict(seller_price=0),dict(price_source="RUB"),
                   dict(is_canceled=1), dict(lifecycleStatus="returned"),dict(lifecycleStatus="rejected")]:
            self.assertIsNone(self.result(**kw)["amount"])

    def test_first_order_category_fallback_and_bill_precedence(self):
        with patch.object(shared,"wb",side_effect=[
                {"report":[dict(subjectID=9,kgvpChina=20,kgvpMarketplace=99)]},
                {"data":{"products":[{"product":dict(nmId=123,subjectId=9)}]}}]) as wb:
            for part in ("rates","products"):
                profit._sync_part(self.store,part,{},self.now)
            self.assertEqual([123],wb.call_args.args[-1]["nmIds"])
        p=self.result()
        self.assertEqual(("57.45","预计利润（未减运费）"),(p["amount"],p["label"]))
        self.c.execute("INSERT INTO wb_profit_products(owner,store_id,nm_id,subject,checked) VALUES(7,'s','555','9',0)")
        self.add(*(bill(str(i),nmId=555,vendorCode="DEF",commissionPercent=23.25) for i in range(1,4)))
        profit._refresh_categories(self.c,(7,"s"),self.now)
        self.assertEqual("54.20",self.result()["amount"])
        self.assertIsNone(self.result()["shipping"])
        self.add(bill())
        self.assertEqual("52.45",self.result()["amount"])

    def test_incremental_cursor_and_retry_preserve_cache_and_owner(self):
        self.assertEqual({"rates","products","bills"},set(profit._due(self.now)[7,"s"]))
        cursor=10000000000000000001
        with patch.object(shared,"wb",side_effect=[[bill(rrdId=cursor)],{},[],{}]) as wb:
            _,state,rows=profit._fetch_bills(self.store,{},self.now)
            self.assertEqual((1,cursor),(len(rows),state["rrdId"]))
            _,archive,_=profit._fetch_bills(self.store,state,self.now)
            self.assertEqual(cursor,wb.call_args.args[-1]["rrdId"])
            _,daily,_=profit._fetch_bills(self.store,archive,self.now)
            profit._fetch_bills(self.store,daily,self.now+86400)
            self.assertNotIn("through",wb.call_args.args[-1])
            self.assertEqual("2026-12-02",wb.call_args.args[-1]["dateFrom"])
        self.add(bill())
        with patch.object(shared,"wb",side_effect=shared.WBError("限流",429,720)):
            profit._sync_part(self.store,"bills",state,self.now)
        f=self.c.execute("SELECT * FROM wb_profit_sync WHERE part='bills'").fetchone()
        self.assertGreater(f["due"],time.time()+710)
        self.assertIn(str(cursor),f["data"])
        self.assertEqual("52.45",self.result()["amount"])
        with patch.object(shared,"wb",return_value=[bill(op="配送",rrdId=99)]):
            profit._sync_part(dict(self.store,connection_version=2),"bills",{},self.now)
        self.assertIsNone(self.result()["shipping"])

    def test_order_api_and_selected_export_avoid_network_and_preserve_permissions(self):
        self.add(bill(),bill(op="配送"))
        with patch.object(shared,"wb",side_effect=AssertionError("unexpected WB request")):
            agent={"id":7,"role":"agent"}
            item=app.get_api("orders",{},user=agent)["items"][0]
            self.assertEqual(Decimal("33.05"),Decimal(item["profit"]["amount"]))
            self.assertEqual(0,app.get_api("orders",{},user={"id":8,"role":"agent"})["total"])
            export=order_export.columns(["profit_amount","profit_label","profit_rate","profit_shipping"])
            payload=app._order_results({},agent,export=export)
            with zipfile.ZipFile(io.BytesIO(payload)) as z:
                xml=z.read("xl/worksheets/sheet1.xml").decode()
            for value in ("33.05","预计利润","0.25","19.4"):
                self.assertIn(value,xml)
