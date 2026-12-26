"""Offline procurement safeguards for both directions of the Feishu integration."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import orders_feishu as sheets
import orders_sync as sync
import shared
from test_orders_sync import FakeSheet


class PurchaseSheetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.api = FakeSheet()
        self.api.tab = "TARGET"
        for p in (patch.object(shared, "DATA", Path(tmp.name)),
                  patch.object(sheets, "SheetClient", return_value=self.api)):
            p.start()
            self.addCleanup(p.stop)
        shared.init()
        sync.init_db()
        shared.set_setting("feishu_sheet_id", "TARGET")
        with sync.database() as db:
            db.execute("""INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                          VALUES('A','WB-A',x'01',0,1,0,0,0)""")
            db.execute("""INSERT INTO wb_orders(store_id,store_name,order_id,created_at,article,nm_id,seller_price)
                          VALUES('A','WB-A','21','2026-12-12T12:30:00','AA','100','100')""")
        self.url = "https://detail.1688.com/offer/112233.html"
        self.number = "9876543210987654321"

    def purchase(self, status="paid", owner=0):
        with sync.database() as db:
            db.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,status,url,spec,number,
                          goods,freight,total,tracking,note,updated,sheet_dirty)
                          VALUES('A','21',?,?,?,'大号',?,'20','6','26',?,'按规格购买',1,1)""",
                       (owner, status, self.url, self.number, json.dumps([{"company":"顺丰","number":"SF1"},
                                                                        {"company":"圆通","number":"YT1"}])))
            if status == "paid":
                db.execute("UPDATE wb_orders SET cost='26.00'")

    def read(self, field):
        return self.api.cells.get((self.column(field), 2))

    def column(self, field):
        return next(c for (c, r), v in self.api.cells.items() if r == 1 and v == field)

    def test_existing_paid_order_old_header_migrated_once_and_shipping_counted_once(self):
        self.api.cells.update({(i, 1):title for i, (_, title) in enumerate(reversed(sheets.FIELDS))})
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购链接"), self.url)
        self.assertEqual(self.read("采购规格"), "大号")
        self.assertEqual(self.read("采购单号"), self.number)
        self.assertEqual(self.read("采购成本（元）"), 26)
        self.assertEqual(self.read("国内快递费（元）"), 6)
        self.assertEqual(self.read("备注"), "按规格购买")
        self.assertIn("SF1", self.read("采购快递"))
        self.assertIn("YT1", self.read("采购快递"))
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertEqual(sync.list_orders()[0]["cost"], "26.00")
        with sync.database() as db:
            self.assertEqual(db.execute("SELECT sheet_dirty FROM procurement_orders").fetchone()[0], 0)
            db.execute("UPDATE procurement_orders SET updated=2, sheet_dirty=1, note='补发', freight='0', tracking=?",
                       (json.dumps([{"company":"顺丰","number":"SF2"}]),))
        self.assertFalse(sync.reconcile_feishu(["A"])["errors"])
        self.assertIn("SF2", self.read("采购快递"))
        self.assertEqual(self.read("备注"), "补发")
        self.assertEqual(self.read("国内快递费（元）"), 0)

    def test_multiple_specs_share_one_sheet_row_cost_and_freight(self):
        import procurement
        variants = [dict(specId="L", spec="蓝色 L", quantity=2), dict(specId="M", spec="红色 M", quantity=3)]
        item = procurement._selection(dict(specs=variants), variants)
        self.purchase()
        with sync.database() as db:
            db.execute("UPDATE procurement_orders SET spec=?,quantity=?,spec_lines=?",
                       (item["spec"],item["quantity"],item["spec_lines"]))
        for _ in range(2):
            self.assertFalse(sync.sync_feishu()["errors"])
            self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购规格"), "蓝色 L × 2；红色 M × 3")
        self.assertEqual(self.read("采购成本（元）"), 26)
        self.assertEqual(self.read("国内快递费（元）"), 6)
        self.assertEqual(self.read("采购单号"), self.number)
        self.assertIsNone(self.api.cells.get((self.column("采购单号"), 3)))

    def closed_receipt(self):
        self.purchase(status="closed")
        with sync.database() as db:
            db.execute("UPDATE procurement_orders SET tracking='[]'")
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购单号"),self.number)
        self.assertFalse(self.read("采购成本（元）"))
        self.assertFalse(self.read("国内快递费（元）"))

    def test_closed_receipt_is_not_refund_and_keeps_number_until_replacement(self):
        self.closed_receipt()
        with sync.database() as db:
            db.execute("""INSERT INTO procurement_refunds(number,owner,store_id,order_id,total,snapshot,archived_by,archived_at,kind)
                       VALUES(?,0,'A','21','26.00','{"status":"closed"}',1,1,'closed')""",(self.number,))
            db.execute("""UPDATE procurement_orders SET number='',status='unknown',total='',freight='',
                          revision=revision+1,sheet_dirty=1""")
            db.execute("UPDATE wb_orders SET sheet_purchase_number=''")
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购单号"),self.number)
        self.assertFalse(sync.list_orders()[0]["sheet_purchase_number"])
        self.replace_purchase()
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购单号"),"888999")
        self.assertEqual(self.read("采购成本（元）"),34)
        self.assertEqual(self.read("国内快递费（元）"),4)
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(sync.list_orders()[0]["cost"],"34.00")

    def test_manual_cost_on_closed_order_is_never_discarded(self):
        self.closed_receipt()
        self.api.cells[self.column("采购成本（元）"),2] = 26
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购成本（元）"),26)
        self.assertEqual(self.read("采购单号"),self.number)
        with sync.database() as db:
            self.assertTrue(db.execute("SELECT 1 FROM order_sync_issues WHERE stage='1688采购回填'").fetchone())

    def reopen(self):
        self.purchase()
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertFalse(sync.poll_costs()["errors"])
        with sync.database() as db:
            db.execute("""INSERT INTO procurement_refunds(number,owner,store_id,order_id,total,snapshot,archived_by,archived_at)
                       VALUES(?,0,'A','21','26.00','{}',1,1)""",(self.number,))
            db.execute("""UPDATE procurement_orders SET number='',status='draft',total='',freight='',tracking='[]',
                          spec='',revision=revision+1,sheet_dirty=1""")
            db.execute("UPDATE wb_orders SET cost=NULL,sheet_purchase_number=''")

    def test_repurchase_old_receipt_never_reactivates_and_new_cost_includes_freight_once(self):
        self.reopen()
        for i in range(2):
            self.assertFalse(sync.poll_costs()["errors"])
            o = sync.list_orders()[0]
            self.assertIsNone(o["cost"])
            self.assertFalse(o["sheet_purchase_number"])
            for column in ("采购单号","采购成本（元）","国内快递费（元）","采购规格","采购快递"):
                self.assertFalse(self.read(column),column)
        self.replace_purchase()
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertEqual(self.read("采购单号"),"888999")
        self.assertEqual(self.read("采购成本（元）"),34)
        self.assertEqual(self.read("国内快递费（元）"),4)
        self.assertEqual(self.read("采购规格"),"小号")

    def replace_purchase(self):
        with sync.database() as db:
            db.execute("""UPDATE procurement_orders SET number='888999',status='paid',total='34',freight='4',
                          spec='小号',revision=revision+1,sheet_dirty=1""")
            db.execute("UPDATE wb_orders SET cost='34.00'")

    def test_repurchase_between_polls_and_conflicting_manual_values(self):
        self.reopen()
        self.replace_purchase()
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购单号"),"888999")
        self.assertEqual(self.read("采购成本（元）"),34)
        self.assertFalse(self.read("采购快递"))
        self.assertEqual(sync.list_orders()[0]["cost"],"34.00")

    def test_repurchase_refuses_manual_number_or_altered_cost_on_old_row(self):
        self.reopen()
        self.api.cells[self.column("采购成本（元）"),2] = 29
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购成本（元）"),29)
        self.assertEqual(sync.list_orders()[0]["cost"],"29")
        self.api.cells[self.column("采购单号"),2] = "123400"
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购单号"),"123400")
        self.assertEqual(sync.list_orders()[0]["sheet_purchase_number"],"123400")

    def test_manual_receipt_blocks_duplicate_even_before_cost_is_filled(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.api.cells[self.column("采购单号"), 2] = self.number
        self.assertFalse(sync.poll_costs()["errors"])
        order = sync.list_orders()[0]
        self.assertEqual(order["sheet_purchase_number"], self.number)
        self.assertIsNone(order["cost"])

    def test_pending_price_never_recorded_as_paid(self):
        self.purchase("paying")
        with self.assertRaisesRegex(ValueError, "1688"):
            sync.set_cost("A", "21", 900)
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertEqual(self.read("采购单号"), self.number)
        self.assertIsNone(self.read("采购成本（元）"))
        self.api.cells[self.column("采购成本（元）"), 2] = 900
        sync.poll_costs()
        self.assertIsNone(sync.list_orders()[0]["cost"])

    def test_conflicting_user_cells_and_formulas_are_never_overwritten(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.api.cells[self.column("采购成本（元）"), 2] = 999
        self.api.cells[self.column("备注"), 2] = "手工记录"
        formula = {"type":"formula", "text":'=IF(FALSE(),5,"")'}
        self.api.cells[self.column("采购快递"), 2] = formula
        self.purchase()
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购成本（元）"), 999)
        self.assertEqual(self.read("备注"), "手工记录")
        self.assertEqual(self.read("采购快递"), formula)
        self.assertEqual(sync.list_orders()[0]["cost"], "26.00")

    def test_tracking_link_preserved_without_false_conflict_or_ownership(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        url = self.url+"?fromkv=cbuPcPlugin&spm=123&source=abc&amug_biz=x&amug_fl_src=web"
        rich = [{"type":"url","link":url,"text":url}]
        cell = (self.column("采购链接"),2)
        self.api.cells[cell]=rich
        sync._issue("A","1688采购回填","21","采购链接")
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.api.cells[cell],rich)
        self.assertFalse([r for r in sync.list_sync_issues() if r["stage"]=="1688采购回填"])
        self.assertFalse(sync.sync_feishu()["errors"])
        with sync.database() as db:
            self.assertEqual(db.execute("SELECT sheet_dirty FROM procurement_orders").fetchone()[0],0)
            db.execute("UPDATE procurement_orders SET url=?,sheet_dirty=1", (self.url.replace("112233","445566"),))
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.api.cells[cell],rich)

    def test_closed_same_offer_share_tags_preserved_and_never_grant_write_ownership(self):
        self.closed_receipt()
        cell=(self.column("采购链接"),2)
        for query in ("sourceId=abc&spm=xyz.0123",
                      "kj_agent_plugin=abc&fromkv=test&token="+"x"*63+"="):
            url=self.url+"?"+query
            rich=[dict(type="url",link=url,text=url)]
            self.api.cells[cell]=rich
            sync._issue("A","1688采购回填","21","采购链接")
            with sync.database() as db:
                db.execute("UPDATE procurement_orders SET sheet_dirty=1")
            self.assertFalse(sync.poll_costs()["errors"])
            self.assertEqual(self.api.cells[cell],rich)
            self.assertFalse(sheets._purchase_matches("purchase_url",rich,self.url,exact=True))
            self.assertFalse([r for r in sync.list_sync_issues() if r["stage"]=="1688采购回填"])
            for bad in (url+"&skuId=88",url+"&specId=1",url+"&fromkv=again&spm=again",
                        url.replace("112233","112234"),self.url+"?token="+"x"*64):
                self.assertFalse(sheets._purchase_matches("purchase_url",[dict(type="url",link=bad,text=url)],self.url))

    def test_same_link_text_never_hides_other_products_or_variants(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        for url in (self.url+"?skuId=2",self.url+"?specId=3",self.url+"?other=1",
                    self.url.replace("112233","445566"),self.url.replace(".com/",".com.evil/")):
            rich = [{"type":"url","link":url,"text":self.url}]
            self.api.cells[self.column("采购链接"),2]=rich
            self.assertTrue(sync.poll_costs()["errors"])
            self.assertEqual(self.read("采购链接"),rich)

    def test_share_links_and_complete_option_values_are_preserved(self):
        links = [
            "http://detail.m.1688.com/page/index.htm?offerId=112233",
            self.url+"?fromkv=agent&kj_agent_plugin=extension",
            self.url+"?sk=uD35a&spm=88&fromkv=app&source=abc&amug_biz=1",
            self.url+"?forcePC=123456&offerId=112233",
            self.url+"?clickid=abc&_p_isad=1&cosite=aa&tracelog=url&sessionid=hidden&spm=one",
        ]
        for u in links:
            with self.subTest(u=u):
                link=[dict(type="url",link=u,text=u)]
                self.assertTrue(sheets._purchase_matches("purchase_url",link,self.url))
                self.assertFalse(sheets._purchase_matches("purchase_url",link,self.url,exact=True))
                for bad in (u.replace("112233","112234"),u+"&specId=88",u+"&skuId=99",u+"&offerId=9999",
                            u+"&targetUrl=https://invalid.example",u+"#other"):
                    self.assertFalse(sheets._purchase_matches("purchase_url",[dict(type="url",link=bad,text=u)],self.url))
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        with sync.database() as db:
            db.execute("UPDATE procurement_orders SET spec='颜色:黑色 / 尺码:XL'")
        for url in links:
            rich=[dict(type="url",link=url,text=url)]
            self.api.cells[self.column("采购链接"),2]=rich
            self.api.cells[self.column("采购规格"),2]="黑色／XL"
            self.assertFalse(sync.poll_costs()["errors"])
            self.assertEqual(self.read("采购链接"),rich)
            self.assertEqual(self.read("采购规格"),"黑色／XL")
            self.assertEqual(self.read("采购单号"),self.number)
        with sync.database() as db:
            db.execute("UPDATE procurement_orders SET spec='颜色:黑色 / 尺码:L',sheet_dirty=1")
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购规格"),"黑色／XL")

    def test_spec_comparison_never_drops_variants_pictures_or_counts(self):
        def matches(cell, spec, qty=1):
            return sheets._purchase_matches("purchase_spec",cell,spec,quantity=qty)
        self.assertTrue(matches("蓝色","颜色:蓝色"))
        self.assertTrue(matches("蓝色/L","颜色:蓝色 / 尺码:L"))
        self.assertTrue(matches("蓝色*10个","颜色:蓝色",10))
        self.assertFalse(matches("蓝色*10个","颜色:蓝色",1))
        self.assertFalse(matches("蓝色","颜色:蓝色 / 容量:500ml"))
        self.assertFalse(matches("黑色","颜色:黑色 × 1；颜色:白色 × 1",2))
        self.assertFalse(matches("L","颜色:蓝色 / 尺码:L"))
        self.assertFalse(matches("12","尺寸:1 / 宽度:2"))
        for cell in (dict(type="formula",text="=A1"),dict(type="embed-image",fileToken="private")):
            self.assertFalse(matches(cell,"颜色:黑色"))

    def test_reviews_keep_both_sources_recheck_changed_cells_and_clear_after_matching(self):
        import app,workflow
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        picture = dict(type="embed-image",fileToken="private")
        rich = [dict(type="url",link=self.url+"?skuId=7&token=private",text=self.url)]
        self.api.cells[self.column("采购链接"),2]=rich
        self.api.cells[self.column("采购规格"),2]=picture
        with sync.database() as db:
            db.execute("UPDATE wb_orders SET seller_price='100'")
        for n in range(2):
            summary = sync.poll_costs()
            self.assertEqual(summary["review_count"],1)
            self.assertEqual(summary["sync_errors"],[])
            self.assertEqual(self.read("采购链接"),rich)
            self.assertEqual(self.read("采购规格"),picture)
            self.assertEqual(self.read("采购单号"),self.number)
            with sync.database() as db:
                self.assertEqual(db.execute("SELECT sheet_dirty FROM procurement_orders").fetchone()[0],0)
                review=db.execute("SELECT summary FROM procurement_sheet_reviews").fetchone()[0]
                self.assertIn("图片规格",review)
                self.assertNotIn("private",review)
        with patch.object(sync,"poll_costs",return_value=summary):
            notice=workflow.poll_costs(["A"])
            self.assertIn("飞书待核对",notice)
            self.assertIn("保留 1 笔",notice)
        self.api.cells[self.column("采购链接"),2]=self.url
        self.api.cells[self.column("采购规格"),2]="小号"
        self.assertEqual(sync.poll_costs()["review_count"],1)
        with sync.database() as db:
            data=json.loads(db.execute("SELECT summary FROM procurement_sheet_reviews").fetchone()[0])
        self.assertEqual(data["fields"],[dict(label="采购规格",local="大号",sheet="小号")])
        self.api.cells[self.column("采购规格"),2]="大号"
        self.assertFalse(sync.poll_costs()["errors"])
        with sync.database() as db:
            self.assertFalse(db.execute("SELECT 1 FROM procurement_sheet_reviews").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM order_sync_issues WHERE stage='1688采购回填'").fetchone())

    def test_payment_review_does_not_mask_a_real_read_error(self):
        import workflow
        result=sync._sheet_result({"errors":["飞书读取失败 99991672"],"review_count":65,"costs_read":90})
        with patch.object(sync,"poll_costs",return_value=result), self.assertRaisesRegex(ValueError,"99991672"):
            workflow.poll_costs([])

    def test_repaired_time_only_clears_matching_previous_import_issue(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.api.cells[self.column("下单时间（北京）"),2]=16.78
        sync._issue("A","飞书订单","21",sheets.ROW_MISMATCH)
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertTrue(any(e["stage"]=="飞书订单" for e in sync.list_sync_issues()))
        self.api.cells[self.column("下单时间（北京）"),2]="2026-12-12 12:30:00"
        self.api.cells[self.column("采购成本（元）"),2]=16.78
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertFalse(any(e["stage"] in ("飞书订单","成本回读") for e in sync.list_sync_issues()))
        sync._issue("A","飞书订单","21","其他错误")
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertTrue(any(e["message"]=="其他错误" for e in sync.list_sync_issues()))

    def verified_receipt(self):
        import procurement as p
        from test_procurement import A
        self.purchase()
        self.api.token = "TESTTOKEN"
        with sync.database() as db:
            db.execute("INSERT INTO procurement_accounts VALUES(?,?,?,?,?,?,?)",
                       (0,p._seal(["k","secret","s"]),"buyer",p._seal([A]),"8",1,"v1"))
            db.execute("""UPDATE procurement_orders SET binding='buyer',destination=?,spec_id='red',
                          quantity=2,spec='颜色:红色',revision=3""",(p._seal(A),))
        self.assertFalse(sync.sync_feishu()["errors"])
        return dict(status="paid",orderId=self.number,offerId="112233",specId="red",quantity=2,
                    address=A,total="26.00",goods="20.00",freight="6.00")

    def test_paid_product_repair_verifies_and_backs_up_without_touching_manual_cost(self):
        import procurement as p
        import base64
        receipt=self.verified_receipt()
        old_url=[dict(type="url",link="https://detail.1688.com/offer/9900.html",text="原商品")]
        old_pic=dict(type="embed-image",fileToken="OriginalImage123")
        self.api.cells[self.column("采购链接"),2]=old_url
        self.api.cells[self.column("采购规格"),2]=old_pic
        self.api.cells[self.column("采购成本（元）"),2]=29
        self.api.cells[self.column("备注"),2]="人工备注"
        data=b"\x89PNG\r\n\x1a\nexample"
        with patch.object(p,"_client") as client,patch.object(sheets,"_get_bytes",return_value=data):
            client.return_value.detail.return_value=receipt
            result=sync.poll_costs()
            self.assertEqual(result["paid_items_updated"],1)
            self.assertEqual(result["review_count"],1)
            self.assertEqual(self.read("采购链接"),self.url)
            self.assertEqual(self.read("采购规格"),"颜色:红色 × 2")
            self.assertEqual(self.read("采购成本（元）"),29)
            self.assertEqual(self.read("备注"),"人工备注")
            self.assertEqual(self.read("采购单号"),self.number)
            saved,=(shared.DATA/"feishu-paid-originals").glob("*.protected")
            backup=json.loads(shared.reveal_text(saved.read_bytes()))
            self.assertEqual(backup['record']['cells'],dict(purchase_url=old_url,purchase_spec=old_pic))
            self.assertEqual(base64.b64decode(backup["images"]["OriginalImage123"]),data)
            self.assertEqual(sync.poll_costs()["review_count"],1)
            client.return_value.detail.assert_called_once_with(self.number)
            client.return_value.pay.assert_not_called()
            client.return_value.create.assert_not_called()

    def test_paid_item_repair_refuses_unverified_or_newly_edited_source(self):
        import procurement as p
        receipt=self.verified_receipt()
        wrong="人工蓝色"
        self.api.cells[self.column("采购规格"),2]=wrong
        with patch.object(p,"_client") as client:
            for fields in (dict(status="refunded"),dict(orderId="1000"),dict(specId="bad"),dict(quantity=1),
                           dict(total="29",goods="23"),dict(offerId="2345"),dict(status="closed")):
                client.return_value.detail.return_value=dict(receipt,**fields)
                with sync.database() as db:
                    db.execute("UPDATE procurement_orders SET sheet_dirty=1")
                self.assertEqual(sync.poll_costs()["review_count"],1)
                self.assertEqual(self.read("采购规格"),wrong)
            client.return_value.detail.return_value=receipt
            with sync.database() as db:
                db.execute("UPDATE procurement_orders SET sheet_dirty=1")
            with patch.object(sheets,"_backup_paid_fields",side_effect=OSError("private backup failed")):
                result=sync.poll_costs()
                self.assertTrue(result["sync_errors"])
                self.assertNotIn("private",str(result))
                self.assertEqual(self.read("采购规格"),wrong)
            def edit(*args):
                self.api.cells[self.column("采购规格"),2]="再次修改"
            with patch.object(sheets,"_backup_paid_fields",side_effect=edit):
                self.assertTrue(sync.poll_costs()["errors"])
                self.assertEqual(self.read("采购规格"),"再次修改")
            self.api.cells[self.column("采购单号"),2]="998877"
            self.assertTrue(sync.poll_costs()["errors"])
            self.assertEqual(self.read("采购规格"),"再次修改")
            self.api.cells[self.column("采购单号"),2]=self.number
            formula=dict(type="formula",text="=A2")
            self.api.cells[self.column("采购规格"),2]=formula
            self.assertTrue(sync.poll_costs()["errors"])
            self.assertEqual(self.read("采购规格"),formula)

    def test_lost_sheet_reply_does_not_duplicate_or_drop_paid_order(self):
        self.purchase()
        self.api.fail_write = True
        self.assertTrue(sync.sync_feishu()["errors"])
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertEqual(self.read("采购单号"), self.number)
        self.assertEqual(self.read("采购成本（元）"), 26)
        self.assertEqual(sync.list_orders()[0]["cost"], "26.00")

    def test_deleted_and_restored_sheet_row_receives_all_fields_again(self):
        self.purchase()
        self.assertFalse(sync.sync_feishu()["errors"])
        self.api.cells = {k:v for k,v in self.api.cells.items() if k[1] == 1}
        self.assertFalse(sync.sync_feishu()["errors"])
        self.assertEqual(self.read("采购单号"), self.number)
        self.assertEqual(self.read("采购成本（元）"), 26)
        self.assertIn("YT1", self.read("采购快递"))

    def test_other_tenant_cannot_export_purchase_details(self):
        self.purchase("paying", owner=10)
        sync.sync_feishu()
        self.assertNotIn(self.number, self.api.cells.values())
        self.assertNotIn(self.url, self.api.cells.values())
        self.assertNotIn("按规格购买", self.api.cells.values())

    def test_cost_edited_after_confirmation_is_reported_and_preserved(self):
        self.purchase()
        self.assertFalse(sync.sync_feishu()["errors"])
        self.api.cells[self.column("采购成本（元）"), 2] = 52
        self.assertTrue(sync.poll_costs()["errors"])
        self.assertEqual(self.read("采购成本（元）"), 52)
        self.assertEqual(sync.list_orders()[0]["cost"], "26.00")
        self.api.cells[self.column("采购成本（元）"), 2] = 26
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertFalse([r for r in sync.list_sync_issues() if r["stage"] == "1688采购回填"])

    def test_newer_update_during_sheet_write_is_not_discarded(self):
        self.assertFalse(sync.sync_feishu()["errors"])
        self.purchase()
        original = self.api.request
        def write_and_edit(path, method="GET", body=None):
            response = original(path, method, body)
            if path.endswith("/values_batch_update") and self.number in self.api.cells.values():
                with sync.database() as db:
                    db.execute("UPDATE procurement_orders SET revision=revision+1,note='新版',sheet_dirty=1")
            return response

        with patch.object(self.api, "request", side_effect=write_and_edit):
            self.assertFalse(sync.poll_costs()["errors"])
        with sync.database() as db:
            self.assertEqual(db.execute("SELECT sheet_dirty FROM procurement_orders").fetchone()[0], 1)
        self.assertFalse(sync.poll_costs()["errors"])
        self.assertEqual(self.read("备注"), "新版")

    def test_agent_old_book_monthly_legacy_aliases_and_hidden_buyer_data(self):
        with sync.database() as db:
            db.execute("UPDATE stores SET owner_agent_id=5, store_group='old'")
        shared.set_setting("feishu_old_url", "https://test.feishu.cn/sheets/OLD", agent_id=5)
        shared.set_setting("feishu_monthly", "1", agent_id=5)
        self.purchase(owner=5)
        self.api.cells.update({(i, 1):title for i, (_, title) in enumerate(sheets.FIELDS)})
        self.api.cells[14,1] = "1688订单号"
        self.api.cells[15,1] = "国内快递费"
        self.api.cells[16,5] = "没有表头的采购员私人列"
        self.api.cells[13,1] = "商品规格"
        original = self.api.request
        def monthly(path, method="GET", body=None):
            if path.endswith("/dimension_range"):
                self.assertEqual(body["dimension"]["majorDimension"], "COLUMNS")
                return {"data": {}}
            response = original(path, method, body)
            if path.endswith("/sheets/query"):
                response["data"]["sheets"][-1]["title"] = "2026-12"
            return response
        with patch.object(self.api, "request", side_effect=monthly):
            self.assertFalse(sync.sync_feishu(agent_id=5)["errors"])
            sheets.SheetClient.assert_called_with(agent_id=5)
        # The existing buyer-only value at row 5 forces the first order onto row 6.
        self.assertEqual(self.api.cells[self.column("1688订单号"), 6], self.number)
        self.assertEqual(self.api.cells[self.column("国内快递费"), 6], 6)
        self.assertEqual(self.api.cells[self.column("商品规格"), 6], "大号")
        self.assertEqual(self.api.cells[16,5], "没有表头的采购员私人列")
        self.assertGreaterEqual(self.column("备注"), 18)
