"""CNY FBS estimates. Fetch WB fees off the request path, never from the order list."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from itertools import islice
import json
import threading
import time

import orders_sync
import shared


MSK = timezone(timedelta(hours=3))
CENT = Decimal("0.01")
DAY = 86400
BILL_FIELDS = [
    "rrdId", "currency", "orderDt", "saleDt", "rrDate", "nmId", "vendorCode", "srid",
    "docTypeName", "sellerOperName", "commissionPercent", "retailPriceWithDisc", "forPay",
    "quantity", "deliveryAmount", "returnAmount", "deliveryService", "bonusTypeName", "deliveryMethod",
]
SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_profit_samples (
  owner INTEGER NOT NULL, store_id TEXT NOT NULL, rid TEXT NOT NULL, article TEXT NOT NULL,
  nm_id TEXT NOT NULL, ordered INTEGER, sold INTEGER, bill_day TEXT, price TEXT, rate TEXT, payout TEXT,
  shipping TEXT, excluded INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(owner,store_id,rid)
);
CREATE INDEX IF NOT EXISTS wb_profit_match ON wb_profit_samples(owner,store_id,nm_id,sold DESC);
CREATE TABLE IF NOT EXISTS wb_profit_products (
  owner INTEGER NOT NULL, store_id TEXT NOT NULL, nm_id TEXT NOT NULL, subject TEXT, checked INTEGER NOT NULL,
  tariff TEXT, category_rate TEXT, category_day TEXT, PRIMARY KEY(owner,store_id,nm_id)
);
CREATE INDEX IF NOT EXISTS wb_profit_subject ON wb_profit_products(owner,store_id,subject);
CREATE TABLE IF NOT EXISTS wb_profit_sync (
  owner INTEGER NOT NULL, store_id TEXT NOT NULL, part TEXT NOT NULL, due INTEGER NOT NULL,
  updated INTEGER NOT NULL DEFAULT 0, issue TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(owner,store_id,part)
);
"""


def _epoch(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return int((dt if dt.tzinfo else dt.replace(tzinfo=MSK)).timestamp())
    except (ValueError, OverflowError, OSError):
        return 0


def _rate(value):
    n = orders_sync.decimal_value(value)
    return n if n is not None and 0 <= n <= 100 else None


def _amount(value):
    n = orders_sync.decimal_value(value)
    return n if n is not None and n > 0 else None


def _bill(row):
    """Sales and forward delivery are different rows, sometimes on different pages."""
    rid = str(row.get("srid") or "").strip()
    nm = str(row.get("nmId") or "")
    if (not rid or rid == "0" or not nm.isdigit() or nm == "0"
            or str(row.get("currency")).upper() != "CNY"
            or str(row.get("deliveryMethod") or "").upper() in {"FBO", "FBW", "DBS", "EDBS"}):
        return None
    article = str(row.get("vendorCode") or "").strip()
    op = str(row.get("sellerOperName") or "").strip().lower()
    doc = str(row.get("docTypeName") or "").strip().lower()
    returned = {"退货", "销售冲销", "возврат", "сторно продаж", "return", "sale reversal"}
    sales = {"销售", "продажа", "sale"}
    base = (rid, article, nm)
    if op in returned or doc in returned:
        return base + (None,) * 7 + (1,)
    if op in sales and doc in sales and row.get("quantity") == 1:
        price = _amount(row.get("retailPriceWithDisc"))
        rate = _rate(row.get("commissionPercent"))
        day = str(row.get("rrDate") or "")[:10]
        sold = _epoch(row.get("saleDt")) or _epoch(day)
        if price is None or not sold or not _epoch(day):
            return None
        payout = _amount(row.get("forPay"))
        return base + (_epoch(row.get("orderDt")) or sold, sold, day, str(price),
                       orders_sync.decimal_text(rate), orders_sync.decimal_text(payout), None, 0)
    if (op in {"配送", "物流", "логистика", "delivery", "logistics"}
            and row.get("deliveryAmount") == 1 and row.get("returnAmount") == 0
            and str(row.get("bonusTypeName") or "").strip().lower() in {
                "销售时给客户", "к клиенту при продаже", "to customer at sale", "to the customer upon sale"}):
        fee = _amount(row.get("deliveryService"))
        if fee is not None:
            return base + (None,) * 6 + (str(fee), 0)
    return None


def _merge(c, key, rows):
    # Idempotent over the daily overlap. Do not recover a reversed sale by replaying its original row.
    c.executemany("""INSERT INTO wb_profit_samples
        (owner,store_id,rid,article,nm_id,ordered,sold,bill_day,price,rate,payout,shipping,excluded)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(owner,store_id,rid) DO UPDATE SET
        excluded=MAX(excluded,excluded.excluded,nm_id<>excluded.nm_id,
                     article<>'' AND excluded.article<>'' AND article<>excluded.article),
        article=COALESCE(NULLIF(excluded.article,''),article),
        ordered=COALESCE(excluded.ordered,ordered),sold=COALESCE(excluded.sold,sold),
        bill_day=COALESCE(excluded.bill_day,bill_day),price=COALESCE(excluded.price,price),
        rate=COALESCE(excluded.rate,rate),payout=COALESCE(excluded.payout,payout),
        shipping=COALESCE(excluded.shipping,shipping)""", (key + v for v in rows))


def _refresh_categories(c, key, now):
    """Prefer a stable recent same-store, same-category rate to the general China tariff."""
    saved = c.execute("SELECT data FROM wb_profit_sync WHERE owner=? AND store_id=? AND part='rates'", key).fetchone()
    tariffs = json.loads(saved[0]) if saved else {}
    last = defaultdict(list)
    for subject, rate, day in c.execute("""SELECT p.subject,s.rate,s.bill_day FROM wb_profit_samples s
            JOIN wb_profit_products p USING(owner,store_id,nm_id)
            WHERE s.owner=? AND s.store_id=? AND s.excluded=0 AND s.sold>=?
              AND s.rate IS NOT NULL AND p.subject IS NOT NULL ORDER BY s.sold DESC,s.rid""", key + (now - 30*DAY,)):
        if len(last[subject]) < 3:
            last[subject].append((rate, day))
    changes = []
    for subject, in c.execute("SELECT DISTINCT subject FROM wb_profit_products WHERE owner=? AND store_id=? AND subject IS NOT NULL", key):
        recent = last[subject]
        rate, day = (recent[0] if len(recent) == 3 and len({Decimal(r) for r, _ in recent}) == 1 else (None, None))
        changes.append((tariffs.get(subject), rate, day) + key + (subject,))
    c.executemany("""UPDATE wb_profit_products SET tariff=?,category_rate=?,category_day=?
                     WHERE owner=? AND store_id=? AND subject=?""", changes)


def _fetch_bills(store, state, now):
    yesterday = datetime.fromtimestamp(now, MSK).date() - timedelta(days=1)
    # Get the recent six months first, then the older WB archive. Overlap daily refreshes for late returns.
    if not state.get("dateFrom"):
        start = yesterday - timedelta(days=179)
        if state.get("through"):
            start = datetime.fromisoformat(state["through"]).date() - timedelta(days=20)
        state = dict(state, dateFrom=start.isoformat(), dateTo=yesterday.isoformat(), rrdId=0)
    body = {k:state[k] for k in ("dateFrom", "dateTo", "rrdId")}
    page = shared.wb(store, "finance", "/api/finance/v1/sales-reports/detailed", "POST",
                     dict(body, fields=BILL_FIELDS, period="daily", limit=20000))
    if page == {} or page == []:  # HTTP 204 ends a WB report, including a short final page.
        if "through" not in state and state["dateFrom"] > "2024-01-29":
            end = datetime.fromisoformat(state["dateFrom"]).date() - timedelta(days=1)
            return 70, dict(dateFrom="2024-01-29", dateTo=end.isoformat(), rrdId=0, through=state["dateTo"]), []
        return DAY, {"through": max(state["dateTo"], state.get("through", ""))}, []
    if not isinstance(page, list) or not all(isinstance(x, dict) and x.get("rrdId") for x in page):
        raise ValueError("账单格式异常")
    cursor = int(page[-1]["rrdId"])
    if cursor <= state["rrdId"]:
        raise ValueError("账单分页未推进")
    return 70, dict(state, rrdId=cursor), [v for v in map(_bill, page) if v]


def _fetch_rates(store):
    report = shared.wb(store, "common", "/api/v1/tariffs/commission").get("report")
    rates = {str(v["subjectID"]): str(_rate(v["kgvpChina"])) for v in report
             if v.get("subjectID") and _rate(v.get("kgvpChina")) is not None}
    if not rates:
        raise ValueError("缺少中国站费率")
    return DAY, rates, []


def _fetch_products(store, key, now):
    with closing(shared.db()) as c:
        ids = [int(r[0]) for r in c.execute("""SELECT o.nm_id FROM wb_orders o LEFT JOIN wb_profit_products p
               ON p.store_id=o.store_id AND p.owner=? AND o.nm_id=p.nm_id
               WHERE o.store_id=? AND o.is_canceled=0 AND o.nm_id<>'' AND o.nm_id NOT GLOB '*[^0-9]*'
                 AND length(o.nm_id)<=15 AND CAST(o.nm_id AS INTEGER)>0
                 AND (p.checked IS NULL OR p.checked<? OR (p.subject IS NULL AND p.checked<?))
               GROUP BY o.nm_id ORDER BY MAX(o.created_at) DESC LIMIT 1000""", key + (now-30*DAY, now-DAY))]
    if not ids:
        return 300, {}, []
    today = datetime.fromtimestamp(now, MSK).date()
    period = dict(start=(today - timedelta(days=28)).isoformat(), end=today.isoformat())
    reply = shared.wb(store, "analytics", "/api/analytics/v3/sales-funnel/products", "POST",
                      dict(nmIds=ids, limit=1000, offset=0, selectedPeriod=period))
    products = reply["data"]["products"]
    if not isinstance(products, list):
        raise ValueError("类目格式异常")
    subjects = {str(p["product"]["nmId"]): str(p["product"]["subjectId"]) for p in products
                if p["product"].get("subjectId")}
    return 70 if len(ids) == 1000 else 300, {}, [(str(i), subjects.get(str(i)), now) for i in ids]


def _sync_part(store, part, state, now):
    key = (store.get("owner_agent_id") or 0, store["id"])
    issue = ""
    try:
        if part == "bills":
            delay, data, rows = _fetch_bills(store, state, now)
        elif part == "rates":
            delay, data, rows = _fetch_rates(store)
        else:
            delay, data, rows = _fetch_products(store, key, now)
    except Exception as exc:
        code = getattr(exc, "status", 0)
        issue = "WB HTTP " + str(code) if code else "读取异常"
        delay = max(3600 if code in (401, 403) else 300, getattr(exc, "retry_after", 0) + 5)
        rows, data = [], state
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("""SELECT 1 FROM stores WHERE COALESCE(owner_agent_id,0)=? AND id=?
                         AND sandbox=0 AND removed_at IS NULL AND connection_version=?""",
                         key + (store["connection_version"],)).fetchone():
            return
        c.execute("""INSERT INTO wb_profit_sync(owner,store_id,part,due,updated,issue,data) VALUES(?,?,?,?,?,?,?)
                     ON CONFLICT(owner,store_id,part) DO UPDATE SET due=excluded.due,issue=excluded.issue,
                     updated=CASE WHEN excluded.issue='' THEN excluded.updated ELSE updated END,data=excluded.data""",
                  key + (part, int(time.time()) + delay, now if not issue else 0, issue, json.dumps(data)))
        if issue:
            return
        if part == "bills":
            _merge(c, key, rows)
        elif part == "products":
            c.executemany("""INSERT INTO wb_profit_products(owner,store_id,nm_id,subject,checked) VALUES(?,?,?,?,?)
                ON CONFLICT(owner,store_id,nm_id) DO UPDATE SET checked=excluded.checked,
                subject=COALESCE(excluded.subject,subject)""", (key + row for row in rows))
        if rows or part == "rates":
            _refresh_categories(c, key, now)


def _sync_store(item):
    (owner, sid), parts = item
    try:
        store = shared.store(sid)
        if store.get("sandbox") or (store.get("owner_agent_id") or 0) != owner:
            return
        for part, data in parts.items():
            _sync_part(store, part, json.loads(data), int(time.time()))
    except Exception as exc:
        shared.event("FBS 利润账单", "缓存更新失败 " + type(exc).__name__, store_id=sid, level="error")


def _due(now):
    todo = defaultdict(dict)
    with closing(shared.db()) as c:
        for owner, sid, scopes, part, data in c.execute("""SELECT COALESCE(s.owner_agent_id,0),s.id,s.scopes,
             t.part,COALESCE(f.data,'{}') FROM stores s CROSS JOIN
             (SELECT 'bills' part UNION ALL SELECT 'rates' UNION ALL SELECT 'products') t
             LEFT JOIN wb_profit_sync f ON f.owner=COALESCE(s.owner_agent_id,0) AND f.store_id=s.id AND f.part=t.part
             WHERE s.sandbox=0 AND s.removed_at IS NULL AND s.expires>? AND COALESCE(f.due,0)<=?
               AND EXISTS (SELECT 1 FROM wb_orders o WHERE o.store_id=s.id)""", (now, now)):
            area = "finance" if part == "bills" else "analytics"
            if scopes & (1 << shared.CATEGORIES[area]):
                todo[owner, sid][part] = data
    return todo


_RUNNING = threading.Lock()


def tick():
    """Scheduled only by the workspace leader. Never wait for WB on an FBS page request."""
    if not _RUNNING.acquire(blocking=False):
        return

    def run():
        try:
            todo = _due(int(time.time()))
            if todo:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    list(pool.map(_sync_store, todo.items()))
        except Exception as exc:
            shared.event("FBS 利润账单", "调度失败 " + type(exc).__name__, level="error")
        finally:
            _RUNNING.release()

    threading.Thread(target=run, daemon=True, name="order-profit").start()


def _estimate(row, product, bills):
    result = {"amount": None, "rate": None, "commission": None, "shipping": None,
              "rateSource": "", "shippingSource": "", "rateDay": "", "shippingDay": ""}
    if row.get("is_canceled") or row.get("lifecycleStatus") in ("returned", "rejected", "canceled"):
        return dict(result, label="不适用", reason="取消、拒收或退货订单不计算预计利润")
    rid = row.get("rid")
    article = str(row.get("article") or "").strip()
    cutoff = _epoch(row.get("created_at"))
    exact = next((b for b in bills if b["rid"] == rid), None)
    if exact and exact["excluded"]:
        return dict(result, label="不适用", reason="本单有退货、冲销或冲突记录")
    history = [b for b in bills if article and b["article"] == article and b["rid"] != rid
               and b["sold"] and not b["excluded"] and 0 < b["ordered"] < cutoff]
    # Prefer the exact variant within this article when WB provided a matching FBS order.
    if row.get("chrt_id"):
        history.sort(key=lambda b: b["variant"] != row["chrt_id"])
    candidates = ([exact] if exact and exact["sold"] else []) + history
    rate_from = next((b for b in candidates if b["rate"] is not None), None)
    ship_from = next((b for b in candidates if b["shipping"] is not None), None)
    if rate_from:
        rate = _rate(rate_from["rate"])
        result.update(rateSource="本单账单" if rate_from is exact else "同店同货号账单", rateDay=rate_from["bill_day"])
    elif product and product["category_rate"] is not None:
        rate = _rate(product["category_rate"])
        result.update(rateSource="同店同类目近 3 笔账单", rateDay=product["category_day"])
    else:
        rate = _rate(product["tariff"]) if product else None
        if rate is not None:
            result["rateSource"] = "WB 中国站类目基础费率"
    shipping = _amount(ship_from["shipping"]) if ship_from else None
    if shipping is not None:
        result.update(shippingSource="本单账单" if ship_from is exact else "同店同货号账单",
                      shippingDay=ship_from["bill_day"], shipping=str(shipping))
    # seller_price is the verified CNY seller price, independent of the buyer's conversion amount.
    price = _amount(row.get("seller_price"))
    if row.get("price_source") and row["price_source"] != "order-feed/CNY":
        price = None
    cost = orders_sync.decimal_value(row["catalog_cost"] if row.get("using_catalog_cost") else row.get("cost"))
    if rate is not None:
        result["rate"] = str(rate)
    if price is not None and rate is not None:
        commission = (price * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP)
        # Use WB's actual rounding only for this very order, never a past order's payout.
        if exact and rate_from is exact and _amount(exact["price"]) == price and exact["payout"]:
            actual = price - Decimal(exact["payout"])
            if 0 <= actual <= price and abs(actual - commission) <= CENT:
                commission = actual
        result["commission"] = str(commission)
    if price is None:
        return dict(result, label="待核售价", reason="缺少已核实的人民币卖家售价")
    if row.get("cost_invalid") or (cost is not None and cost < 0):
        return dict(result, label="待核成本", reason="采购成本需要核对")
    if cost is None:
        return dict(result, label="待填成本", reason="填入含国内快递费的采购成本后自动计算")
    if rate is None:
        return dict(result, label="待核佣金", reason="尚无有效佣金率，请检查店铺的 WB 财务与分析权限")
    amount = (price - commission - cost - (shipping or 0)).quantize(CENT, rounding=ROUND_HALF_UP)
    return dict(result, amount=str(amount), label="预计利润" if shipping is not None else "预计利润（未减运费）")


def _key(row):
    return (row.get("owner_agent_id") or 0, row["store_id"], row["nm_id"])


def with_profit(c, rows):
    """Join only the already-authorized page/export chunk, with no WB requests or per-order queries."""
    it = iter(rows)
    while chunk := list(islice(it, 250)):
        keys = set(map(_key, chunk))
        args = [v for key in keys for v in key]
        wanted = "WITH wanted(owner,store_id,nm_id) AS (VALUES " + ",".join(["(?,?,?)"]*len(keys)) + ") "
        products = {(r["owner"], r["store_id"], r["nm_id"]): r for r in c.execute(wanted +
            "SELECT p.* FROM wanted w JOIN wb_profit_products p USING(owner,store_id,nm_id)", args)}
        bills = defaultdict(list)
        for r in c.execute(wanted + """SELECT b.*,o.chrt_id variant FROM wanted w
                JOIN wb_profit_samples b USING(owner,store_id,nm_id)
                LEFT JOIN wb_orders o ON o.store_id=b.store_id AND o.rid=b.rid AND o.nm_id=b.nm_id
                ORDER BY b.sold DESC,b.rid""", args):
            bills[r["owner"], r["store_id"], r["nm_id"]].append(r)
        for row in chunk:
            key = _key(row)
            row["profit"] = _estimate(row, products.get(key), bills[key])
            yield row
