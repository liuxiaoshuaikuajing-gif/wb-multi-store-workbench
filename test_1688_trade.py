import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import aop1688 as ob


ORDER = "3333333333333333333"
OFFER = "123456789012"
SPEC = "8a" * 16
ADDRESS = dict(addressId=18, isDefault=True, provinceText="甲省", cityText="乙市", areaText="丙区",
               townText="", address="仓库 123", mobile="12345678900", phone="", fullName="收件人", postCode="000000")
ITEM = dict(productID=int(OFFER), quantity=2, specId=SPEC)
DEST = dict(contactPerson="收件人", province="甲省", city="乙市", area="丙区",
            address="仓库 123", mobile="12345678900")
BASE = dict(idOfStr=ORDER, id=3333333333333333500, status="waitbuyerpay", totalAmount=10.08, shippingFee=2)


class OfficialTradeTests(unittest.TestCase):
    """Fixture calls never leave this process, including failure cases."""

    def setUp(self):
        p = patch.object(ob, "_open")
        self.addCleanup(p.stop)
        self.transport = p.start()
        counter=patch.object(ob,"_count")
        counter.start()
        self.addCleanup(counter.stop)
        self.c = ob.Client(dict(official=["demo_key","private&param","test-token"],owner=0,source="simple"))

    def response(self,response,raw=False):
        doc=response if raw else {"result": response, "success":True}
        res=io.BytesIO(json.dumps(doc).encode())
        res.status=200
        self.transport.return_value=res

    def params(self):
        req=self.transport.call_args.args[0]
        loc=urlsplit(req.full_url)
        self.assertEqual((loc.scheme,loc.netloc,loc.query),("https","gw.open.1688.com",""))
        self.assertEqual(req.get_method(),"POST")
        for secret in ("private","test-token","12345678900"):
            self.assertNotIn(secret,req.full_url)
        args={k:v[0] for k,v in parse_qs(req.data.decode()).items()}
        self.assertEqual(args.pop("access_token"),"test-token")
        self.assertEqual(len(args.pop("_aop_signature")),40)
        args.pop("_aop_timestamp")
        for k in ("cargoParamList","addressParam","tradeWithholdPreparePayParam","orderId"):
            if k in args:args[k]=json.loads(args[k])
        return "/".join(loc.path.split("/")[4:6]),args

    def test_binding_and_address_normalization(self):
        self.response({"result": [dict(ADDRESS, isDefault="false")], "success": True})
        row, = self.c.addresses()
        self.assertEqual(row["id"], "18")
        self.assertIs(row["isDefault"], False)
        self.assertEqual(row["fullName"], ADDRESS["fullName"])
        self.assertEqual(self.params(),("com.alibaba.trade/alibaba.trade.receiveAddress.get",{}))
        self.response({"result": {"signedStatus": "false"}})
        self.assertIs(self.c.signed(), False)
        self.response({"signedStatus": True})
        self.assertIs(self.c.signed(), True)
        self.response({"result": {}})
        with self.assertRaises(ob.AopError):
            self.c.signed()

    def test_protocol_pay_agreements_are_explicit_and_unambiguous(self):
        agreement = {"payChannel": "example", "bindingStatus": False, "signedStatus": False,
                     "signUrl": "https://example.org/private"}
        self.response({"paymentAgreements": [agreement], "error": None})
        self.assertIs(self.c.signed(), False)
        self.response({"paymentAgreements": [dict(agreement, signedStatus=True)]})
        self.assertIs(self.c.signed(), False)
        self.response({"paymentAgreements": [dict(agreement, bindingStatus="true", signedStatus="true")]})
        self.assertIs(self.c.signed(), True)
        alipay = dict(agreement, payChannel="ALIPAY", bindingStatus=True)
        enabled = dict(alipay, signedStatus="true", bindingStatus="true")
        inactive = dict(agreement, payChannel="SHEGOU", signedStatus="false", bindingStatus="false")
        for channels in ([inactive, enabled], [enabled, inactive]):
            self.response({"paymentAgreements": channels})
            self.assertIs(self.c.signed(), True)
        self.response({"signedStatus": True, "bindingStatus": False})
        self.assertIs(self.c.signed(), False)
        self.response({"paymentAgreements": [agreement, alipay], "error": None})
        self.assertIs(self.c.signed(), False)
        for rows in ([], [agreement, dict(alipay, signedStatus=True)],
                     [enabled, enabled], [enabled, dict(inactive, bindingStatus=True)],
                     [enabled, dict(inactive, signedStatus=True)], [enabled, dict(enabled, payChannel="SHEGOU")],
                     [{"bindingStatus": True}], [dict(agreement, error="private")]):
            self.response({"paymentAgreements": rows})
            with self.assertRaises(ob.AopError) as caught:
                self.c.signed()
            self.assertNotIn("private", str(caught.exception))

    def test_saved_address_mobile_phone_and_post_map_to_trade_fields(self):
        source = dict(id=12345678901, fullName="收件人", address="测试仓库", isDefault=True,
                      addressCodeText="甲省 乙市 丙区", mobilePhone="13000001234", post="012345")
        self.response({"result":[source]})
        addr, = self.c.addresses()
        self.assertEqual((addr["mobile"],addr["postCode"]),("13000001234","012345"))
        self.assertEqual((addr["provinceText"],addr["cityText"],addr["areaText"]),("甲省","乙市","丙区"))
        self.response({"orderPreviewResuslt":[{"status":True,"sumPayment":2450,"sumCarriage":450,
            "sumPaymentNoCarriage":2000,"cargoList":[{"offerId":OFFER,"specId":SPEC,"amount":1}]}]})
        self.assertEqual(self.c.preview(OFFER,SPEC,1,addr),dict(goods="20.00",freight="4.50",total="24.50"))
        fields = self.params()[1]["addressParam"]
        self.assertEqual(fields["mobile"],source["mobilePhone"])
        self.assertEqual(fields["postCode"],source["post"])
        self.assertFalse({"id","isDefault","mobilePhone","post"} & fields.keys())
        self.response({"orderId": ORDER})
        self.c.create(OFFER,SPEC,1,addr)
        self.assertEqual(self.params()[1]["addressParam"],fields)
        self.assertNotIn(source["mobilePhone"],self.transport.call_args.args[0].full_url)

    def test_missing_or_masked_phone_prevents_preview_and_creation(self):
        for phone,reason in (("","收货电话"),("139****1234","脱敏"),("139＊＊＊＊1234","脱敏")):
            addr = dict(ADDRESS,mobile="",mobilePhone=phone)
            for fn in (self.c.preview,self.c.create):
                with self.assertRaisesRegex(ob.AopError,reason) as err:
                    fn(OFFER,SPEC,1,addr)
                self.assertNotIn("1234",str(err.exception))
        self.transport.assert_not_called()

    def test_address_text_and_duplicate_ids(self):
        self.response({"result": [dict(DEST, addressId=2, isDefault=1)]})
        self.assertEqual(self.c.addresses()[0]["provinceText"], "甲省")
        self.response({"result": [ADDRESS, dict(ADDRESS, address="其他")]})
        with self.assertRaises(ob.AopError):
            self.c.addresses()

    def test_readonly_gateway_wrappers_and_text_responses(self):
        for doc in (
            {"response":json.dumps({"success":True,"result":{"receiveAddresses":[ADDRESS]}})},
            {"response":{"data":{"result":{"receiveAddress":[ADDRESS]}}}},
            {"response":{"result":{"addressList":{"items":[ADDRESS]}}}},
            {"response":{"result":json.dumps([ADDRESS])}},
            {"response":{"0":ADDRESS}},
            {"response":{"result":{"tradeReceiveAddressList":[ADDRESS]}}},
            {"response":{"result":ADDRESS}},
        ):
            with self.subTest(doc=list(doc)):
                self.response(doc,raw=True)
                self.assertEqual(self.c.addresses()[0]["id"],"18")
                self.assertEqual(self.params()[0],ob._ADDRESS_GET)
        self.response({"response":json.dumps({"data":{"result":{"signedStatus":"false"}}})},raw=True)
        self.assertIs(self.c.signed(),False)

    def test_no_guessing_on_failed_or_mixed_addresses(self):
        for response in ({"success":False,"result":[ADDRESS]}, {"error_code":"4005","result":[ADDRESS]},
                         {"result":{"addressList":[ADDRESS],"receiveAddressList":[dict(ADDRESS,addressId=2)]}},
                         {"addressList":[{"id":12,"value":"private"}]}, {"result":{"key":"private"}},
                         {"result":{"data":{"errorCode":"INVALID_SESSION","result":[ADDRESS]}}}):
            self.response(response)
            with self.assertRaises(ob.AopError) as caught:
                self.c.addresses()
            self.assertNotIn("private",str(caught.exception))
            self.assertNotIn(ADDRESS["mobile"],str(caught.exception))
        self.response({"result":[]})
        self.assertEqual(self.c.addresses(),[])

    def test_nested_auth_rejection_is_not_an_empty_address_book(self):
        self.response({"result":json.dumps({"error_code":"4005","message":"private"})})
        with self.assertRaisesRegex(ob.AopError,"授权"):
            self.c.addresses()
        self.response({"result":{"addressList":[dict(ADDRESS, provinceText="",cityText="",areaText="",
                                               addressCodeText="中国-甲省-乙市-丙区")]}})
        self.assertEqual(self.c.addresses()[0]["cityText"],"乙市")

    def test_only_1688_offer_links_or_numeric_ids(self):
        for url in (OFFER, "https://detail.1688.com/offer/" + OFFER + ".html?a=b",
                    "https://m.1688.com/offer/" + OFFER + ".html", "https://m.1688.com/page/index.html?offerId=" + OFFER):
            self.assertEqual(ob.offer_id(url), OFFER)
        for url in ("", "0", "http://evil1688.com/offer/123.html",
                    "file://detail.1688.com/offer/123.html", "https://1688.com@evil.invalid/offer/123.html",
                    "https://detail.1688.com/offer/123.html?offerId=456"):
            with self.assertRaises(ob.AopError):
                ob.offer_id(url)
        self.transport.assert_not_called()

    def test_sku_id_is_not_a_spec_id(self):
        sku=dict(skuId=909,specId=SPEC,price=4.04,amountOnSale=0,attributes=[
            dict(attributeName="颜色",attributeValue="黑色",skuImageUrl="//cbu01.alicdn.com/item.png"),
            dict(attributeName="尺码",attributeValue="L")])
        item=dict(productID=OFFER,subject="测试品",skuInfos=[sku])
        self.response({"productInfo":item},raw=True)
        result=self.c.product(OFFER)
        self.assertEqual(self.params(),(ob.SIMPLE,{"productID":OFFER,"webSite":"1688"}))
        spec,=result["specs"]
        self.assertEqual((spec["stock"],spec["price"],spec["specId"]),(0,"4.04",SPEC))
        self.assertEqual(spec["image"],"https://cbu01.alicdn.com/item.png")
        self.assertIn("黑色",spec["spec"])
        self.assertIn("尺码",spec["spec"])
        del sku["specId"]
        self.response({"productInfo":item},raw=True)
        with self.assertRaises(ob.AopError):
            self.c.product(OFFER)

    def test_item_lookup_with_tracking_and_authorization_errors(self):
        url="https://detail.1688.com/offer/"+OFFER+".html?fromkv=cbuPcPlugin:example"
        skus=[dict(specId="spec%d"%i,skuId=100+i,spec="颜色%d"%i) for i in range(15)]
        self.response({"productInfo":dict(productID=OFFER,skuInfos=skus)},raw=True)
        self.assertEqual(15,len(self.c.product(url)["specs"]))
        self.assertEqual(self.params(),(ob.SIMPLE,{"productID":OFFER,"webSite":"1688"}))
        for action in (lambda:self.c.product(url), self.c.addresses):
            self.response({"error_code":"invalid_token","reason":"test-token private"},raw=True)
            with self.assertRaisesRegex(ob.AopError,"授权") as caught:
                action()
            self.assertNotIn("private",str(caught.exception))
            self.assertNotIn("test-token",str(caught.exception))
        self.assertEqual(self.transport.call_count,3)

    def test_global_item_shape(self):
        self.response({"result": {"productId": OFFER, "subject": "示例", "image": {"images": ["javascript:x"]},
                                  "skuInfos": [{"specId": SPEC, "attributes": [{"attributeName": "尺码", "attributeValue": "XL"}],
                                                "amountOnSale": 7, "price": "6.20"}]}})
        result = self.c.product(OFFER)
        self.assertEqual(result["image"], "")
        self.assertEqual(result["specs"][0]["stock"], 7)
        self.assertIn("XL", result["specs"][0]["spec"])

    def test_preview_fen_and_create_id_and_body(self):
        self.response({"orderPreviewResuslt": [{"status": True, "sumPayment": 1008, "sumCarriage": 200,
                                                 "sumPaymentNoCarriage": 808, "cargoList": [{"offerId": OFFER, "specId": SPEC}]}]})
        args = (OFFER, SPEC, 2, ADDRESS)
        self.assertEqual(self.c.preview(*args), {"total": "10.08", "goods": "8.08", "freight": "2.00"})
        method,body=self.params()
        self.assertEqual(method,ob.PREVIEW)
        self.assertEqual(body["flow"], "general")
        self.assertEqual(body["cargoParamList"], [{"specId": SPEC, "quantity": 2, "offerId": int(OFFER)}])
        self.assertEqual(body["addressParam"]["address"], ADDRESS["address"])
        self.assertNotIn("isDefault", body["addressParam"])
        self.response({"orderId": int(ORDER), "success": True, "orderList": []})
        self.assertEqual(self.c.create(*args), ORDER)
        self.assertEqual(self.params()[1], body)
        self.assertEqual(self.params()[0], "com.alibaba.trade/alibaba.trade.fastCreateOrder")

    def test_dropship_uses_same_flow_and_one_piece_on_preview_and_create(self):
        self.response({"productInfo":{"productID":OFFER,"minOrderQuantity":"2","skuInfos":[dict(specId=SPEC,spec="白色")]}})
        self.assertEqual(self.c.product(OFFER)["minOrder"],2)
        cargo = [dict(offerId=int(OFFER),specId=SPEC,quantity=1)]
        self.response({"orderPreviewResuslt":[dict(status=True,sumPayment=400,sumCarriage=190,cargoList=cargo)]})
        totals = self.c.preview(OFFER,SPEC,1,ADDRESS,flow="saleproxy")
        self.assertEqual(totals,dict(goods="2.10",freight="1.90",total="4.00"))
        payload = self.params()[1]
        self.assertEqual(payload["flow"],"saleproxy")
        self.assertEqual(payload["cargoParamList"],cargo)
        self.response(dict(orderId=ORDER))
        self.assertEqual(self.c.create(OFFER,SPEC,1,ADDRESS,flow="saleproxy"),ORDER)
        self.assertEqual(self.params()[1],payload)
        self.transport.reset_mock()
        for mode in ("auto","unexpected",None):
            with self.assertRaises(ob.AopError):
                self.c.create(OFFER,SPEC,1,ADDRESS,flow=mode)
        self.transport.assert_not_called()
        self.response(dict(flow="general",sumPayment=400,sumCarriage=190))
        with self.assertRaisesRegex(ob.AopError,"方式"):
            self.c.preview(OFFER,SPEC,1,ADDRESS,flow="saleproxy")

    def test_only_explicit_preview_minimum_rejections_are_classified(self):
        minimum = "该订单中部分货品的订购数量小于最小起批量。[hidden-id]"
        for obj in (dict(success=False,message=minimum),
                    dict(result=dict(orderPreviewResuslt=[dict(status=False,errorMsg=minimum)])),
                    dict(errorCode="MIN_ORDER_QUANTITY",errorMsg="hidden-id")):
            self.response(obj)
            with self.assertRaises(ob.MinimumOrderError) as ctx:
                self.c.preview(OFFER,SPEC,1,ADDRESS)
            self.assertNotIn("hidden-id",str(ctx.exception))
        for obj in (dict(success=False,message="库存不足"),dict(error_code="4008",reason=minimum),
                    dict(error_code="4005",reason=minimum),dict(success=False,title=minimum),dict(cache="1",message=minimum)):
            self.response(obj,raw=True)
            with self.assertRaises(ob.AopError) as ctx:
                self.c.preview(OFFER,SPEC,1,ADDRESS)
            self.assertNotIsInstance(ctx.exception,ob.MinimumOrderError)
        self.response(dict(success=False,message=minimum))
        with self.assertRaises(ob.AopError) as ctx:
            self.c.create(OFFER,SPEC,1,ADDRESS)
        self.assertNotIsInstance(ctx.exception,ob.MinimumOrderError)

    def test_unknown_freight_and_invalid_amounts_stop_checkout(self):
        args = (OFFER, SPEC, 2, ADDRESS)
        self.response({"sumPayment": 1008, "sumCarriage": 0})
        self.assertEqual(self.c.preview(*args)["freight"], "0.00")
        for part in ({}, {"sumCarriage": None}, {"sumCarriage": 1009}, {"sumCarriage": -1},
                     {"sumCarriage": 0, "status": False}, {"sumCarriage": 0, "sumPaymentNoCarriage": 123},
                     {"sumCarriage": 0, "currency": "USD"}, {"sumCarriage": 1.6},
                     {"sumCarriage": 0, "cargoList": [{"offerId": "123", "specId": SPEC}]}):
            self.response({"orderPreviewResuslt": [dict(sumPayment=1008, **part)]})
            with self.assertRaises(ob.AopError):
                self.c.preview(*args)
        for response in ({"success": False, "orderId": ORDER},
                         {"orderId": ORDER, "orderList": [{"orderId": ORDER}, {"orderId": "33"}]},
                         {"success": True}, {"orderId": 3.3e18}):
            self.response(response)
            with self.assertRaises(ob.AopError):
                self.c.create(*args)

    def test_multiple_specs_share_offer_shipment_and_one_order(self):
        lines = [dict(specId=SPEC, quantity=2), dict(specId="sku-B", quantity=3)]
        cargo = [dict(x, offerId=int(OFFER)) for x in lines]
        args = OFFER, lines, ADDRESS
        amounts = dict(sumPayment=1008, sumPaymentNoCarriage=808, sumCarriage=200)
        self.response(dict(amounts, cargoList=[dict(cargo[1], quantity="3.0"),
                                             dict(specId=SPEC, offerId=OFFER, amount=4.04)]))
        self.assertEqual(self.c.preview_lines(*args), dict(total="10.08", goods="8.08", freight="2.00"))
        self.assertEqual(self.params()[1]["cargoParamList"], cargo)
        self.response(dict(orderList=[dict(orderId=ORDER)]))
        self.assertEqual(self.c.create_lines(*args), ORDER)
        self.assertEqual(self.params()[1]["cargoParamList"], cargo)
        self.assertEqual(self.transport.call_count, 2)
        for bad in (None, cargo[:1], cargo+[cargo[0]], [cargo[0], cargo[0]],
                    [cargo[0],dict(cargo[1], offerId="999")], [cargo[0],dict(cargo[1],quantity=2)]):
            self.response(dict(amounts, cargoList=bad))
            with self.assertRaises(ob.AopError):
                self.c.preview_lines(*args)
        for split in (dict(orderList=[ORDER, "7777"]),
                      dict(orderId=ORDER, orderList=[], orderIdList=[ORDER, "7777"]),
                      dict(orderList=[ORDER], orderIdList=["7777"])):
            self.response(split)
            with self.assertRaises(ob.AopError):
                self.c.create_lines(*args)
        self.transport.reset_mock()
        for bad in ([], lines * 2, [dict(lines[0], quantity=True)], [dict(lines[0], offerId="123")]):
            with self.assertRaises(ob.AopError):
                self.c.create_lines(OFFER, bad, ADDRESS)
        self.transport.assert_not_called()

    def test_multiple_receipt_items_and_partial_refunds(self):
        other = dict(ITEM, specId="sku-B", quantity="3.0")
        def read(base, items):
            self.response(dict(baseInfo=base, productItems=items, nativeLogistics=DEST))
            return self.c.detail(ORDER)
        receipt = read(BASE, [other, ITEM])
        self.assertEqual(receipt["quantity"], 5)
        self.assertEqual(receipt["lines"], [dict(specId="sku-B",quantity=3), dict(specId=SPEC,quantity=2)])
        self.assertEqual(receipt["status"], "unpaid")
        for bad in (dict(productID=999), dict(quantity="2.5"), dict(specId=""), dict(specId=SPEC)):
            with self.assertRaises(ob.AopError):
                read(BASE, [ITEM, dict(other, **bad)])
        self.assertEqual(read(BASE, [ITEM,dict(other,status="cancel")])["status"], "unknown")
        closed = dict(BASE,status="closed",refundStatus="refundsuccess",refund="10.08")
        items = [dict(v,status="closed",refundStatus="REFUND_SUCCESS") for v in (ITEM,other)]
        self.assertTrue(read(closed,items)["fullRefund"])
        self.assertFalse(read(closed,[items[0],other])["fullRefund"])
        self.assertFalse(read(dict(closed,refund="8.08"),items)["fullRefund"])

    def test_detail_yuan_string_id_and_tracking(self):
        package = {"logisticsCompanyName": "快递", "logisticsBillNo": "AB001"}
        self.response({"result": {"baseInfo": BASE, "productItems": [ITEM],
                                  "nativeLogistics": dict(DEST, logisticsItems=[package])}})
        detail = self.c.detail(ORDER)
        self.assertEqual(detail["orderId"], ORDER)
        self.assertEqual(detail["status"], "unpaid")
        self.assertEqual((detail["total"], detail["freight"], detail["goods"]), ("10.08", "2.00", "8.08"))
        self.assertEqual((detail["offerId"], detail["specId"], detail["quantity"]), (OFFER, SPEC, 2))
        self.assertEqual(detail["address"]["fullName"], DEST["contactPerson"])
        self.assertEqual(detail["tracking"], [{"company": "快递", "number": "AB001"}])
        self.assertEqual(self.params()[1], {"orderId": int(ORDER), "webSite": "1688"})
        self.response({"result": [package, package, dict(package, logisticsBillNo="AB002")]})
        self.assertEqual([p["number"] for p in self.c.logistics(ORDER)], ["AB001", "AB002"])
        self.assertEqual(self.params()[0], "com.alibaba.logistics/alibaba.trade.getLogisticsInfos.buyerView")

    def test_tracking_nested_company_masked_and_mismatched_receipts(self):
        row = dict(orderId=ORDER,waybillNo="0001111",company={"name":"顺丰"})
        self.response({"result":{"logisticsOrders":[dict(row,company={}),row,dict(row,company={}),
                                                   dict(row,waybillNo="123＊＊4")]}})
        self.assertEqual(self.c.logistics(ORDER),[dict(number="0001111",company="顺丰")])
        self.response({"result":[dict(row,orderId="12345")]})
        with self.assertRaises(ob.AopError):
            self.c.logistics(ORDER)

    def test_shipment_time_uses_dispatch_per_parcel_in_beijing_time(self):
        self.response({"result":[dict(waybillNo="A",gmtSystemSend="20261220235959000+0800"),
                                 dict(waybillNo="B",gmtSystemSend="2026-12-20T16:00:00Z"),
                                 dict(waybillNo="C",gmtCreate="2026-12-21 09:00:00"),
                                 dict(waybillNo="D",status="CANCEL")]})
        a,b,c = self.c.logistics(ORDER)
        self.assertEqual(a["shippedAt"],"2026-12-20 23:59:59")
        self.assertEqual(b["shippedAt"],"2026-12-21 00:00:00")
        self.assertNotIn("shippedAt",c)
        self.response(dict(baseInfo=BASE,productItems=[ITEM],nativeLogistics=dict(DEST,
                           logisticsItems=[dict(logisticsBillNo="A",deliveredTime="20261221003000000+0800")])))
        self.assertEqual(self.c.detail(ORDER)["tracking"][0]["shippedAt"],"2026-12-21 00:30:00")

    def test_order_status_and_inconsistent_responses(self):
        for status, expected in (("waitsellersend", "paid"), ("waitbuyerreceive", "shipped"),
                                 ("unrecognized", "unknown"), ("cancel", "closed"), ("success", "finished")):
            self.response({"baseInfo": dict(BASE, status=status), "productItems": [ITEM], "nativeLogistics": DEST})
            self.assertEqual(self.c.detail(ORDER)["status"], expected)
        for base, items in ((dict(BASE, idOfStr="456"), [ITEM]), (BASE, [ITEM, ITEM]), (BASE, []),
                            (dict(BASE, shippingFee=None), [ITEM]), (dict(BASE, totalAmount=8.123), [ITEM]),
                            (dict(BASE, currency="USD"), [ITEM])):
            self.response({"baseInfo": base, "productItems": items, "nativeLogistics": DEST})
            with self.assertRaises(ob.AopError):
                self.c.detail(ORDER)

    def test_partial_payment_or_refund_is_not_full_payment(self):
        for patch, expected in (({"payTime": "2026-10-01"}, "unknown"),
                                ({"status": "waitsellersend", "tradeType": "8"}, "unknown"),
                                ({"refundStatus": "refundsuccess"}, "refunded"),
                                ({"refundStatus": "waitselleragree"}, "unknown")):
            self.response({"baseInfo": dict(BASE, **patch), "productItems": [ITEM], "nativeLogistics": DEST})
            self.assertEqual(self.c.detail(ORDER)["status"], expected)
        self.response({"baseInfo": BASE, "productItems": [dict(ITEM, status="cancel")], "nativeLogistics": DEST})
        self.assertEqual(self.c.detail(ORDER)["status"], "unknown")

    def test_repurchase_needs_closed_order_and_unambiguous_full_refund_including_freight(self):
        base = dict(BASE, status="cancel", refundStatus="refundsuccess", refund="10.08", refundPayment=1008)
        item = dict(ITEM, status="cancel", refundStatus="REFUND_SUCCESS", refund=8.08)
        for change, product, ok in (
            ({}, {}, True), ({"refundPayment":None}, {}, True),
            ({"refund":8.08,"refundPayment":808}, {}, False), ({"refundPayment":808}, {}, False),
            ({"refund":None}, {}, False), ({"refund":"bad"}, {}, False),
            ({"status":"waitsellersend"}, {}, False), ({"refundStatus":"waitselleragree"}, {}, False),
            ({}, {"status":"waitbuyerreceive"}, False), ({}, {"refundStatus":"WAIT_SELLER_AGREE"}, False),
        ):
            with self.subTest(change=change, product=product):
                self.response({"baseInfo": dict(base, **change), "productItems": [dict(item, **product)],
                               "nativeLogistics": DEST})
                self.assertIs(self.c.detail(ORDER)["fullRefund"], ok)

    def test_closed_zero_payment_requires_consistent_payment_steps_and_no_shipping(self):
        step = dict(payStatus=8,paidFee=0,paidPostFee=0,logisticsStatus=1,payFee=74)
        term = dict(payStatus="8",payStatusDesc="未付款",payTime="20261010120100000+0800")
        base = dict(BASE,status="cancel",closeReason="repeatOrders",newStepOrderList=[step],
                    refund=0,refundPayment=0,payChannelList=[],stepPayAll=False,totalAmount=74,shippingFee=6)
        item = dict(ITEM,status="cancel",logisticsStatus=1,refund=0)
        def detail(**overrides):
            data=dict(baseInfo=base,productItems=[item],tradeTerms=[term],nativeLogistics=DEST)
            self.response(dict(data,**overrides))
            return self.c.detail(ORDER)
        self.assertTrue(detail()["closedUnpaid"])
        self.assertTrue(detail()["duplicateClose"])
        for change in (dict(payTime="paid"),dict(payChannelList=["alipay"]),dict(refund=1),
                       dict(newStepOrderList=[]), dict(newStepOrderList=None),
                       dict(newStepOrderList=[step,dict(step,payStatus=2)]),
                       dict(newStepOrderList=[dict(step,paidPostFee="1.00")]),
                       dict(newStepOrderList=[dict(step,paidFee=None)]),
                       dict(newStepOrderList=[dict(step,paidFee=1)]),
                       dict(newStepOrderList=[dict(step,payStatus=9)]),
                       dict(newStepOrderList=[dict(step,payStatus=4)]),
                       dict(stepPayAll=True),dict(refundStatus="refundsuccess")):
            with self.subTest(change=change):
                self.assertFalse(detail(baseInfo=dict(base,**change))["closedUnpaid"])
        for change in (dict(tradeTerms=[dict(term,payStatus="9")]),dict(orderBizInfo={"creditOrder":True}),
                       dict(productItems=[dict(item,logisticsStatus=2)]),
                       dict(productItems=[item,dict(item,specId="other",status="waitsellersend")]),
                       dict(nativeLogistics=dict(DEST,logisticsItems=[dict(logisticsBillNo="SF1")]))):
            self.assertFalse(detail(**change)["closedUnpaid"])

    def test_no_create_request_for_masked_destination(self):
        with self.assertRaises(ob.AopError):
            self.c.create(OFFER, SPEC, 2, dict(ADDRESS, mobile="135****1111"))
        self.transport.assert_not_called()

    def test_negative_result_cannot_authorize(self):
        self.response({"signedStatus": True, "result": False})
        with self.assertRaises(ob.AopError):
            self.c.signed()

    def test_pay_is_one_request_only_sanitized_failure(self):
        self.response({"success": True})
        self.c.pay(ORDER)
        method,fields=self.params()
        self.assertEqual(method,ob.PAY)
        self.assertEqual(fields, {"tradeWithholdPreparePayParam": {"orderId": ORDER}})
        self.transport.reset_mock()
        self.transport.side_effect = TimeoutError("secret test-token 12345678900")
        with self.assertRaises(ob.AopError) as caught:
            self.c.pay(ORDER)
        self.assertNotIn("test-token", str(caught.exception))
        self.transport.assert_called_once()

    def test_error_codes_no_raw_gateway_message(self):
        for response in ({"success": 0, "error_code": "4005", "reason": "test-token"},
                         {"response": {"success": False, "errorMsg": "test-token", "signedStatus": True}},
                         {"response": {"signedStatus": True}, "cache": 1}):
            self.response(response, raw=True)
            with self.assertRaises(ob.AopError) as caught:
                self.c.signed()
            self.assertNotIn("test-token", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
