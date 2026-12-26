"""FBS intake, verified seller prices and procurement costs. Money is stored as decimal text."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
import threading
import time
from urllib.parse import urlencode

import shared

BJ = timezone(timedelta(hours=8))
DAY = 86400
WB_WINDOW = 29 * DAY
OVERLAP = 2 * DAY
PRICE_LOOKBACK = 7 * DAY
SYNC_LOCK = threading.RLock()
_REQUEST_CLOCK = {}
_CLOCK_LOCK = threading.Lock()
DEFAULT_FEISHU_URL = os.environ.get("WB_DEFAULT_FEISHU_URL", "").strip()
SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_orders (
  store_id TEXT NOT NULL, order_id TEXT NOT NULL, store_name TEXT NOT NULL,
  created_at TEXT NOT NULL, rid TEXT NOT NULL DEFAULT '', nm_id TEXT NOT NULL DEFAULT '',
  chrt_id TEXT NOT NULL DEFAULT '', article TEXT NOT NULL DEFAULT '', warehouse_id TEXT NOT NULL DEFAULT '',
  order_amount TEXT, currency TEXT NOT NULL DEFAULT '', seller_price TEXT, price_source TEXT NOT NULL DEFAULT '',
  image_url TEXT NOT NULL DEFAULT '', cost TEXT, cost_invalid INTEGER NOT NULL DEFAULT 0,
  sheet_managed INTEGER NOT NULL DEFAULT 0, sheet_warned INTEGER NOT NULL DEFAULT 0,
  sheet_purchase_number TEXT NOT NULL DEFAULT '',
  supplier_status TEXT NOT NULL DEFAULT '', wb_status TEXT NOT NULL DEFAULT '',
  is_canceled INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (store_id,order_id)
);
CREATE INDEX IF NOT EXISTS wb_orders_created ON wb_orders(created_at);
CREATE INDEX IF NOT EXISTS wb_orders_rid ON wb_orders(store_id,rid);
CREATE INDEX IF NOT EXISTS wb_orders_order_shop ON wb_orders(order_id,store_name);
CREATE TABLE IF NOT EXISTS order_sync_state(store_id TEXT PRIMARY KEY, watermark INTEGER NOT NULL, history_start INTEGER);
CREATE TABLE IF NOT EXISTS order_api_backoff(
  store_id TEXT NOT NULL, area TEXT NOT NULL, resume_at INTEGER NOT NULL, PRIMARY KEY(store_id,area)
);
CREATE TABLE IF NOT EXISTS order_sync_issues(
  store_id TEXT NOT NULL, stage TEXT NOT NULL, item TEXT NOT NULL,
  message TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(store_id,stage,item)
);
CREATE TABLE IF NOT EXISTS wb_warehouses(
  store_id TEXT NOT NULL, warehouse_id TEXT NOT NULL, name TEXT NOT NULL,
  updated INTEGER NOT NULL, PRIMARY KEY(store_id,warehouse_id)
);
CREATE TABLE IF NOT EXISTS purchase_links(
  store_id TEXT NOT NULL, article TEXT NOT NULL,
  purchase_url TEXT NOT NULL DEFAULT '', purchase_spec TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '', updated INTEGER NOT NULL,
  PRIMARY KEY(store_id,article)
);
CREATE TABLE IF NOT EXISTS procurement_sheet_receipts(
  owner INTEGER NOT NULL, doc TEXT NOT NULL, tab TEXT NOT NULL,
  store_id TEXT NOT NULL, order_id TEXT NOT NULL, receipt TEXT NOT NULL,
  PRIMARY KEY(owner,doc,tab,store_id,order_id)
);
CREATE TABLE IF NOT EXISTS procurement_sheet_reviews(
  owner INTEGER NOT NULL, store_id TEXT NOT NULL, order_id TEXT NOT NULL,
  signature TEXT NOT NULL, summary TEXT NOT NULL,
  PRIMARY KEY(owner,store_id,order_id)
);
"""


@contextmanager
def database():
    with closing(shared.db()) as conn:
        with conn:
            yield conn


def init_db():
    import order_profit
    with database() as conn:
        conn.executescript(SCHEMA)
        conn.executescript(order_profit.SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(wb_orders)")}
        if "sheet_warned" not in cols:
            conn.execute("ALTER TABLE wb_orders ADD COLUMN sheet_warned INTEGER NOT NULL DEFAULT 0")
        if "sheet_purchase_number" not in cols:
            conn.execute("ALTER TABLE wb_orders ADD COLUMN sheet_purchase_number TEXT NOT NULL DEFAULT ''")
        if "supplier_status" not in cols:
            conn.execute("ALTER TABLE wb_orders ADD COLUMN supplier_status TEXT NOT NULL DEFAULT ''")
        if "wb_status" not in cols:
            conn.execute("ALTER TABLE wb_orders ADD COLUMN wb_status TEXT NOT NULL DEFAULT ''")
        if "is_canceled" not in cols:
            conn.execute("ALTER TABLE wb_orders ADD COLUMN is_canceled INTEGER NOT NULL DEFAULT 0")
        st_cols = {r[1] for r in conn.execute("PRAGMA table_info(order_sync_state)")}
        if "history_start" not in st_cols:
            conn.execute("ALTER TABLE order_sync_state ADD COLUMN history_start INTEGER")
    import procurement
    procurement.init_db()


def decimal_value(value):
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    raw = str(value).strip()
    if len(raw) > 60:
        return None
    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number.copy_abs() > Decimal("1e15") or number.as_tuple().exponent < -18:
        return None
    return number


def decimal_text(value):
    number = decimal_value(value)
    return None if number is None else format(number, "f")


def current_threshold(agent_id=None):
    value = decimal_value(shared.setting("threshold", "25", agent_id=agent_id))
    if value is None or value < 0:
        raise ValueError("预警阈值须为非负百分数")
    return value


def cost_state(cost, price, threshold=40):
    c, p, t = map(decimal_value, (cost, price, threshold))
    if cost is None or str(cost).strip() == "":
        return {"ratio": None, "warning": "待填成本"}
    if c is None or c < 0:
        return {"ratio": None, "warning": "待核成本"}
    if p is None or p <= 0:
        return {"ratio": None, "warning": "待核售价"}
    if t is None or t < 0:
        raise ValueError("预警阈值须为非负百分数")
    return {"ratio": float(round(c / p * 100, 4)), "warning": "预警" if c * 100 >= p * t else "正常"}


CANCELED_SUPPLIER_STATUSES = frozenset({"cancel", "cancel_carrier"})
CANCELED_WB_STATUSES = frozenset({"canceled", "canceled_by_client", "declined_by_client", "declined",
                                  "canceled_by_carrier", "canceled_by_wb", "defect"})
PROCUREMENT_WB_STATUSES = frozenset({"waiting", "sorted", "sold", "ready_for_pickup", "postponed_delivery",
                                    "accepted_by_carrier", "sent_to_carrier", "delivering_by_carrier"})

LIFECYCLE_LABELS = {
    "canceled": "已取消",
    "rejected": "已拒收",
    "sold": "已签收",
    "returned": "已退货",
    "in_transit": "在途中",
    "ready_for_pickup": "取货点待取货",
}


def classify_order_lifecycle(supplier_status, wb_status, is_canceled=0):
    """Map WB supplierStatus/wbStatus into 6 clear fulfillment buckets plus transit sub-phase."""
    sup = str(supplier_status or "").strip().lower()
    wb_st = str(wb_status or "").strip().lower()
    if wb_st == "sold":
        return "sold", LIFECYCLE_LABELS["sold"], ""
    if wb_st == "ready_for_pickup":
        return "ready_for_pickup", LIFECYCLE_LABELS["ready_for_pickup"], ""
    if wb_st in ("defect", "returned", "return", "canceled_by_wb"):
        return "returned", LIFECYCLE_LABELS["returned"], ""
    if wb_st in ("rejected", "refused") or (wb_st == "canceled_by_client" and sup == "complete"):
        return "rejected", LIFECYCLE_LABELS["rejected"], ""
    if (
        sup in CANCELED_SUPPLIER_STATUSES
        or wb_st in ("declined_by_client", "canceled", "declined", "canceled_by_client")
        or is_canceled
    ):
        return "canceled", LIFECYCLE_LABELS["canceled"], ""
    sub = "shipping" if wb_st in ("delivering_by_carrier", "accepted_by_carrier", "sent_to_carrier", "sorted") else "preparing"
    return "in_transit", LIFECYCLE_LABELS["in_transit"], sub


def is_canceled_status(supplier_status, wb_status, is_canceled=0):
    # A cancellation may have come from a price receipt or a WB status read.
    if is_canceled:
        return 1
    sup = str(supplier_status or "").strip().lower()
    wb_st = str(wb_status or "").strip().lower()
    return 1 if (sup in CANCELED_SUPPLIER_STATUSES or wb_st in CANCELED_WB_STATUSES) else 0


def decorated(row, threshold):
    result = dict(row)
    result["is_canceled"] = is_canceled_status(
        result.get("supplier_status"), result.get("wb_status"), result.get("is_canceled")
    )
    lc, lc_label, _ = classify_order_lifecycle(
        result.get("supplier_status"), result.get("wb_status"), result.get("is_canceled")
    )
    result["lifecycleStatus"] = lc
    result["lifecycleLabel"] = lc_label
    # Use a snapshot only for FBS estimates. The original cost is still checked by payment and accounting.
    result["using_catalog_cost"] = (
        result.get("catalog_cost") not in (None,"") and result.get("cost") in (None,"")
        and not result.get("cost_invalid") and not result["is_canceled"]
        and lc not in ("returned","rejected","canceled")
    )
    if result.get("is_canceled"):
        result.update({"ratio": None, "warning": "已取消"})
        return result
    amount = result["catalog_cost"] if result["using_catalog_cost"] else result["cost"]
    result.update(cost_state("无效" if result.get("cost_invalid") else amount, result["seller_price"], threshold))
    return result


def list_orders(store_id=None, limit=200, offset=0, status=None):
    threshold = current_threshold()
    where, args = (" WHERE store_id=?", [str(store_id)]) if store_id not in (None, "") else ("", [])
    limit, offset = max(1, min(10000, int(limit))), max(0, int(offset))
    sql = "SELECT * FROM wb_orders" + where + " ORDER BY created_at DESC,store_id,order_id"
    with database() as conn:
        if not status:
            return [
                decorated(r, threshold)
                for r in conn.execute(sql + " LIMIT ? OFFSET ?", args + [limit, offset])
            ]
        rows = []
        for raw in conn.execute(sql, args):
            row = decorated(raw, threshold)
            if row["warning"] == status:
                if offset:
                    offset -= 1
                else:
                    rows.append(row)
                if len(rows) == limit:
                    break
        return rows


def set_cost(store_id, order_id, cost):
    number = decimal_value(cost)
    if cost not in (None, "") and (number is None or number < 0):
        raise ValueError("采购成本须为非负的人民币金额")
    with SYNC_LOCK, database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("""SELECT 1 FROM procurement_orders WHERE store_id=? AND order_id=?
                            AND status<>'draft'""", (str(store_id), str(order_id))).fetchone():
            raise ValueError("已发起 1688 采购，成本由付款结果自动记录，含国内运费。")
        item = conn.execute(
            "SELECT sheet_managed FROM wb_orders WHERE store_id=? AND order_id=?",
            (str(store_id), str(order_id)),
        ).fetchone()
        if not item:
            raise ValueError("找不到该店铺订单")
        if item["sheet_managed"]:
            raise ValueError("该订单已导入飞书，请在采购成本列更新后同步")
        conn.execute(
            "UPDATE wb_orders SET cost=?,cost_invalid=0 WHERE store_id=? AND order_id=?",
            (decimal_text(number), str(store_id), str(order_id)),
        )
    return True


def _issue(store, stage, key, message):
    with database() as conn:
        conn.execute(
            """INSERT INTO order_sync_issues VALUES(?,?,?,?,?) ON CONFLICT(store_id,stage,item)
                        DO UPDATE SET message=excluded.message,created_at=excluded.created_at""",
            (
                str(store),
                stage,
                str(key),
                str(message)[:400],
                datetime.now(BJ).isoformat(timespec="seconds"),
            ),
        )


def resolve_issue(store, stage, key):
    with database() as conn:
        conn.execute(
            "DELETE FROM order_sync_issues WHERE store_id=? AND stage=? AND item=?",
            (str(store), stage, str(key)),
        )


def list_sync_issues(limit=100):
    with database() as conn:
        return [
            dict(row)
            for row in conn.execute(
                """SELECT i.* FROM order_sync_issues i WHERE NOT EXISTS
                   (SELECT 1 FROM stores s WHERE s.id=i.store_id AND s.removed_at IS NOT NULL)
                   ORDER BY i.created_at DESC LIMIT ?""",
                (min(1000, max(1, int(limit))),),
            )
        ]


def _issue_summary(result, store, stage, key, message):
    _issue(store, stage, key, message)
    if len(result["errors"]) < 30:
        result["errors"].append("{} {}：{}".format(stage, key, str(message)[:200]))


def _timestamp(value):
    if not value:
        raise ValueError("订单缺下单时间")
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("订单时间缺时区")
    return parsed


def _number_order(value):
    if isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
        raise ValueError("订单编号无效")
    return str(value)


def _pace(store, area):
    key = (str(store["id"]), area)
    interval = (
        1.05 if store.get("sandbox") else {"marketplace": 0.21, "content": 0.76, "analytics": 61}[area]
    )
    with _CLOCK_LOCK:
        now = time.monotonic()
        scheduled = max(now, _REQUEST_CLOCK.get(key, 0) + interval)
        _REQUEST_CLOCK[key] = scheduled
    wait = scheduled - now
    if wait > 0:
        time.sleep(wait)


def _wb(store, area, path, method="GET", body=None):
    key = (str(store["id"]), area)
    with database() as conn:
        row = conn.execute(
            "SELECT resume_at FROM order_api_backoff WHERE store_id=? AND area=?", key
        ).fetchone()
    if row and row[0] > time.time():
        raise shared.WBError(
            "WB 接口限频，{} 后重试".format(datetime.fromtimestamp(row[0], BJ).strftime("%H:%M:%S")), 429
        )
    for attempt in range(3):
        _pace(store, area)
        try:
            return shared.wb(store, area, path, method, body)
        except shared.WBError as err:
            if err.status == 429:
                resume = int(time.time()) + max(1, err.retry_after or 60)
                with database() as conn:
                    conn.execute("INSERT OR REPLACE INTO order_api_backoff VALUES(?,?,?)", key + (resume,))
            transient = err.status in (408, 500, 502, 503, 504) or (
                not err.status and "连接 WB 超时" in str(err)
            )
            if not transient or attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def _intake_page(store, orders, result):
    import procurement
    sid = str(store["id"])
    new_ids = []
    with database() as conn:
        for item in orders:
            oid = _number_order(item.get("id"))
            created = _timestamp(item.get("createdAt")).astimezone(BJ).isoformat(timespec="milliseconds")
            money = decimal_value(item.get("convertedPrice"))
            code = str(item.get("convertedCurrencyCode") or "")
            currency = {"156": "CNY", "643": "RUB", "840": "USD", "978": "EUR"}.get(code, code)
            amount = None if not currency or money is None or money < 0 else decimal_text(money / 100)
            found = conn.execute(
                "SELECT 1 FROM wb_orders WHERE store_id=? AND order_id=?", (sid, oid)
            ).fetchone()
            conn.execute(
                """INSERT INTO wb_orders
              (store_id,order_id,store_name,created_at,rid,nm_id,chrt_id,article,warehouse_id,order_amount,currency)
              VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(store_id,order_id) DO UPDATE SET
              store_name=excluded.store_name, created_at=excluded.created_at,
              rid=excluded.rid,nm_id=excluded.nm_id,chrt_id=excluded.chrt_id,
              article=excluded.article,warehouse_id=excluded.warehouse_id,
              order_amount=COALESCE(excluded.order_amount,wb_orders.order_amount),
              currency=CASE WHEN excluded.order_amount IS NOT NULL THEN excluded.currency ELSE wb_orders.currency END,
              seller_price=CASE WHEN wb_orders.rid=excluded.rid AND wb_orders.nm_id=excluded.nm_id
                              AND wb_orders.chrt_id=excluded.chrt_id THEN wb_orders.seller_price END,
              price_source=CASE WHEN wb_orders.rid=excluded.rid AND wb_orders.nm_id=excluded.nm_id
                              AND wb_orders.chrt_id=excluded.chrt_id THEN wb_orders.price_source ELSE '' END,
              image_url=CASE WHEN wb_orders.nm_id=excluded.nm_id THEN wb_orders.image_url ELSE '' END""",
                (
                    sid,
                    oid,
                    store["name"],
                    created,
                    str(item.get("rid") or ""),
                    str(item.get("nmId") or ""),
                    str(item.get("chrtId") or ""),
                    str(item.get("article") or ""),
                    str(item.get("warehouseId") or ""),
                    amount,
                    currency,
                ),
            )
            result["updated" if found else "inserted"] += 1
            if not found:
                new_ids.append(oid)
        procurement.seed_catalog_drafts(conn,store,new_ids)
        result["fetched"] += len(orders)


def _collect_window(store, sid, start, stop_at, result, history_mark=None):
    while start <= stop_at:
        end = min(stop_at, start + WB_WINDOW)
        cursor, seen = 0, set()
        while True:
            query = urlencode({"dateFrom": start, "dateTo": end, "limit": 1000, "next": cursor})
            resp = _wb(store, "marketplace", "/api/v3/orders?" + query)
            if not isinstance(resp, dict) or not isinstance(resp.get("orders"), list):
                raise ValueError("WB 订单接口返回缺少 orders")
            page = resp["orders"]
            if page:
                _intake_page(store, page, result)
            nxt = resp.get("next")
            if not page or nxt == 0:
                break
            if nxt is None or str(nxt) in seen or str(nxt) == str(cursor):
                raise ValueError("WB 订单分页游标未前进")
            seen.add(str(nxt))
            cursor = nxt
        hs_val = start if history_mark is None else history_mark
        with database() as conn:
            conn.execute(
                """INSERT INTO order_sync_state(store_id, watermark, history_start) VALUES(?,?,?)
                   ON CONFLICT(store_id) DO UPDATE SET
                     watermark=MAX(watermark, excluded.watermark),
                     history_start=CASE
                       WHEN order_sync_state.history_start IS NULL THEN excluded.history_start
                       ELSE MIN(order_sync_state.history_start, excluded.history_start)
                     END""",
                (sid, end, hs_val),
            )
        start = end + 1


def _collect(store, now, result, history_days=None):
    sid = str(store["id"])
    with database() as conn:
        state = conn.execute(
            "SELECT watermark, history_start FROM order_sync_state WHERE store_id=?", (sid,)
        ).fetchone()
    days = max(1, min(89, int(history_days))) if history_days is not None else 7
    desired_start = now - days * DAY
    min_allowed = now - 89 * DAY
    if desired_start < min_allowed:
        _issue_summary(result, sid, "FBS历史", "归档", "超过近期订单窗口，较早记录需从归档补录")
        desired_start = min_allowed

    if not state:
        _collect_window(store, sid, desired_start, now, result, history_mark=desired_start)
        return

    old_wm = int(state["watermark"])
    old_hs = state["history_start"]
    need_backfill = history_days is not None and (old_hs is None or desired_start < int(old_hs) - 3600)
    if need_backfill:
        backfill_end = min(now, int(old_hs) if old_hs is not None else old_wm)
        if desired_start <= backfill_end:
            _collect_window(store, sid, desired_start, backfill_end, result, history_mark=desired_start)
    inc_start = max(min_allowed, old_wm - OVERLAP)
    if history_days is not None:
        inc_start = min(inc_start, now - min(days, 2) * DAY) if old_hs is not None else inc_start
    _collect_window(store, sid, inc_start, now, result, history_mark=desired_start if need_backfill else old_hs)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _match_prices(store, now, result, limit=-1):
    sid = str(store["id"])
    with database() as conn:
        pending = list(
            conn.execute(
                """SELECT rid,order_id,nm_id,chrt_id,created_at FROM wb_orders WHERE
                                    store_id=? AND is_canceled=0 AND seller_price IS NULL AND rid!='' AND created_at>=?
                                    ORDER BY created_at DESC,order_id LIMIT ?""",
                (sid, datetime.fromtimestamp(now - 30 * DAY, BJ).isoformat(timespec="milliseconds"), limit),
            )
        )
    if not pending:
        return
    if store.get("sandbox"):
        result["warnings"].append("沙盒无订单流分析接口，卖家人民币售价待核")
        return
    by_rid = {}
    for row in pending:
        by_rid.setdefault(row["rid"], []).append(row)
    reasons = {}
    product_ids = sorted({int(row["nm_id"]) for row in pending if row["nm_id"].isdigit()})
    # Order Feed is filtered by latest status time (starting at buyer checkout), which can
    # precede FBS assembly task creation by hours or days; look back while staying within WB's 30-day window.
    earliest = min(int(_timestamp(row["created_at"]).timestamp()) for row in pending)
    start = max(now - 30 * DAY, earliest - PRICE_LOOKBACK)
    offset, snapshot, page_size = 0, None, 1000
    while by_rid:
        page = {"limit": page_size, "offset": offset}
        if snapshot:
            page["snapshotTime"] = snapshot
        body = {"selectedPeriod": {"start": _iso(start), "end": _iso(now)}, "pagination": page}
        if 0 < len(product_ids) <= 1000:
            body["nmIds"] = product_ids
        payload = _wb(store, "analytics", "/api/analytics/v1/order-feed", "POST", body)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
            raise ValueError("WB 订单流缺少订单列表")
        if data.get("currency") != "CNY":
            raise ValueError("订单流未返回人民币币种，卖家售价待核")
        if snapshot and data.get("snapshotTime") != snapshot:
            raise ValueError("订单流快照已变更，下次重试")
        snapshot = data.get("snapshotTime")
        orders = data["orders"]
        with database() as conn:
            for item in orders:
                rid = str(item.get("srid") or "")
                matches = by_rid.get(rid, [])
                if len(matches) != 1:
                    continue
                row = matches[0]
                if item.get("isCancel") is True:
                    conn.execute(
                        "UPDATE wb_orders SET is_canceled=1 WHERE store_id=? AND order_id=? AND rid=?",
                        (sid, row["order_id"], rid),
                    )
                    by_rid.pop(rid)
                    continue
                if item.get("isB2b") is True:
                    # Order Feed excludes B2B wholesale discount; the paid seller price is ambiguous.
                    reasons[rid] = "B2B批发折扣未在卖家售价中扣除"
                    continue
                if str(item.get("nmId") or "") != row["nm_id"] or (
                    row["chrt_id"] and str(item.get("chrtId") or "") != row["chrt_id"]
                ):
                    reasons[rid] = "订单标识相同、商品规格未核对一致"
                    continue
                price = decimal_value(item.get("sellerPrice"))
                if price is None or price <= 0:
                    reasons[rid] = "订单流缺少有效卖家售价"
                    continue
                conn.execute(
                    "UPDATE wb_orders SET seller_price=?,price_source='order-feed/CNY' WHERE store_id=? AND order_id=? AND rid=?",
                    (decimal_text(price), sid, row["order_id"], rid),
                )
                result["matched"] += 1
                by_rid.pop(rid)
        if len(orders) < page_size or not by_rid:
            break
        if not snapshot:
            raise ValueError("订单流缺少分页快照")
        offset += len(orders)
    if by_rid:
        result["warnings"].append("{} 笔订单暂未匹配人民币卖家售价".format(sum(map(len, by_rid.values()))))
        counts = result.setdefault("unmatchedReasons", {})
        for rid, rows in by_rid.items():
            why = "订单标识重复" if len(rows) > 1 else reasons.get(rid, "当前订单流未返回该订单标识")
            counts[why] = counts.get(why, 0) + len(rows)


def recheck_prices(store_ids=None):
    """Reconcile pending production seller prices using only the read-only Order Feed."""
    query = """SELECT o.store_id,COUNT(*) FROM wb_orders o JOIN stores s ON o.store_id=s.id
               WHERE s.sandbox=0 AND s.removed_at IS NULL AND o.is_canceled=0 AND o.seller_price IS NULL"""
    args = () if store_ids is None else tuple(map(str, store_ids))
    if store_ids is not None:
        query += (" AND o.store_id IN (" + ",".join("?" for _ in args) + ")") if args else " AND 0"
    query += " GROUP BY o.store_id"
    with database() as conn:
        shops = {r[0]: r[1] for r in conn.execute(query, args)}
    now = int(time.time())

    def read(sid):
        result = _result()
        try:
            _match_prices(shared.store(sid), now, result)
            resolve_issue(sid, "卖家售价", "")
        except Exception as exc:
            _issue_summary(result, sid, "卖家售价", "", shared.short_error(exc))
        return result

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, shops))
    reasons = {}
    for r in results:
        for message, count in r.get("unmatchedReasons", {}).items():
            reasons[message] = reasons.get(message, 0) + count
    with database() as conn:
        remaining = sum(r[1] for r in conn.execute(query, args))
    return {
        "stores": len(shops),
        "pendingBefore": sum(shops.values()),
        "matched": sum(r["matched"] for r in results),
        "remaining": remaining,
        "unmatchedReasons": reasons,
        "errors": sum(len(r["errors"]) for r in results),
    }


def warehouse_names(store_ids=None):
    with database() as conn:
        if store_ids is None:
            rows = conn.execute("SELECT store_id,warehouse_id,name FROM wb_warehouses").fetchall()
        else:
            ids = list(map(str, store_ids))
            if not ids:
                return {}
            rows = conn.execute(
                "SELECT store_id,warehouse_id,name FROM wb_warehouses WHERE store_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            ).fetchall()
    return {(r["store_id"], r["warehouse_id"]): r["name"] for r in rows}


def sync_statuses(store, now=None, days=30):
    """Refresh supplierStatus and wbStatus for recent or unexported orders via WB status endpoint."""
    sid = str(store["id"])
    now = int(now or time.time())
    cutoff = datetime.fromtimestamp(now - days * DAY, BJ).isoformat(timespec="milliseconds")
    with database() as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                """SELECT order_id FROM wb_orders
                   WHERE store_id=? AND (sheet_managed=0 OR created_at>=?)
                   ORDER BY created_at DESC,order_id LIMIT 5000""",
                (sid, cutoff),
            )
            if str(r[0]).isdigit()
        ]
    if not ids:
        return 0
    updates = []
    for start in range(0, len(ids), 1000):
        chunk = ids[start : start + 1000]
        reply = _wb(store, "marketplace", "/api/v3/orders/status", "POST", {"orders": chunk})
        if not isinstance(reply, dict) or not isinstance(reply.get("orders"), list):
            raise ValueError("WB 订单状态接口返回格式异常")
        for entry in reply["orders"]:
            if not isinstance(entry, dict) or entry.get("id") is None:
                continue
            oid = str(entry["id"]).strip()
            sup = str(entry.get("supplierStatus") or "").strip()
            wb_st = str(entry.get("wbStatus") or "").strip()
            canceled = is_canceled_status(sup, wb_st)
            updates.append((sup, wb_st, canceled, sid, oid))
    if updates:
        with database() as conn:
            conn.executemany(
                """UPDATE wb_orders SET supplier_status=?,wb_status=?,is_canceled=?
                   WHERE store_id=? AND order_id=?""",
                updates,
            )
    return len(updates)


def _collect_status_receipts(payload, requested, receipts, *, archive=False):
    if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list):
        raise ValueError("WB 回传的订单状态清单格式异常")
    for item in payload["orders"]:
        if not isinstance(item, dict):
            continue
        oid = str(item.get("id") or "")
        if oid not in requested:
            continue
        status = item.get("status") if archive else item
        if not isinstance(status, dict) or oid in receipts:
            receipts[oid] = None
            continue
        supplier = str(status.get("supplierStatus") or "").strip().lower()
        wb = str(status.get("wbStatus") or "").strip().lower()
        if is_canceled_status(supplier, wb):
            receipts[oid] = (supplier, wb, 1)
        elif supplier in ("new", "confirm", "complete") and wb in PROCUREMENT_WB_STATUSES:
            receipts[oid] = (supplier, wb, 0)
        else:
            receipts[oid] = None


def _missing_status_receipts(store, rows):
    requested = {r["order_id"]: r for r in rows}
    receipts = {}
    ids = list(requested)
    for start in range(0, len(ids), 1000):
        chunk = ids[start:start+1000]
        reply = _wb(store, "marketplace", "/api/v3/orders/status", "POST", {"orders": [int(i) for i in chunk]})
        _collect_status_receipts(reply, set(chunk), receipts)

    # The active endpoint omits archived orders. Around month boundaries WB may file them
    # under a different month than the Beijing procurement sheet.
    archives = {}
    archive_age = datetime.now(BJ) - timedelta(days=89)
    for oid in requested.keys() - receipts.keys():
        created = _timestamp(requested[oid]["created_at"])
        if created < archive_age:
            for stamp in (created, created.astimezone(timezone.utc)):
                archives.setdefault((stamp.year, stamp.month), set()).add(oid)
    for (year, month), month_ids in sorted(archives.items()):
        wanted = month_ids - receipts.keys()
        cursor, seen = 0, set()
        while wanted - receipts.keys():
            query = urlencode({"year": year, "month": month, "next": cursor, "limit": 1000})
            reply = _wb(store, "marketplace", "/api/marketplace/v3/fbs/orders/archive?" + query)
            _collect_status_receipts(reply, wanted, receipts, archive=True)
            following = reply.get("next")
            if not reply["orders"] or following in (None, 0, "0"):
                break
            if type(following) is not int or following <= cursor or following in seen:
                raise ValueError("WB 历史订单分页游标异常")
            seen.add(following)
            cursor = following
    return receipts


def verified_missing_orders(rows, result):
    """Only a fresh status receipt from the original seller authorizes a missing row."""
    by_store = {}
    approved = set()
    for row in rows:
        by_store.setdefault(row["store_id"], []).append(row)
    for sid, candidates in by_store.items():
        first = candidates[0]
        try:
            store = shared.store(sid)
            snapshot = (first["connection_version"], first["owner_agent_id"], first["store_group"])
            if (store.get("connection_version"), store.get("owner_agent_id"), store.get("store_group", "new")) != snapshot:
                raise ValueError("店铺归属或接入版本已变化")
            receipts = _missing_status_receipts(store, candidates)
            updates = [(*status, sid, oid) for oid, status in receipts.items() if status]
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("""SELECT connection_version,owner_agent_id,store_group FROM stores
                     WHERE id=? AND sandbox=0 AND removed_at IS NULL""", (sid,)).fetchone()
                if not current or tuple(current) != snapshot:
                    raise ValueError("WB 核验期间店铺归属或接入版本已变化")
                db.executemany("""UPDATE wb_orders SET supplier_status=?,wb_status=?,is_canceled=?
                              WHERE store_id=? AND order_id=?""", updates)
            approved.update((sid, oid) for _, _, canceled, _, oid in updates if not canceled)
            unknown = len(candidates) - len(updates)
            if unknown:
                raise ValueError("有 {} 笔缺行未收到唯一、可识别的 WB 订单状态，已延后补写".format(unknown))
            resolve_issue(sid, "缺单状态核验", "")
        except Exception as exc:
            _issue_summary(result, sid, "缺单状态核验", "", shared.short_error(exc))
    return approved


def sync_warehouses(store, now=None, force=False):
    sid = str(store["id"])
    now = int(now or time.time())
    if not force:
        with database() as conn:
            needed = conn.execute(
                """SELECT 1 FROM wb_orders o
                   WHERE o.store_id=? AND o.warehouse_id<>''
                     AND NOT EXISTS (
                       SELECT 1 FROM wb_warehouses w
                       WHERE w.store_id=o.store_id AND w.warehouse_id=o.warehouse_id AND w.updated>?
                     )
                   LIMIT 1""",
                (sid, now - DAY),
            ).fetchone()
        if not needed:
            return 0
    reply = _wb(store, "marketplace", "/api/v3/warehouses")
    if not isinstance(reply, list):
        raise ValueError("WB 仓库接口返回格式异常")
    items = []
    for entry in reply:
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        wid = str(entry["id"]).strip()
        name = str(entry.get("name") or "").strip()
        if wid and name:
            items.append((sid, wid, name, now))
    if items:
        with database() as conn:
            conn.executemany(
                """INSERT INTO wb_warehouses(store_id,warehouse_id,name,updated) VALUES(?,?,?,?)
                   ON CONFLICT(store_id,warehouse_id) DO UPDATE SET name=excluded.name,updated=excluded.updated""",
                items,
            )
    return len(items)


def purchase_link_map(store_ids=None):
    with database() as conn:
        if store_ids is None:
            rows = conn.execute(
                "SELECT store_id,article,purchase_url,purchase_spec FROM purchase_links WHERE purchase_url<>''"
            ).fetchall()
        else:
            ids = list(map(str, store_ids))
            if not ids:
                return {}
            rows = conn.execute(
                "SELECT store_id,article,purchase_url,purchase_spec FROM purchase_links WHERE purchase_url<>'' AND store_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            ).fetchall()
    return {(r["store_id"], r["article"]): r["purchase_url"] for r in rows}


def save_purchase_links(entries, overwrite=True, now=None):
    """Persist (store_id, article, url, source) mappings. Skips blank articles or URLs."""
    now = int(now or time.time())
    cleaned = []
    for item in entries:
        sid = str(item[0] or "").strip()
        article = str(item[1] or "").strip()
        url = str(item[2] or "").strip()
        source = str(item[3] or "").strip() if len(item) > 3 else ""
        if sid and article and url:
            cleaned.append((sid, article, url[:2000], source, now))
    if not cleaned:
        return 0
    sql = (
        """INSERT INTO purchase_links(store_id,article,purchase_url,source,updated) VALUES(?,?,?,?,?)
           ON CONFLICT(store_id,article) DO UPDATE SET
             purchase_url=excluded.purchase_url,source=excluded.source,updated=excluded.updated"""
        if overwrite
        else """INSERT INTO purchase_links(store_id,article,purchase_url,source,updated) VALUES(?,?,?,?,?)
           ON CONFLICT(store_id,article) DO UPDATE SET
             purchase_url=CASE WHEN purchase_links.purchase_url='' THEN excluded.purchase_url ELSE purchase_links.purchase_url END,
             source=CASE WHEN purchase_links.purchase_url='' THEN excluded.source ELSE purchase_links.source END,
             updated=CASE WHEN purchase_links.purchase_url='' THEN excluded.updated ELSE purchase_links.updated END"""
    )
    with database() as conn:
        conn.executemany(sql, cleaned)
    return len(cleaned)


def _resolve_store_id(label, active_by_name):
    label = str(label or "").strip()
    if not label:
        return None
    if label in active_by_name:
        return active_by_name[label]
    low = label.lower()
    ordered = sorted(active_by_name.items(), key=lambda kv: len(kv[0]), reverse=True)
    for name, sid in ordered:
        if low == name.lower():
            return sid
    for name, sid in ordered:
        nlow = name.lower()
        if low.startswith(nlow + " ") or low.startswith(nlow + "(") or low.startswith(nlow + "（"):
            return sid
    suffix_hits = [sid for name, sid in ordered if low.endswith(name.lower())]
    if len(suffix_hits) == 1:
        return suffix_hits[0]
    return None


def import_purchase_links_xlsx(path, overwrite=False):
    """Import (store, article) -> purchase_url mappings from a newest-first historical order Excel file."""
    import xml.etree.ElementTree as ET
    import zipfile
    from pathlib import Path

    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError("找不到指定的 Excel 文件：" + str(file_path))
    active_by_name = {s["name"]: s["id"] for s in shared.stores() if not s["sandbox"]}
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(file_path) as zf:
        strings = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.findall("m:si", ns):
                strings.append("".join(t.text or "" for t in si.findall(".//m:t", ns)))
        sheets = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheets:
            raise ValueError("Excel 文件缺少工作表。")
        root = ET.fromstring(zf.read(sheets[0]))
        rows = []
        for row in root.findall(".//m:sheetData/m:row", ns):
            vals = {}
            for c in row.findall("m:c", ns):
                ref = c.attrib.get("r", "")
                col_key = "".join(ch for ch in ref if ch.isalpha())
                t = c.attrib.get("t", "")
                v = c.find("m:v", ns)
                is_el = c.find("m:is", ns)
                if t == "s" and v is not None and v.text is not None:
                    val = strings[int(v.text)]
                elif t == "inlineStr" and is_el is not None:
                    val = "".join(x.text or "" for x in is_el.findall(".//m:t", ns))
                elif v is not None:
                    val = v.text or ""
                else:
                    val = ""
                vals[col_key] = val.strip()
            if any(vals.values()):
                rows.append(vals)
    if not rows:
        return {"rowsRead": 0, "uniquePairs": 0, "imported": 0, "unmatchedStores": []}
    hdr = rows[0]
    find_col = lambda names: next((k for k, v in hdr.items() if v in names), None)
    store_col = find_col(("店铺名称", "店铺"))
    art_col = find_col(("货号", "卖家货号"))
    url_col = find_col(("货源地址", "采购链接"))
    if not (store_col and art_col and url_col):
        raise ValueError("Excel 缺少必要的表头列（店铺名称/货号/货源地址）。")
    chosen = {}
    unmatched = set()
    rows_read = 0
    for vals in rows[1:]:
        sname = vals.get(store_col, "").strip()
        art = vals.get(art_col, "").strip()
        url = vals.get(url_col, "").strip()
        if not url or not art or not sname:
            continue
        rows_read += 1
        sid = _resolve_store_id(sname, active_by_name)
        if not sid:
            unmatched.add(sname)
            continue
        # Historical order sheets are newest-first; keep the first (latest) URL per (store_id, article).
        chosen.setdefault((sid, art), url)
    saved = save_purchase_links(
        [(sid, art, url, "xlsx") for (sid, art), url in chosen.items()],
        overwrite=overwrite,
    )
    return {
        "rowsRead": rows_read,
        "uniquePairs": len(chosen),
        "imported": saved,
        "unmatchedStores": sorted(unmatched),
    }


def _photos(store, result, limit=-1):
    sid = str(store["id"])
    # A bounded background pass prioritizes new orders. Hundreds of confirmed
    # empty or deleted cards must not block the next export on repeated lookups.
    cutoff = (datetime.now(BJ)-timedelta(hours=6)).isoformat(timespec="seconds")
    with database() as conn:
        missing = [
            r[0]
            for r in conn.execute(
                """SELECT nm_id FROM wb_orders o WHERE store_id=?
                AND image_url='' AND nm_id!='' AND (?<0 OR NOT EXISTS (
                    SELECT 1 FROM order_sync_issues i WHERE i.store_id=o.store_id AND i.item=o.nm_id
                    AND i.stage='商品主图' AND i.message='在售和回收站商品卡暂无主图' AND i.created_at>=?))
                GROUP BY nm_id ORDER BY MAX(created_at) DESC,nm_id LIMIT ?""",
                (sid,limit,cutoff,limit),
            )
        ]
    no_image = 0
    for nm in missing:
        try:
            url = ""
            for resource in ("list", "trash"):
                body = {"settings": {"cursor": {"limit": 100}, "filter": {"textSearch": nm}}}
                reply = _wb(store, "content", "/content/v2/get/cards/" + resource, "POST", body)
                if not isinstance(reply.get("cards"), list):
                    raise ValueError("商品卡接口缺少 cards")
                card = next((r for r in reply["cards"] if str(r.get("nmID")) == nm), {})
                photos = card.get("photos") or []
                if photos and isinstance(photos[0], dict):
                    url = next(
                        (photos[0][k] for k in ("c246x328", "c516x688", "big", "tm") if photos[0].get(k)),
                        "",
                    )
                if url:
                    break
            if not url:
                _issue(sid, "商品主图", nm, "在售和回收站商品卡暂无主图")
                no_image += 1
                continue
            with database() as conn:
                conn.execute(
                    "UPDATE wb_orders SET image_url=? WHERE store_id=? AND nm_id=?", (url, sid, nm)
                )
            resolve_issue(sid, "商品主图", nm)
        except Exception as err:
            _issue_summary(result, sid, "商品主图", nm, err)
            if "429" in str(err) or getattr(err, "status", None) == 429:
                break
    if no_image:
        result["warnings"].append("{} 个商品暂无主图，下次同步会重新查询".format(no_image))


def _result():
    return {
        "fetched": 0,
        "inserted": 0,
        "updated": 0,
        "matched": 0,
        "exported": 0,
        "warnings": [],
        "errors": [],
    }


def warm_orders(store_ids=None, days=7, enrich=True):
    """Import production FBS orders first, then enrich a recent sample. Writes only the local database."""
    if not 1 <= days <= 30:
        raise ValueError("预读天数须为 1 至 30 的整数")
    requested = None if store_ids is None else set(map(str, store_ids))
    ids = [
        s["id"] for s in shared.stores() if not s["sandbox"] and (requested is None or s["id"] in requested)
    ]
    now = int(time.time())
    states = {sid: _result() for sid in ids}

    def intake(sid):
        try:
            store = shared.store(sid)
            _collect(store, now, states[sid], history_days=days)
            resolve_issue(sid, "FBS订单", "")
            return store
        except Exception as err:
            _issue_summary(states[sid], sid, "FBS订单", "", shared.short_error(err))
            return None

    def enrich_store(store):
        sid = store["id"]
        for stage, work in (
            ("订单状态", lambda: sync_statuses(store, now)),
            ("卖家售价", lambda: _match_prices(store, now, states[sid], limit=150)),
            ("订单主图", lambda: _photos(store, states[sid], limit=4)),
        ):
            try:
                work()
                resolve_issue(sid, stage, "")
            except Exception as err:
                _issue_summary(states[sid], sid, stage, "", shared.short_error(err))

    with ThreadPoolExecutor(max_workers=5) as pool:
        accepted = [store for store in pool.map(intake, ids) if store]
        if enrich:
            list(pool.map(enrich_store, accepted))
    return {
        "stores": len(ids),
        "successful": len(accepted),
        "errors": sum(len(r["errors"]) for r in states.values()),
        **{
            name: sum(r[name] for r in states.values())
            for name in ("fetched", "inserted", "updated", "matched")
        },
    }


def sync_orders(store, export=True, history_days=None, photo_limit=-1):
    with SYNC_LOCK:
        result = _result()
        now, sid = int(time.time()), str(store["id"])
        status_days = max(30, min(89, int(history_days))) if history_days is not None else 30
        for stage, work in (
            ("FBS订单", lambda: _collect(store, now, result, history_days=history_days)),
            ("订单状态", lambda: sync_statuses(store, now, days=status_days)),
            ("卖家仓库", lambda: sync_warehouses(store, now)),
            ("卖家售价", lambda: _match_prices(store, now, result)),
            ("订单主图", lambda: _photos(store, result, limit=photo_limit)),
        ):
            try:
                work()
                resolve_issue(sid, stage, "")
            except Exception as err:
                _issue_summary(result, sid, stage, "", err)
        if export:
            exported = sync_feishu(sid)
            result["exported"] = exported["exported"]
            result["errors"].extend(exported["errors"])
        return result


def business_sheet_url(group="new", month=None, agent_id=None):
    from orders_feishu import business_sheet_url as resolve_url

    return resolve_url(group=group, month=month, agent_id=agent_id)


def _sheet_result(result):
    """Keep the direct API's error signal without letting reviews mask transport failures."""
    if result.get("review_count"):
        result["sync_errors"] = list(result["errors"])
        result["errors"].append("1688采购回填：{} 笔与飞书原值不同，已保留，待核对。".format(result["review_count"]))
    return result


def sync_feishu(store_id=None, store_ids=None, since_created=None, *, business_day=None,
                missing_only=False, order_keys=None, reconcile=False, agent_id=...):
    from orders_feishu import export_orders

    with SYNC_LOCK:
        result = {"inserted": 0, "exported": 0, "costs_read": 0, "images": 0, "moved": 0,
                  "operations": 0, "blocked": 0, "remaining": False, "errors": []}
        try:
            export_orders(result, store_id, store_ids, since_created=since_created,
                          business_day=business_day, missing_only=missing_only, order_keys=order_keys,
                          reconcile=reconcile, agent_id=agent_id)
            resolve_issue("", "飞书同步", "")
        except Exception as err:
            _issue_summary(result, "", "飞书同步", "", err)
        return _sheet_result(result)


def reconcile_feishu(store_ids, since_created=None, *, agent_id=...):
    return sync_feishu(store_ids=list(store_ids or ()), since_created=since_created,
                       reconcile=True, agent_id=agent_id)


def poll_costs(store_ids=None):
    from orders_feishu import read_costs

    with SYNC_LOCK:
        result = {"costs_read": 0, "errors": []}
        try:
            read_costs(result, store_ids)
            resolve_issue("", "飞书成本回读", "")
        except Exception as err:
            _issue_summary(result, "", "飞书成本回读", "", err)
        return _sheet_result(result)
