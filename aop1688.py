"""1688 买家官方接口。金额按人民币元返回，订单号保留字符串，建单和付款只发一次。"""
import hashlib
import hmac
import json
import re
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import shared

SCHEMA = """
CREATE TABLE IF NOT EXISTS procurement_aop_accounts(
 owner INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, app_key TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('simple','cross')));
CREATE TABLE IF NOT EXISTS procurement_aop_usage(
 owner INTEGER NOT NULL, app_key TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
 calls INTEGER NOT NULL, PRIMARY KEY(owner,app_key,day,kind));
"""


class AopError(ValueError):
    pass


class MinimumOrderError(AopError):
    """Explicit minimum quantity/amount rejection from a read-only order preview."""


ORDER_FLOWS = ("general", "saleproxy")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_TRADE = "com.alibaba.trade/"
_ADDRESS_GET = _TRADE + "alibaba.trade.receiveAddress.get"
_SIGN_GET = _TRADE + "alibaba.trade.pay.protocolPay.isopen"
_MAX_RESPONSE = 4 * 1024 * 1024


SIMPLE = "com.alibaba.product/alibaba.product.simple.get"
CROSS = "com.alibaba.fenxiao.crossborder/product.search.queryProductDetail"
PREVIEW = _TRADE+"alibaba.createOrder.preview"
CREATE = _TRADE+"alibaba.trade.fastCreateOrder"
DETAIL = _TRADE+"alibaba.trade.get.buyerView"
PAY = _TRADE+"alibaba.trade.pay.protocolPay.preparePay"
LOGISTICS = "com.alibaba.logistics/alibaba.trade.getLogisticsInfos.buyerView"
LABELS = {SIMPLE:"商品规格", CROSS:"跨境商详", _ADDRESS_GET:"收货地址", _SIGN_GET:"免密签约",
          PREVIEW:"核价", CREATE:"创建订单", DETAIL:"采购单详情", PAY:"免密付款", LOGISTICS:"物流"}
BJ = timezone(timedelta(hours=8))
_open = build_opener(_NoRedirect()).open


class ProductUnavailable(AopError):
    """The authorized catalog did not return usable product data."""


_ADDR = {
    "fullName": ("fullName", "contactPerson", "toFullName"),
    # receiveAddress.get uses mobilePhone/post. Both trade methods expect mobile/postCode.
    "mobile": ("mobile", "mobilePhone", "toMobile"), "phone": ("phone", "telephone", "toPhone"),
    "provinceText": ("provinceText", "province"), "cityText": ("cityText", "city"),
    "areaText": ("areaText", "area", "district"), "townText": ("townText", "town"),
    "address": ("address", "streetAddress"), "postCode": ("postCode", "post", "zip"),
}


def _pick(data, *keys):
    for key in keys:
        if isinstance(data, dict) and data.get(key) not in ("", None):
            return data[key]
    return None


def _text(value):
    return str(value).strip() if type(value) in (str, int, Decimal) else ""


def _number(value, field):
    value = _text(value)
    if not re.fullmatch(r"[1-9][0-9]{0,24}", value):
        raise AopError("1688 未提供有效的" + field)
    return value


def _list(data):
    return data if isinstance(data, list) else []


def _bool(value):
    token = str(value).strip().lower()
    if token in ("true", "1"):
        return True
    if token in ("false", "0"):
        return False
    raise AopError("1688 状态不明确，请核对授权或订单状态。")


def offer_id(url):
    """只解析 1688 商品 ID，用户输入的链接不会被服务器访问。"""
    raw = _text(url)
    if not re.fullmatch(r"[1-9][0-9]{0,24}", raw):
        try:
            u = urlsplit(raw)
            if (u.scheme in ("http", "https") and not u.username and not u.password
                    and u.port in (None, 80, 443) and re.fullmatch(r"(?:[a-z0-9-]+\.)*1688\.com", u.hostname or "")):
                ids = set(re.findall(r"/offer/([0-9]+)(?:\.html)?/?$", u.path))
                qs = parse_qs(u.query, max_num_fields=100)
                for key in ("offerId", "offer_id", "offerid"):
                    ids.update(qs.get(key, []))
                if len(ids) == 1:
                    return _number(ids.pop(), "商品编号")
        except ValueError:
            pass
        raise AopError("请粘贴含商品编号的 1688 商品详情链接或填写商品编号。")
    return raw


def _preview_rejection(data):
    # Inspect only error fields. Product titles, request echoes and addresses are not
    # eligibility signals and must never be shown in the error message.
    reason = " ".join(_text(data.get(k))[:500] for k in (
        "errorCode", "errorMsg", "errorMessage", "errCode", "errMsg", "error", "reason",
        "message", "msg", "subMsg", "subCode", "statusMsg", "sub_msg", "sub_code", "code"))
    if re.search(r"起批|起购|起订|起定量|混批条件|混批要求|最[小少](?:购买|订购|下单|采购)(?:数量|金额|量|\d)|"
                 r"至少(?:购买|订购|采购)\s*\d|minimum[\s_.-]*(?:order|purchase|quantity)|"
                 r"(?:min|begin)[\s_.-]*(?:order|buy|purchase)?[\s_.-]*(?:amount|quantity|qty|count)|"
                 r"\bmoq\b", reason, re.I):
        raise MinimumOrderError("1688 提示未达到起批量或起批金额。")
    if re.search(r"代发|代销|分销|saleproxy|consign", reason, re.I):
        raise AopError("1688 未通过代发校验，请核对该规格是否支持代发及当前买家的分销资格。")
    raise AopError("1688 核价未通过，请核对规格、库存、收货地区和下单方式。")


def _check(data, *, preview=False):
    if not isinstance(data, dict):
        return
    if _text(data.get("error_code")) not in ("", "0", "0000"):
        if preview:
            _preview_rejection(data)
        raise AopError("1688 接口返回错误，请核对授权和请求参数。")
    if (("success" in data and not _bool(data["success"])) or data.get("result") is False
            or data.get("errorCode") not in (None, "", "0", "0000", 0)
            or data.get("error") not in (None, "", "0", 0, False, [])):
        if preview:
            _preview_rejection(data)
        raise AopError("1688 未确认成功，请核对授权、商品规格、起批量和收货地址。")


_WRAPPERS = {"response", "result", "data"}
_ADDRESS_FIELDS = {
    "addresslist", "receiveaddresslist", "addresses", "receiveaddresses", "receiveaddress",
    "tradereceiveaddresslist", "addrs", "addressinfos", "receiveaddressinfos",
    "receiveraddresslist", "receiveraddresses", "receiveaddressitems", "receiveaddressmodels",
    "receiveaddressinfolist", "addressinfolist", "list", "items", "rows", "records",
    "alibabatradereceiveaddressgetresponse", "alibabatradereceiveaddressgetresult",
}


def _is_address(row):
    return (isinstance(row, dict) and _pick(row, "addressId", "id", "addressID") is not None
            and bool(_text(_pick(row, *_ADDR["address"])))
            and bool(_text(_pick(row, *_ADDR["fullName"]))))


def _profile(data, addresses):
    """Decode only the two buyer configuration queries. Never infer a payment result."""
    path = []
    for _ in range(10):
        if isinstance(data, str) and data.lstrip().startswith(("{", "[")):
            try:
                data = json.loads(data, parse_float=Decimal)
            except (ValueError, RecursionError):
                break
        if isinstance(data, list):
            if addresses and all(_is_address(row) for row in data):
                for row in data:
                    _check(row)
                return data
            if len(data) == 1 and isinstance(data[0],dict):
                data = data[0]
                path.append("list")
                continue
            break
        if not isinstance(data, dict):
            break
        if str(data.get("cache", "")).lower() in ("1", "true", "yes"):
            raise AopError("1688 返回缓存结果，请重新拉取买家授权信息。")
        code = _text(_pick(data, "error_code", "errorCode", "code")).upper()
        if code in ("4005","INVALID_SESSION","INVALID_ACCESS_TOKEN","INVALID_TOKEN",
                    "SESSION_EXPIRED","ACCESS_TOKEN_EXPIRED","UNAUTHORIZED","401"):
            raise AopError("1688 授权校验失败，请核对买家账号的 AccessToken。")
        if code in ("403","PERMISSION_DENIED","INSUFFICIENT_PERMISSIONS","FORBIDDEN"):
            raise AopError("1688 未允许本次读取，请核对买家账号授权和接口权限。")
        _check(data)
        if code and code not in ("0","0000","200","SUCCESS","OK"):
            raise AopError("1688 买家信息查询未成功，请核对接口权限及授权状态。")
        if not addresses and "paymentAgreements" in data:
            agreements = _list(data["paymentAgreements"])
            if not agreements or "signedStatus" in data or not all(isinstance(row, dict) for row in agreements):
                raise AopError("无法确认 1688 免密支付协议，请核对签约状态。")
            channels = []
            for row in agreements:
                _check(row)
                signed = _bool(row.get("signedStatus"))
                bound = _bool(row.get("bindingStatus"))
                channels.append((_text(row.get("payChannel")).upper(), bound, signed))
            ready = any(bound and signed for _, bound, signed in channels)
            # preparePay cannot select a channel. Accept the known inactive
            # SHEGOU entry only alongside a single active Alipay agreement.
            if len(channels) > 1 and ready and sorted(channels) != [
                    ("ALIPAY", True, True), ("SHEGOU", False, False)]:
                raise AopError("1688 返回多个支付渠道，无法确认本次付款使用的免密协议。")
            return {"signedStatus": ready}
        if not addresses and "signedStatus" in data:
            if "bindingStatus" in data and not _bool(data["bindingStatus"]):
                return {"signedStatus": False}
            return data
        if addresses and _is_address(data):
            return [data]
        if addresses and data and all(str(k).isdigit() and _is_address(v) for k,v in data.items()):
            data = list(data.values())
            path.append("map")
            continue
        # Accept only designated containers. Do not search echo/request metadata for account data.
        choices = []
        for k, v in data.items():
            name = k.replace("_","").lower()
            if name in _WRAPPERS or (addresses and name in _ADDRESS_FIELDS):
                if isinstance(v,(dict,list,str)) and v != "":
                    choices.append((name,v))
            elif (addresses and path and "address" in name and isinstance(v,list)
                  and v and all(_is_address(row) for row in v)):
                choices.append(("address-items",v))
        if len(choices)!=1:
            if len(choices)>1:
                raise AopError("1688 买家接口返回多组数据，无法确认唯一结果。")
            break
        field,data = choices[0]
        path.append(field)
    # A safe diagnostic contains only known wrapper names, never personal data or provider text.
    kind = "地址簿" if addresses else "免密签约"
    tag = ".".join(path) or "root"
    if isinstance(data,dict):
        known = ("success","response","result","data","message","errorMsg","addressId","id",
                 "address","fullName","addressCodeText","signedStatus")
        tag += " " + ",".join(k for k in known if k in data)
    raise AopError("1688 {}返回格式未识别（{} / {}），请反馈此提示，无需发送密钥。".format(
        kind, tag, type(data).__name__))


def _address(data):
    addr = {key: _text(_pick(data, *names)) for key, names in _ADDR.items()}
    if not addr["provinceText"] and not addr["cityText"]:
        parts = re.split(r"[\s,，/>|\-]+", _text(_pick(data, "addressCodeText")))
        if parts and parts[0] in ("中国", "中国大陆", "中国(大陆)", "中国（大陆）", "CN", "CHINA"):
            parts.pop(0)
        if 2 <= len(parts) <= 4:
            addr.update(zip(("provinceText", "cityText", "areaText", "townText"), parts))
    return addr


def _check_address(addr):
    if any(re.search(r"[*＊●•]", _text(addr.get(key))) for key in _ADDR):
        raise AopError("1688 返回的收货信息已脱敏，无法安全下单。请核对买家授权并重新拉取地址。")
    if not (_text(addr.get("mobile")) or _text(addr.get("phone"))):
        raise AopError("1688 未返回收货电话，请核对手机号或固定电话后，在「1688 采购设置」重新拉取地址。")
    if not all(_text(addr.get(key)) for key in ("fullName", "provinceText", "cityText", "address")):
        raise AopError("1688 未返回完整收件人、省市或详细地址，请核对后在「1688 采购设置」重新拉取地址。")


def _cargo(offer, lines, address, flow="general"):
    if flow not in ORDER_FLOWS:
        raise AopError("1688 下单方式无效。")
    destination = _address(address)
    _check_address(destination)
    oid = int(_number(offer, "商品编号"))
    if not isinstance(lines, list) or not lines:
        raise AopError("请确认 1688 商品规格和采购数量。")
    cargo, seen = [], set()
    for line in lines:
        spec, count = _text(_pick(line, "specId")), _pick(line, "quantity")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", spec) or spec in seen or
                type(count) is not int or not 1 <= count <= 9999 or
                _text(_pick(line, "offerId")) not in ("", str(oid))):
            raise AopError("请核对同一商品的规格编号和数量，不可重复选择规格。")
        seen.add(spec)
        cargo.append({"specId": spec, "quantity": count, "offerId": oid})
    return {"flow": flow, "addressParam": destination, "cargoParamList": cargo}


def _units(value):
    units = _text(value)
    if not re.fullmatch(r"[1-9][0-9]{0,11}(?:\.0+)?", units):
        raise AopError("1688 未返回有效商品数量。")
    return int(Decimal(units))


def _check_preview(row, cargo):
    # The preview can omit quantities. "amount" is money, not a count.
    if "cargoList" not in row and len(cargo) == 1:
        return
    expected = {item["specId"]: item for item in cargo}
    for line in _list(row.get("cargoList")):
        item = expected.pop(_text(_pick(line, "specId", "specID")), None)
        if (not item or _text(_pick(line, "offerId")) != str(item["offerId"]) or
                ("quantity" in line and _units(line["quantity"]) != item["quantity"])):
            raise AopError("1688 预览商品、规格或数量不一致。")
    if expected:
        raise AopError("1688 未返回完整的采购规格，请核对商品库存和起批量。")


def _money(value, fen):
    text = _text(value)
    if not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,8})?", text):
        raise AopError("1688 未明确返回人民币金额或国内运费，无法确认采购。")
    amount = Decimal(text) / (100 if fen else 1)
    if amount != amount.quantize(Decimal("0.01")):
        raise AopError("1688 金额精度异常，已停止采购。")
    return amount


def _amounts(row, preview=False):
    if _text(row.get("currency")).upper() not in ("", "CNY", "RMB", "人民币", "156"):
        raise AopError("仅支持人民币采购。")
    # createOrder.preview is in fen. get.buyerView.baseInfo is in yuan.
    total = _money(row.get("sumPayment" if preview else "totalAmount"), preview)
    freight = _money(row.get("sumCarriage" if preview else "shippingFee"), preview)
    goods = total - freight
    if (total <= 0 or goods < 0 or
            (preview and row.get("sumPaymentNoCarriage") is not None
             and goods != _money(row["sumPaymentNoCarriage"], True))):
        raise AopError("1688 货款、运费与总额不一致，已停止采购。")
    return {"total": format(total, ".2f"), "goods": format(goods, ".2f"), "freight": format(freight, ".2f")}


def _image(value):
    if isinstance(value, dict):
        value = _pick(value, "images", "url", "imageUrl")
    if isinstance(value, list):
        value = value[0] if value else ""
    url = _text(value)
    if url.startswith("//"):
        url = "https:" + url
    if re.fullmatch(r"https?://(?:[\w-]+\.)+(?:alicdn|1688|alibaba)\.com/[^\s<>\"']+", url, re.I):
        return re.sub(r"^http:", "https:", url, flags=re.I)
    return ""


def _spec_label(sku):
    parts = []
    for s in _text(sku.get("properties_name")).split(";"):
        if s:
            parts.append(re.sub(r"^\d+:\d+:", "", s))
    if not parts:
        for attr in _list(_pick(sku, "attributes", "skuAttributes")):
            key = _text(_pick(attr, "attributeName", "name"))
            val = _text(_pick(attr, "attributeValue", "value", "valueName"))
            if val:
                parts.append(key + " " + val if key else val)
    return (" / ".join(parts) or _text(_pick(sku, "spec", "skuName", "specName")))[:500]


def _specs(item):
    rows = _pick(item, "skus", "skuInfos", "skuInfoList")
    if isinstance(rows, dict):
        rows = rows.get("sku")
    images = _list(_pick(item.get("prop_imgs"), "prop_img"))
    pics = {_text(_pick(i, "properties")): _image(_pick(i, "url")) for i in images}
    result = {}
    for sku in _list(rows):
        spec = _text(_pick(sku, "specId", "spec_id", "specID"))
        # skuId/sku_id and specId are not interchangeable on 1688.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", spec):
            continue
        if spec in result:
            raise AopError("1688 返回重复规格编号，无法安全选购。")
        stock = _text(_pick(sku, "quantity", "amountOnSale", "stock"))
        image = _image(_pick(sku, "image", "skuImageUrl", "pic_url"))
        if not image:
            image = next((pics[p] for p in _text(sku.get("properties")).split(";") if p in pics), "")
        if not image:
            image = next((_image(_pick(a, "skuImageUrl")) for a in _list(sku.get("attributes"))
                          if _pick(a, "skuImageUrl")), "")
        price = _text(_pick(sku, "price", "priceInCny", "consignPrice"))
        result[spec] = {"specId": spec, "spec": _spec_label(sku) or "规格 " + spec,
                        "stock": int(stock) if re.fullmatch(r"\d{1,12}", stock) else None,
                        "price": price, "image": image}
    if not result:
        raise AopError("1688 未返回可下单的规格编号，请核对链接及商品授权。")
    return list(result.values())


def _single(items):
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise AopError("1688 未返回唯一订单或商品明细，请在 1688 核对。")
    return items[0]


def _shipped_at(value):
    """Only supplier dispatch times, never creation, payment or query timestamps."""
    raw = _text(value)
    bj = timezone(timedelta(hours=8))
    try:
        if re.fullmatch(r"\d{10}|\d{13}", raw):
            stamp = datetime.fromtimestamp(int(raw) / (1000 if len(raw) == 13 else 1), bj)
        elif re.fullmatch(r"\d{14}(?:\d{3})?(?:[+-]\d{4})?", raw):
            fmt = "%Y%m%d%H%M%S" + ("%f" if len(raw) in (17,22) else "")
            stamp = datetime.strptime(raw, fmt + ("%z" if len(raw) in (19,22) else ""))
        elif re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d\d:\d\d", raw):
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            return ""
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=bj)
        return stamp.astimezone(bj).strftime("%Y-%m-%d %H:%M:%S") if stamp.year >= 2000 else ""
    except (ValueError, OverflowError, OSError):
        return ""


def _tracking(items):
    rows = {}
    for row in _list(items):
        if _text(_pick(row, "status")).upper() in ("CANCEL", "CANCELED", "CANCELLED"):
            continue
        number = _text(_pick(row, "logisticsBillNo", "logisticsBillNO", "waybillNo", "trackingNumber"))
        company = (_text(_pick(row, "logisticsCompanyName", "companyName")) or
                   _text(_pick(_pick(row, "company"), "name")) or _text(_pick(row, "logisticsCompanyNo")))
        if number and not re.search(r"[*＊●•]",number):
            parcel = rows.setdefault(number, {"company": "", "number": number})
            if company:
                parcel["company"] = company
            shipped = _shipped_at(_pick(row, "deliveredTime", "gmtSystemSend"))
            if shipped:
                parcel["shippedAt"] = shipped
    return list(rows.values())


def _status(base, item):
    refunds = {str(d.get(k) or "").lower() for d in (base, item) for k in ("refundStatus", "refundStatusForAs")}
    if "refundsuccess" in refunds:
        return "refunded"
    if refunds - {"", "refundclose", "none"}:
        return "unknown"
    status = str(base.get("status") or "").lower()
    # 分阶段、货到付款、信用凭证及账期订单不能按普通预付单推断全款到账。
    if (status not in ("cancel", "terminated", "closed") and
            _text(base.get("tradeType")) in ("7", "8", "9", "10")):
        return "unknown"
    if status == "waitbuyerpay" and (base.get("payTime") or
                                      str(item.get("status") or "").lower() not in ("", "waitbuyerpay")):
        return "unknown"
    return {"waitbuyerpay": "unpaid", "waitsellersend": "paid", "waitbuyerreceive": "shipped",
            "confirm_goods": "finished", "success": "finished", "cancel": "closed",
            "terminated": "closed", "closed": "closed", "refunded": "refunded"}.get(status, "unknown")


def _full_refund(base, item):
    """A refund event alone can be a partial refund on a still open order."""
    closed = ("cancel", "terminated", "closed", "refunded")
    if (any(_text(row.get("status")).lower() not in closed for row in (base, item))
            or _text(base.get("refundStatus")).lower() != "refundsuccess"
            or _text(item.get("refundStatus")).lower().replace("_", "") not in ("", "refundsuccess")):
        return False
    try:
        # buyerView reports baseInfo.refund in yuan and refundPayment in fen.
        # The item refund alone excludes freight.
        total = _money(base.get("totalAmount"), False)
        return (total > 0 and _money(base.get("refund"), False) == total
                and (base.get("refundPayment") is None or _money(base["refundPayment"], True) == total))
    except AopError:
        return False


def _closed_unpaid(data, base, items):
    """Only a closed buyer receipt with explicit zero paid fees can be replaced."""
    closed = ("cancel", "terminated", "closed")
    steps = base.get("newStepOrderList")
    terms = data.get("tradeTerms", [])
    if (not isinstance(steps, list) or not steps or not isinstance(terms, list)
            or any(not isinstance(x, dict) for x in steps + terms)
            or any(_text(x.get("status")).lower() not in closed for x in [base] + items)
            or base.get("payTime") or base.get("alipayTradeId") or base.get("payChannelList")
            or base.get("payChannelCodeList") or _text(base.get("tradeType")) in ("7", "8", "9", "10")
            or _pick(data.get("orderBizInfo"), "creditOrder") in (True, "true", "1")
            or _pick(data.get("nativeLogistics"), "logisticsItems")):
        return False
    # A cancelled term may include the time of a payment attempt. Check actual
    # settlement using the phase payment status and paid amounts, including postage.
    if any(_text(x.get("payStatus")) not in ("1","7","8") for x in steps + terms):
        return False
    if any(x.get("payTime") and _text(x["payStatus"]) != "8" for x in terms):
        return False
    if any(x.get("payTime") for x in steps + items):
        return False
    try:
        if _bool(base.get("stepPayAll", False)):
            return False
        if any(_money(step.get("paidFee"), False) != 0 for step in steps):
            return False
        for x in [base] + items + steps + terms:
            if "payStatus" in x and _text(x["payStatus"]) not in ("1","7","8"):
                return False
            if any(_text(x.get(k)).lower() not in ("", "none") for k in ("refundStatus","refundStatusForAs")):
                return False
            if any(k in x and _money(x[k], False) != 0 for k in
                   ("paidFee","paidPostFee","paidAmount","refund","refundPayment")):
                return False
            if "logisticsStatus" in x and _text(x["logisticsStatus"]) not in ("0","1"):
                return False
    except AopError:
        return False
    return True


def _day():
    return datetime.now(BJ).date().isoformat()


def usage(c, owner, key):
    return dict(c.execute("SELECT kind,calls FROM procurement_aop_usage WHERE owner=? AND app_key=? AND day=? AND kind IN ('trade','product')",
                          (owner,key,_day())))


def _count(owner, key, kind):
    # Usage is an attempt count. It is not the platform's bill or an access-control decision.
    try:
        with closing(shared.db()) as c, c:
            c.execute("PRAGMA busy_timeout=200")
            c.execute("""INSERT INTO procurement_aop_usage VALUES(?,?,?,?,1)
                         ON CONFLICT(owner,app_key,day,kind) DO UPDATE SET calls=calls+1""",
                      (owner,key,_day(),kind))
    except Exception:
        pass


def _request_for(method, args, credentials, millis):
    if method not in LABELS:
        raise AopError("不支持的 1688 官方接口。")
    key, secret, token = credentials
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",key):
        raise AopError("1688 AppKey 格式有误。")
    path = "param2/1/" + method + "/" + key
    fields = {k:json.dumps(v,ensure_ascii=False,separators=(",",":")) if isinstance(v,(dict,list)) else str(v)
              for k,v in (args or {}).items() if v is not None}
    fields.update(access_token=token, _aop_timestamp=str(millis))
    # Official param2 SDK signs the path followed by the sorted unescaped key+value strings.
    message = path + "".join(sorted(k+v for k,v in fields.items()))
    fields["_aop_signature"] = hmac.new(secret.encode(),message.encode(),hashlib.sha1).hexdigest().upper()
    return Request("https://gw.open.1688.com/openapi/"+path, data=urlencode(fields).encode("ascii"),
                   headers={"Content-Type":"application/x-www-form-urlencoded; charset=UTF-8",
                            "Accept":"application/json","Cache-Control":"no-store"},method="POST")


def _error(method, data, status):
    # Never echo an SDK or HTTP error, which can contain the signed request or the buyer's PII.
    text = " ".join(str(data.get(k,""))[:400] for k in
                    ("error","error_code","errorCode","error_message","errorMsg","code","message")).lower()
    prefix = "1688 官方 · " + LABELS[method] + " · "
    if "signature" in text or "签名" in text or any(x in text for x in (
            "invalidappkey","invalid_app_key","invalid appkey","appkeynotfound")):
        raise AopError(prefix+"请核对 AppKey、AppSecret 及服务器时间。")
    if status==401 or "token" in text or "令牌" in text:
        raise AopError(prefix+"授权失效，请更新本企业买家的 AccessToken。")
    if status==429 or any(word in text for word in ("limit","quota","流量","限流","次数")):
        hint = "调用量不足或请求过快，请检查应用及增值能力的额度。"
    elif status==403 or "permission" in text or "auth" in text or "权限" in text:
        hint = "请核对买家授权和应用关联的解决方案。"
    elif method in (SIMPLE,CROSS):
        hint = "官方未返回商品信息，请核对供应商交易关系、商品权限和增值额度。"
    elif method==PREVIEW and status==200 and data.get("error_code") in (None,"",0,"0","0000"):
        # A gateway failure cannot authorize switching the quote to a different order flow.
        _preview_rejection(data)
    else:
        hint = "未确认成功，请核对接口权限及采购信息。"
    error = ProductUnavailable if method in (SIMPLE,CROSS) else AopError
    raise error(prefix+hint)


def _decode(method, raw, status=200):
    try:
        data = json.loads(raw.decode("utf-8-sig"),parse_float=Decimal)
    except (ValueError,UnicodeError,RecursionError):
        data = None
    if not isinstance(data,dict) or status!=200:
        _error(method,data if isinstance(data,dict) else {},status)
    # Official APIs can nest result objects. Check each status before extracting anything.
    obj = data
    for _ in range(5):
        if not isinstance(obj,dict):
            break
        if str(obj.get("cache","")).lower() in ("1","true","yes"):
            raise AopError("1688 返回缓存数据，无法确认本次操作结果。")
        if (obj.get("error") not in (None,False,"",0,"0",[]) or obj.get("result") is False or
                any(str(obj[k]).lower() not in ("true","1") for k in ("success","isSuccess") if k in obj)
                or any(obj.get(k) not in (None,"",0,"0","0000","200",200,"SUCCESS","OK")
                       for k in ("code","error_code","errorCode","errCode"))
                or (method in (SIMPLE,CROSS) and obj.get("errMsg") and not obj.get("productInfo"))):
            _error(method,obj,status)
        child = _pick(obj,"response","result","data")
        if not isinstance(child,(dict,list)):
            break
        obj = child
    if method in (_ADDRESS_GET,_SIGN_GET):
        return _profile(data,method==_ADDRESS_GET)
    if method==DETAIL and isinstance(obj,dict) and "baseInfo" not in obj and isinstance(obj.get("orderInfo"),dict):
        obj=obj["orderInfo"]
    return obj


class Client:
    """Official API transport with strict identity, amount and receipt checks."""

    def __init__(self, config):
        self._credentials = config["official"]
        self._owner = config["owner"]
        self._source = config["source"]
        if self._source not in ("simple","cross"):
            raise AopError("请重新选择 1688 官方商品接口。")

    def _call(self,method,args=None):
        if "/" not in method:
            method=_TRADE+method
        req=_request_for(method,args,self._credentials,int(time.time()*1000))
        _count(self._owner,self._credentials[0],"product" if method in (SIMPLE,CROSS) else "trade")
        try:
            try:
                with _open(req,timeout=12) as response:
                    raw=response.read(_MAX_RESPONSE+1)
                    status=response.status
            except HTTPError as exc:
                with exc:
                    status,raw=exc.code,exc.read(16384)
        except Exception:
            raise AopError("1688 官方 · "+LABELS[method]+" · 网络异常，结果未确认。") from None
        if len(raw)>_MAX_RESPONSE:
            raise AopError("1688 官方响应过大，请核实结果。")
        return _decode(method,raw,status)

    def product(self,url):
        oid=offer_id(url)
        cross=self._source=="cross"
        if cross:
            data=self._call(CROSS,{"offerDetailParam":{"offerId":int(oid),"country":"en"}})
        else:
            data=self._call(SIMPLE,{"productID":int(oid),"webSite":"1688"})
        if not isinstance(data,dict):
            raise ProductUnavailable("官方暂未返回此商品的可用规格。")
        item=data.get("productInfo",data)
        product_id=_text(_pick(item,"productID","productId","offerId"))
        if not product_id:
            raise ProductUnavailable("官方暂未返回此商品，请核对可查询范围。")
        if product_id!=oid:
            raise AopError("1688 官方返回商品编号与链接不符，已停止。")
        if str(item.get("status","")).lower() in ("deleted","offshelf","offline","expired","closed"):
            raise AopError("1688 商品已下架或失效。")
        rows=_pick(item,"skuInfos","productSkuInfos","skuInfoList")
        if not isinstance(rows,list) or not rows:
            raise ProductUnavailable("官方缺少可下单的规格，请核对商品权限和增值额度。")
        if not all(isinstance(r,dict) and _pick(r,"specId","specID") for r in rows):
            raise ProductUnavailable("官方未提供完整的 specId，请核对商品权限。")
        specs=_specs({"skuInfos":rows})
        if len(specs)!=len(rows):
            raise AopError("官方规格不完整，请重新核对。")
        sale=_pick(item,"saleInfo","productSaleInfo") or {}
        minimum=_text(_pick(item,"minOrderQuantity","beginAmount") or _pick(sale,"minOrderQuantity","beginAmount"))
        return dict(offerId=str(oid),title=_text(_pick(item,"subject","title")),
                    image=_image(_pick(item,"image","productImage","imageUrl")),
                    minOrder=int(Decimal(minimum)) if re.fullmatch(r"[1-9]\d{0,8}(?:\.0+)?",minimum) else None,
                    specs=specs,sourceLabel="1688 官方 · 跨境商详" if cross else "1688 官方 · 已购商家")

    def addresses(self):
        rows = self._call(_ADDRESS_GET)
        result = {}
        for entry in rows:
            key = _number(_pick(entry, "addressId", "id", "addressID"), "收货地址编号")
            if key in result:
                raise AopError("1688 返回重复地址编号，无法确认收货地址。")
            result[key] = dict(_address(entry), id=key, isDefault=_bool(entry.get("isDefault") or False))
        return list(result.values())

    def signed(self):
        data = self._call(_SIGN_GET)
        return _bool(_pick(data, "signedStatus"))

    def preview(self, offer_id, spec_id, quantity, address, *, flow="general"):
        return self.preview_lines(offer_id, [dict(specId=spec_id, quantity=quantity)], address, flow=flow)

    def preview_lines(self, offer_id, lines, address, *, flow="general"):
        args = _cargo(offer_id, lines, address, flow)
        data = self._call("alibaba.createOrder.preview", args)
        previews = _pick(data, "orderPreviewResuslt", "orderPreviewResult", "orderPreviewResults")
        row = _single(previews if previews is not None else (data if isinstance(data, list) else [data]))
        _check(row, preview=True)
        if "status" in row and not _bool(row["status"]):
            _preview_rejection(row)
        if any(_pick(obj, "flow") not in (None, flow) for obj in (data, row)):
            raise AopError("1688 返回的下单方式与核价请求不一致，已停止采购。")
        _check_preview(row, args["cargoParamList"])
        return _amounts(row, preview=True)

    def create(self, offer_id, spec_id, quantity, address, *, flow="general"):
        return self.create_lines(offer_id, [dict(specId=spec_id, quantity=quantity)], address, flow=flow)

    def create_lines(self, offer_id, lines, address, *, flow="general"):
        data = self._call("alibaba.trade.fastCreateOrder", _cargo(offer_id, lines, address, flow))
        oid = _pick(data, "orderId", "orderIdStr")
        for field in ("orderList", "orderIdList"):
            orders = _pick(data, field)
            if orders is None or orders == []:
                continue
            if not isinstance(orders, list) or len(orders) != 1:
                raise AopError("1688 创建了多笔订单，请到 1688 核对，勿重复采购。")
            item = orders[0]
            child = _pick(item, "orderId", "orderIdStr") if isinstance(item, dict) else item
            if oid and child and str(child) != str(oid):
                raise AopError("1688 订单编号不一致，请核对，勿重复采购。")
            oid = oid or child
        return _number(oid, "采购单号")

    def detail(self, order_id):
        oid = _number(order_id, "采购单号")
        data = self._call("alibaba.trade.get.buyerView", {"webSite": "1688", "orderId": int(oid)})
        base = _pick(data, "baseInfo")
        if _text(_pick(base, "idOfStr", "orderId", "id")) != oid:
            raise AopError("1688 订单详情与采购单号不一致。")
        items = _list(data.get("productItems"))
        if not items:
            raise AopError("1688 未返回采购商品明细。")
        lines, seen, offer = [], set(), None
        for item in items:
            product = _number(_pick(item, "productID", "productId", "offerId"), "商品编号")
            spec = _text(_pick(item, "specId", "specID"))
            if (offer is not None and product != offer) or spec in seen or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", spec):
                raise AopError("1688 订单包含不同商品、重复规格或无效的规格编号。")
            offer = product
            seen.add(spec)
            lines.append(dict(specId=spec, quantity=_units(item.get("quantity"))))
        shipping = data.get("nativeLogistics")
        statuses = {_status(base, item) for item in items}
        status = statuses.pop() if len(statuses) == 1 else "unknown"
        return dict(_amounts(base), orderId=oid, status=status,
                    closedUnpaid=status == "closed" and _closed_unpaid(data,base,items),
                    duplicateClose=base.get("closeReason") == "repeatOrders",
                    fullRefund=all(_full_refund(base, item) for item in items), offerId=offer,
                    specId=lines[0]["specId"] if len(lines) == 1 else "",
                    quantity=sum(line["quantity"] for line in lines), lines=lines,
                    address=_address(shipping), tracking=_tracking(_pick(shipping, "logisticsItems")))

    def pay(self, order_id):
        data = self._call("alibaba.trade.pay.protocolPay.preparePay",
                          {"tradeWithholdPreparePayParam": {"orderId": _number(order_id, "采购单号")}})
        # A successful request only acknowledges initiation. It is not proof of payment.
        if not isinstance(data, dict) or not data:
            raise AopError("1688 免密付款结果待核对，请刷新订单状态。")
        return {"requested": True}

    def logistics(self, order_id):
        oid = _number(order_id, "采购单号")
        data = self._call("com.alibaba.logistics/alibaba.trade.getLogisticsInfos.buyerView",
                          {"orderId": int(oid), "webSite": "1688", "fields": "company.name"})
        if isinstance(data, dict):
            if _text(_pick(data, "orderId", "orderIdStr")) not in ("", oid):
                raise AopError("1688 物流与采购单号不符。")
            data = _pick(data, "logisticsItems", "logisticsOrders")
        if not isinstance(data, list):
            raise AopError("未能读取 1688 物流信息。")
        if any(_text(_pick(item, "orderId", "orderIdStr")) not in ("", oid) for item in data):
            raise AopError("1688 物流与采购单号不符。")
        return _tracking(data)
