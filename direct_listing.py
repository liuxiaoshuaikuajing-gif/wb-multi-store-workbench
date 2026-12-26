"""Durable store-bound WB card creation and publication."""

from contextlib import closing, ExitStack
from datetime import datetime, timedelta, timezone
import json
import math
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from xml.etree import ElementTree

import shared
import wb_ops
import wb_catalog
import catalog_cache
import catalog_queue


_worker = threading.Lock()
_running = 0
MAX_SHOPS = 12
_metadata_lock = threading.Lock()
_metadata = {}
_rate_lock = threading.Lock()
CBR_FEED = "https://www.cbr.ru/scripts/XML_daily.asp"
STAGES = {
    "prepare": "直传排队中",
    "card": "等待 WB 商品卡",
    "media": "等待上传媒体",
    "read_media": "核验商品媒体",
    "price": "核验规格价格",
    "stock": "准备初始化库存",
    "read_stock": "核验仓库库存",
    "done": "上架完成",
    "skip": "同货号已跳过",
    "rejected": "建卡失败",
    "review": "待复核",
}
VERIFY_TIMEOUT = 36 * 3600
QUOTE_TTL = 180
PRICE_RECHECK = 900
EMPTY_RECHECK = 8
AUTH_WAIT = "原店接入已变更，待同主体重新验证授权后继续核对。"
RESUMABLE = ("card", "media", "read_media", "price", "stock", "read_stock")


def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS direct_listings(
        id INTEGER PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, intent TEXT NOT NULL, barcodes TEXT NOT NULL DEFAULT '[]',
        phase TEXT NOT NULL DEFAULT 'prepare', step_at INTEGER NOT NULL, due INTEGER,
        lease TEXT NOT NULL DEFAULT '', lease_until INTEGER NOT NULL DEFAULT 0)""")
    c.execute("CREATE INDEX IF NOT EXISTS direct_listings_due ON direct_listings(due,lease_until)")
    c.execute("CREATE INDEX IF NOT EXISTS listings_product ON listings(store_id,nm)")
    if "media_ack" not in {r[1] for r in c.execute("PRAGMA table_info(direct_listings)")}:
        c.execute("ALTER TABLE direct_listings ADD COLUMN media_ack INTEGER NOT NULL DEFAULT 0")
    c.execute("""CREATE TABLE IF NOT EXISTS direct_cbr_rate(
        id INTEGER PRIMARY KEY CHECK(id=1), rate REAL NOT NULL, effective TEXT NOT NULL,
        checked TEXT NOT NULL, retry_at INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS direct_listing_limits(
        store_id TEXT PRIMARY KEY,next_create INTEGER NOT NULL DEFAULT 0,retry_at INTEGER NOT NULL DEFAULT 0)""")
    cols = {r[1] for r in c.execute("PRAGMA table_info(direct_listings)")}
    for name, definition in (
        ("price_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("quote_at", "INTEGER NOT NULL DEFAULT 0"),
        ("quote", "TEXT NOT NULL DEFAULT ''"),
        ("empty_at", "INTEGER NOT NULL DEFAULT 0"),
        ("gather", "INTEGER NOT NULL DEFAULT 0"),
        ("gather_warehouse", "INTEGER NOT NULL DEFAULT 0"),
        ("renew_to", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in cols:
            c.execute("ALTER TABLE direct_listings ADD COLUMN " + name + " " + definition)
    c.execute("""CREATE INDEX IF NOT EXISTS direct_listing_ready ON direct_listings
        (due,lease_until,phase,quote_at,price_verified) WHERE due IS NOT NULL""")
    c.execute("""CREATE INDEX IF NOT EXISTS direct_listing_renew ON direct_listings(lease_until)
                 WHERE renew_to>0""")
    c.execute("""CREATE INDEX IF NOT EXISTS direct_listing_window ON direct_listings
        (revision,phase,gather_warehouse,due) WHERE gather>0""")
    c.execute("CREATE TABLE IF NOT EXISTS direct_listing_migrations(version INTEGER PRIMARY KEY)")
    if c.execute("INSERT OR IGNORE INTO direct_listing_migrations VALUES(1)").rowcount:
        c.execute("UPDATE direct_listings SET price_verified=step_at WHERE phase IN ('stock','read_stock')")
        # These old paths always stopped before arming inventory. Never change a dispatched write back to stock.
        now = int(time.time())
        c.execute(
            """UPDATE direct_listings SET phase='read_media',due=?,step_at=? WHERE phase='review' AND media_ack=1
            AND id IN (SELECT id FROM listings WHERE stage='待复核' AND detail='初始化库存前商品媒体已变更，已停止写入。')""",
            (now, now),
        )
        c.execute(
            """UPDATE listings SET stage='核验商品媒体',detail='重新核验 WB 处理后的媒体。',next_at=?
            WHERE stage='待复核' AND detail='初始化库存前商品媒体已变更，已停止写入。'
            AND id IN (SELECT id FROM direct_listings WHERE phase='read_media' AND due=?)""",
            (now, now),
        )
        c.execute(
            """UPDATE direct_listings SET due=?,step_at=? WHERE phase='stock' AND id IN (
            SELECT id FROM listings WHERE detail LIKE 'WB 尚未返回所选仓库的完整规格库存%')""",
            (now, now),
        )
        c.execute(
            """UPDATE listings SET stage='准备初始化库存',next_at=? WHERE id IN (
            SELECT id FROM direct_listings WHERE phase='stock' AND due=?) AND detail LIKE 'WB 尚未返回所选仓库的完整规格库存%'""",
            (now, now),
        )
    limit_cols = {r[1] for r in c.execute("PRAGMA table_info(direct_listing_limits)")}
    for name in ("last_dispatch", "since_prepare", "since_media"):
        if name not in limit_cols:
            c.execute("ALTER TABLE direct_listing_limits ADD COLUMN " + name + " INTEGER NOT NULL DEFAULT 0")
    c.execute("""CREATE TABLE IF NOT EXISTS direct_listing_backoff(
        store_id TEXT NOT NULL,bucket TEXT NOT NULL,retry_at INTEGER NOT NULL,PRIMARY KEY(store_id,bucket))""")
    c.execute(
        "CREATE INDEX IF NOT EXISTS direct_listing_busy ON direct_listings(lease_until) WHERE lease_until>0"
    )
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='wb_orders' AND type='table'").fetchone():
        c.execute("CREATE INDEX IF NOT EXISTS wb_orders_listing_nm ON wb_orders(store_id,nm_id)")


def renew_connection(c, sid, existing):
    """Called inside verified same-seller, same-owner binding. Never adopt another tenant's jobs."""
    previous = existing["connection_version"]
    active = previous - int(existing["removed_at"] is not None)
    if active < 1:
        return
    c.execute("""UPDATE direct_listings SET renew_to=?
        WHERE (revision=? OR renew_to=?) AND phase IN ('card','media','read_media','price','stock','read_stock')
        AND barcodes<>'[]' AND id IN (SELECT id FROM listings WHERE store_id=?)
        AND (due IS NOT NULL OR id IN (SELECT id FROM listings WHERE store_id=? AND detail=?))""",
        (previous+1,active,active,sid,sid,AUTH_WAIT))


def _apply_renewals(c, now):
    # A request already on the wire owns its original phase until it records a
    # response or its lease expires. A committed read_stock can never become stock.
    if not c.execute("SELECT 1 FROM direct_listings WHERE renew_to>0 AND lease_until<=? LIMIT 1",(now,)).fetchone():
        return
    c.execute("BEGIN IMMEDIATE")
    pending = c.execute("""SELECT d.id,d.phase,d.renew_to,d.due,l.detail,s.connection_version
        FROM direct_listings d JOIN listings l ON l.id=d.id JOIN stores s ON s.id=l.store_id
        WHERE d.renew_to>0 AND d.lease_until<=? AND s.removed_at IS NULL LIMIT 400""",(now,)).fetchall()
    for row in pending:
        phase = row["phase"]
        if (row["connection_version"] != row["renew_to"]
                or phase not in RESUMABLE or (row["due"] is None and row["detail"] != AUTH_WAIT)):
            c.execute("UPDATE direct_listings SET renew_to=0 WHERE id=?", (row["id"],))
            continue
        c.execute("""UPDATE direct_listings SET revision=renew_to,renew_to=0,lease='',lease_until=0,
                     step_at=?,due=?,empty_at=0,quote_at=0,quote='',price_verified=0
                     WHERE id=?""",(now,now,row["id"]))
        c.execute("""UPDATE listings SET stage=?,detail=?,updated=?,next_at=? WHERE id=?""",
                  (STAGES[phase],"原店已重新授权，继续核对 WB 原商品及上架进度。",now,now,row["id"]))
    c.commit()


def _pause_access(job):
    if job["phase"] in RESUMABLE:
        _save(job,job["phase"],AUTH_WAIT,None)
    else:
        _save(job,"review","创建任务时绑定的店铺凭据已变更或失效，已停止写入。",None)


def _bound_store(jobs):
    first = jobs[0]
    try:
        store = shared.store(first["store_id"])
    except ValueError:
        with closing(shared.db()) as c:
            if c.execute("SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL",(first["store_id"],)).fetchone():
                raise
        store = None
    if (store and store["connection_version"] == first["revision"] and not store["sandbox"]
            and not store["readonly"] and store["scopes"] & 26 == 26 and store["expires"] > time.time()):
        return store
    for job in jobs:
        _pause_access(job)
    return None


def _cbr_quote():
    req = Request(CBR_FEED, headers={"User-Agent": "WB-Workbench/1", "Accept": "application/xml,text/xml"})
    with build_opener(shared.NoRedirect()).open(req, timeout=6) as response:
        raw = response.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024 or b"<!DOCTYPE" in raw.upper():
        raise ValueError("央行返回的数据格式有误。")
    root = ElementTree.fromstring(raw)
    if root.tag != "ValCurs":
        raise ValueError("未取得央行公布的牌价。")
    effective = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date().isoformat()
    yuan = [row for row in root.findall("Valute") if row.findtext("CharCode") == "CNY"]
    if len(yuan) != 1:
        raise ValueError("央行牌价缺少人民币记录。")
    nominal = _positive(yuan[0].findtext("Nominal"), "人民币面值")
    value = _positive((yuan[0].findtext("Value") or "").replace(",", "."), "卢布金额")
    return value / nominal, effective


def exchange_rate():
    now = int(time.time())
    today = datetime.fromtimestamp(now, timezone(timedelta(hours=3))).date().isoformat()
    with _rate_lock:
        with closing(shared.db()) as c:
            row = c.execute("SELECT * FROM direct_cbr_rate WHERE id=1").fetchone()
        cached = True
        unavailable = row is not None and row["retry_at"] > now
        if not row or (row["checked"] != today and not unavailable):
            try:
                rate, effective = _cbr_quote()
            except (ValueError, OSError, KeyError, ElementTree.ParseError):
                if not row:
                    raise ValueError(
                        "暂时无法取得俄罗斯央行公布的人民币汇率。请稍后重试或填写汇率。"
                    ) from None
                unavailable = True
                with closing(shared.db()) as c, c:
                    c.execute("UPDATE direct_cbr_rate SET retry_at=? WHERE id=1", (now + 300,))
            else:
                if row and effective < row["effective"]:
                    # A stale upstream replica must not replace a newer published quote.
                    rate, effective = row["rate"], row["effective"]
                else:
                    cached = False
                with closing(shared.db()) as c, c:
                    c.execute(
                        """INSERT INTO direct_cbr_rate(id,rate,effective,checked) VALUES(1,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET rate=excluded.rate,effective=excluded.effective,
                        checked=excluded.checked,retry_at=0""",
                        (rate, effective, today),
                    )
        if cached and row:
            rate, effective = row["rate"], row["effective"]
    note = ""
    if unavailable:
        note = "央行服务暂不可用，使用 {} 公布的缓存牌价。".format(effective)
    elif effective < today:
        note = "央行当前可取得的最近牌价日期为 {}。".format(effective)
    return {
        "rate": rate,
        "date": effective,
        "source": "俄罗斯央行",
        "cached": cached,
        "stale": unavailable or effective < today,
        "note": note,
    }


def warehouses(store):
    raw = wb_ops.wb(store, "marketplace", "/api/v3/warehouses")
    if not isinstance(raw, list):
        raise ValueError("WB 未返回卖家仓库列表。")
    return [
        {"id": wb_ops._number(w.get("id"), "仓库编号"), "name": str(w.get("name") or w["id"])}
        for w in raw
        if w.get("deliveryType") == 1 and not w.get("isDeleting") and not w.get("isProcessing")
    ]


def _value(value, label):
    try:
        num = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(label + "须为有效数字。") from None
    if not math.isfinite(num) or isinstance(value, bool):
        raise ValueError(label + "须为有效数字。")
    return num


def _positive(value, label):
    num = _value(value, label)
    if not 0 < num <= 2147483647:
        raise ValueError(label + "超出可提交范围。")
    return num


def _normalize(body):
    goods = body.get("goods")
    if not isinstance(goods, dict) or goods.get("currency_code") != "CNY":
        raise ValueError("请提交人民币商品价格。")
    f = goods.get("formData")
    if not isinstance(f, dict) or not isinstance(f.get("subject_id"), list) or not f["subject_id"]:
        raise ValueError("商品缺少 WB 类目。")
    code = wb_ops._string(goods.get("offer_id"), "卖家货号", 50)
    if body.get("vendorCode") and body["vendorCode"] != code:
        raise ValueError("提交货号与商品内容不一致。")
    title = wb_ops._string(f.get("name"), "商品标题", 60)
    description = wb_ops._string(f.get("description") or "", "商品描述", 5000, 0)
    sizes = []
    labels = set()
    raw = goods.get("sizes_table")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 1000:
        raise ValueError("请提交有效的商品规格。")
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("商品规格格式无效。")
        tech = str(entry.get("techSize") or "0").strip()
        wb_size = str(entry.get("wbSize") or "").strip()
        if not tech or len(tech) > 100 or len(wb_size) > 100 or tech.casefold() in labels:
            raise ValueError("商品规格名称重复或过长。")
        labels.add(tech.casefold())
        sizes.append(
            {"techSize": tech, "wbSize": wb_size, "price": wb_ops._number(entry.get("price"), "规格价格")}
        )
    media = []
    extras = goods.get("images") or []
    if not isinstance(extras, list):
        raise ValueError("商品附图格式无效。")
    for url in [goods.get("primary_image")] + extras + ([goods["video"]] if goods.get("video") else []):
        if not isinstance(url, str) or not url.strip() or len(url) > 4096:
            raise ValueError("请填写有效的商品图片或视频地址。")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("请填写有效的商品图片或视频地址。")
        if url not in media:
            media.append(url)
    nphotos = len(media) - int(bool(goods.get("video")))
    if not 1 <= nphotos <= 30:
        raise ValueError("每个商品需要 1 至 30 张图片。")
    options = goods.get("options") or []
    if not isinstance(options, list) or len(options) > 500 or any(not isinstance(o, dict) for o in options):
        raise ValueError("商品属性格式无效。")
    stock = body.get("stock")
    if type(stock) is not int or not 0 <= stock <= 2147483647:
        raise ValueError("仓库库存须为非负整数。")
    dims = {k: math.ceil(_positive(f.get(k), "包装尺寸")) for k in ("length", "width", "height")}
    dims["weightBrutto"] = _positive(f.get("weightBrutto"), "包装重量")
    return {
        "vendor": code,
        "title": title,
        "description": description,
        "subject": wb_ops._number(f["subject_id"][-1], "类目编号"),
        "dimensions": dims,
        "options": options,
        "sizes": sizes,
        "media": media,
        "photos": nphotos,
        "video": bool(goods.get("video")),
        "warehouse": wb_ops._number(body.get("warehouseId"), "仓库编号"),
        "stock": stock,
    }


def _window(c, sid, version, phase, wid, units, now):
    rows = c.execute("""SELECT d.id,d.due,d.gather FROM direct_listings d JOIN listings l ON l.id=d.id
        WHERE l.store_id=? AND d.revision=? AND d.phase=? AND d.gather_warehouse=? AND d.gather>0
        AND d.lease='' AND d.due>?""",(sid,version,phase,wid,now)).fetchall()
    if sum(r["gather"] for r in rows)+units >= (50 if phase=="prepare" else 100):
        c.executemany("UPDATE direct_listings SET due=? WHERE id=?",[(now,r["id"]) for r in rows])
        c.executemany("UPDATE listings SET next_at=? WHERE id=?",[(now,r["id"]) for r in rows])
        return now
    if rows:
        return min(r["due"] for r in rows)
    owner = c.execute("SELECT owner_agent_id FROM stores WHERE id=?",(sid,)).fetchone()[0]
    return now+catalog_queue.settings(owner)["create" if phase=="prepare" else "initial"]


def enqueue(c, store, body):
    item = _normalize(body)
    now = int(time.time())
    old = c.execute(
        """SELECT l.id,l.stage,d.phase FROM listings l LEFT JOIN direct_listings d ON d.id=l.id
                       WHERE l.store_id=? AND l.vendor=?""",
        (store["id"], item["vendor"]),
    ).fetchone()
    if old and old["stage"] not in ("插件失败", STAGES["rejected"]):
        return {
            "kind": "review" if old["stage"] in ("提交中", "待复核") else "skip",
            "listingId": old["id"],
            "message": "本店此货号已有记录：" + old["stage"],
        }
    detail = "已加入本店直传队列，等待 WB 核验。"
    if old:
        lid = old["id"]
        c.execute(
            """UPDATE listings SET stage=?, detail=?,created=?,updated=?,nm=NULL,task=NULL,attempt=NULL WHERE id=?""",
            (STAGES["prepare"], detail, now, now, lid),
        )
        c.execute("DELETE FROM direct_listings WHERE id=?", (lid,))
    else:
        lid = c.execute(
            """INSERT INTO listings(store_id,vendor,stage,detail,created,updated) VALUES(?,?,?,?,?,?)""",
            (store["id"], item["vendor"], STAGES["prepare"], detail, now, now),
        ).lastrowid
    due = _window(c,store["id"],store["connection_version"],"prepare",0,1,now)
    c.execute(
        """INSERT INTO direct_listings(id,revision,intent,step_at,due,gather) VALUES(?,?,?,?,?,1)""",
        (lid, store["connection_version"], json.dumps(item, ensure_ascii=False), now, due),
    )
    c.execute("UPDATE listings SET next_at=? WHERE id=?",(due,lid))
    return {"kind": "accepted", "listingId": lid, "message": detail}


def _prepare_metadata(store, name, ttl, load):
    # Only read-only preparation metadata. Stock writes always check the warehouse live.
    key = (str(shared.DATA), store["id"], store["connection_version"], name)
    now = time.monotonic()
    with _metadata_lock:
        hit = _metadata.get(key)
        if hit and hit[0] > now:
            return hit[1]
    data = load()
    if data:
        with _metadata_lock:
            if len(_metadata) >= 1024:
                _metadata.pop(next(iter(_metadata)))
            _metadata[key] = (now + ttl, data)
    return data


def _characteristics(store, item):
    path = "/content/v2/object/charcs/{}?locale=ru".format(item["subject"])
    schema = _prepare_metadata(store, path, 1200, lambda: wb_ops._rows(wb_ops.wb(store, "content", path), "data"))
    # Legacy category schemas expose gross weight twice. Send it only in
    # dimensions.weightBrutto (kg), retaining net weight and unrelated measurements.
    schema = [c for c in schema if not re.fullmatch(
        r"вес(?: товара)? с упаковкой(?:\s*\((?:кг|г)\))?", str(c["name"]).strip().casefold())]
    by_id = {int(c["charcID"]): c for c in schema}
    by_name = {str(c["name"]).strip().casefold(): c for c in schema}
    result = {}
    for opt in item["options"]:
        key = opt.get("id") or opt.get("charcID") or opt.get("charcId")
        c = by_id.get(int(key)) if str(key).isdigit() else None
        c = c or by_name.get(str(opt.get("name") or "").strip().casefold())
        if not c:
            continue
        val = opt.get("value")
        if val is None or val == "" or val == []:
            val = opt.get("variable_values")
        if val is None or val == "" or val == []:
            continue
        if c.get("charcType") == 4:
            scalar = val[0] if isinstance(val, list) and len(val) == 1 else val
            numeric = str(scalar).strip()
            unit = str(c.get("unitName") or "").strip()
            if unit and numeric.endswith(unit):
                numeric = numeric[: -len(unit)].strip()
            value = _value(numeric.replace(",", "."), str(c["name"]))
        else:
            values = val if isinstance(val, list) else str(val).split(";")
            value = list(dict.fromkeys(str(v).strip() for v in values if v is not None and str(v).strip()))
            if not value:
                continue
            if c.get("maxCount") and len(value) > c["maxCount"]:
                raise ValueError("商品属性值超过 WB 类目上限：" + c["name"])
        result[int(c["charcID"])] = value
    missing = [c["name"] for c in schema if c.get("required") and int(c["charcID"]) not in result]
    if missing:
        raise ValueError("商品缺少 WB 类目必填属性：" + "、".join(missing))
    return [{"id": k, "value": v} for k, v in result.items()]


class LeaseLost(Exception):
    pass


def _save(
    job,
    phase,
    message,
    delay=0,
    barcodes=None,
    nm=None,
    hold=False,
    media_ack=None,
    price_verified=None,
    empty_at=None,
    stock_guard=None,
):
    now = int(time.time())
    blocked = ""
    with closing(shared.db()) as c, c:
        if stock_guard:
            c.execute("BEGIN IMMEDIATE")
            blocked = _stock_fence(
                c, job["store_id"], job["nm"], stock_guard["warehouse"], stock_guard["stock"] > 0
            )
            if blocked:
                phase, message, delay, hold = "review", blocked, None, False
        due = None if delay is None else now + delay
        gathering,warehouse = 0,0
        if phase=="stock" and job["phase"]=="price" and price_verified:
            item = json.loads(job["intent"])
            gathering,warehouse = len(item["sizes"]),item["warehouse"]
            c.execute("BEGIN IMMEDIATE")
            due = _window(c,job["store_id"],job["revision"],phase,warehouse,gathering,now)
        step_at = job["step_at"] if phase == job["phase"] else now
        stage = (
            STAGES["review"]
            if delay is None and phase not in ("done", "skip", "rejected", "review")
            else STAGES[phase]
        )
        changed = c.execute(
            """UPDATE direct_listings SET phase=?,due=?,step_at=?,barcodes=COALESCE(?,barcodes),
            media_ack=COALESCE(?,media_ack),price_verified=COALESCE(?,price_verified),
            empty_at=COALESCE(?,empty_at),gather=?,gather_warehouse=?,lease=?,lease_until=? WHERE id=? AND lease=?""",
            (
                phase,
                due,
                step_at,
                json.dumps(barcodes) if barcodes is not None else None,
                media_ack,
                price_verified,
                empty_at,
                gathering,
                warehouse,
                job["lease"] if hold else "",
                now + 180 if hold else 0,
                job["id"],
                job["lease"],
            ),
        ).rowcount
        if not changed:
            raise LeaseLost()
        c.execute(
            "UPDATE listings SET stage=?,detail=?,updated=?,nm=COALESCE(?,nm),next_at=? WHERE id=?",
            (stage, str(message)[:1400], now, nm, due or 0, job["id"]),
        )
    job.update(phase=phase, step_at=step_at)
    if nm is not None:
        job["nm"] = nm
    return not blocked


def _wait(job, message, delay=45):
    elapsed = int(time.time()) - job["step_at"]
    delay = max(delay, min(900, elapsed // 3))
    if elapsed >= VERIFY_TIMEOUT:
        message += " 自动核验已超时，可在上架记录中重新回查。"
        delay = None
    _save(job, job["phase"], message, delay)


def _cooldown(sid, bucket, delay):
    with closing(shared.db()) as c, c:
        c.execute(
            """INSERT INTO direct_listing_backoff(store_id,bucket,retry_at) VALUES(?,?,?)
            ON CONFLICT(store_id,bucket) DO UPDATE SET retry_at=MAX(retry_at,excluded.retry_at)""",
            (sid, bucket, int(time.time()) + delay),
        )


def _send(job, store, area, path, method, body, next_phase, rejected_phase, detail, **extra):
    # Persist the read-back phase before sending. A process loss after this commit can
    # only trigger a read, including when the response to a successful write is lost.
    if not _save(job, next_phase, detail, delay=30, hold=True, **extra):
        return
    try:
        response = wb_ops.wb(store, area, path, method=method, body=body, retry_rate=False)
        if isinstance(response, dict) and response.get("error") is True:
            exc = shared.WBError(
                str(response.get("errorText") or response.get("message") or "WB 返回业务错误。")
            )
            exc.business = True
            raise exc
    except shared.WBError as exc:
        _rejection(job,store,exc,next_phase,rejected_phase,body,detail)
        return
    _save(job, next_phase, detail, 5 if next_phase == "read_stock" else 15,
          media_ack=1 if next_phase == "read_media" else None)


def _rejection(job,store,exc,next_phase,rejected_phase,body,detail):
    if exc.status == 429:
        delay = max(30, exc.retry_after)
        _cooldown(
            store["id"],
            {"card": "create", "read_media": "media", "read_stock": "stocks"}[next_phase],
            delay,
        )
        _save(job, rejected_phase, "WB 限流，将在 {} 秒后重试。".format(delay), delay)
    elif (next_phase == "card" and exc.status == 400
          and "used up your daily limit" in str(exc).casefold()):
        # WB explicitly refused creation. Don't burn the remaining import on the same daily cap.
        delay = max(3600, exc.retry_after)
        _cooldown(store["id"], "create", delay)
        _save(job, "prepare", "WB 今日建卡额度已用完，已暂停建卡，后续自动重试。", delay)
    elif next_phase == "read_stock" and _stock_not_accepted(exc, body["stocks"]):
        _save(
            job,
            "stock",
            "WB 明确未接受本次规格库存，等待仓库同步后重新核验。",
            max(90, exc.retry_after),
            empty_at=0,
        )
    elif exc.status in (400, 401, 402, 403, 404, 422) or getattr(exc, "business", False):
        reason = shared.short_error(exc)
        duplicate = any(
            s in reason.casefold()
            for s in ("дубл", "duplicate", "уже сущест", "уникальн", "already exist", "重复", "已存在")
        )
        if next_phase == "card" and duplicate:
            _wait(job, "WB 提示货号或条码重复，将核实该卡是否属于本次提交：" + reason)
        elif next_phase == "card":
            _save(job, "rejected", reason, None)
        else:
            _save(job, next_phase, "WB 未确认提交，可回查实际结果：" + reason, None)
    else:
        _wait(job, detail + "；请求结果待回读：" + shared.short_error(exc))


def _stock_not_accepted(exc, stocks):
    if exc.status == 404:
        return True
    if exc.status != 409:
        return False
    rejected = set()
    for err in getattr(exc, "wb_errors", ()):
        code = str(err.get("code") or "").casefold()
        if code not in ("notfound", "skunotfound", "chrtidnotfound", "sizenotfound") or not err.get(
            "chrtIds"
        ):
            return False
        rejected.update(err["chrtIds"])
    return rejected == {row["chrtId"] for row in stocks}


def _draft_error(store, vendor, since):
    cursor = {"limit": 100}
    seen = set()
    while True:
        raw = wb_ops.wb(
            store,
            "content",
            "/content/v2/cards/error/list",
            method="POST",
            body={"cursor": cursor, "order": {"ascending": False}},
        )
        data = raw.get("data") or {}
        for entry in wb_ops._rows(data, "items"):
            # WB can return fractions with nanosecond precision. Python 3.8 expects six.
            stamp = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), entry["updatedAt"], count=1)
            if datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() < since:
                return ""
            errors = (entry.get("errors") or {}).get(vendor)
            if errors:
                return shared.short_error(errors)
        out = data.get("cursor") or {}
        if not out.get("next"):
            return ""
        marker = (out.get("updatedAt"), out.get("batchUUID"))
        if not all(marker) or marker in seen:
            raise ValueError("WB 建卡错误列表分页游标无效。")
        seen.add(marker)
        cursor = {"limit": 100, "updatedAt": marker[0], "batchUUID": marker[1]}


def _check_create(job, store, item):
    job["bucket"] = "warehouse"
    available = _prepare_metadata(store, "warehouses", 60, lambda: warehouses(store))
    if item["warehouse"] not in {w["id"] for w in available}:
        _save(job, "rejected", "所选仓库已移除或已停止接受 FBS 库存。", None)
        return
    job["bucket"] = "cards"
    for trash in (False, True):
        existing = next(wb_ops._matches(store, item["vendor"], "vendorCode", trash), None)
        if existing:
            _save(
                job,
                "skip",
                "本店{}已有相同货号，已跳过。".format("回收站" if trash else "商品目录"),
                None,
                nm=existing.get("nmID"),
            )
            return
    job["bucket"] = "subject"
    return _characteristics(store, item)


def _reserve_slot(store):
    # WB's listing creation bucket is limited per seller. Reserve a slot on disk so
    # retries, restarts and other processes cannot burst creates from a large Excel file.
    now = int(time.time())
    with closing(shared.db()) as c, c:
        reserved = c.execute(
            """INSERT INTO direct_listing_limits(store_id,next_create) VALUES(?,?)
            ON CONFLICT(store_id) DO UPDATE SET next_create=excluded.next_create WHERE next_create<=?""",
            (store["id"], now + 7, now),
        ).rowcount
    return reserved


def _prepare(job, store, item):
    characteristics = _check_create(job,store,item)
    if characteristics is None:
        return
    if not _reserve_slot(store):
        _save(job, "prepare", "等待 WB 店铺建卡接口的下一个可用时段。", 7)
        return
    job["bucket"] = "barcode"
    response = wb_ops.wb(
        store, "content", "/content/v2/barcodes", method="POST", body={"count": len(item["sizes"])}
    )
    codes = wb_ops._rows(response, "data")
    if (
        len(codes) != len(item["sizes"])
        or any(not isinstance(x, str) or not x for x in codes)
        or len(set(codes)) != len(codes)
    ):
        raise ValueError("WB 未返回完整且唯一的规格条码。")
    sizes = [dict(size, skus=[code]) for size, code in zip(item["sizes"], codes)]
    variant = {
        "vendorCode": item["vendor"],
        "title": item["title"],
        "description": item["description"],
        "sizes": sizes,
        "dimensions": item["dimensions"],
        "characteristics": characteristics,
    }
    _send(
        job,
        store,
        "content",
        "/content/v2/cards/upload",
        "POST",
        [{"subjectID": item["subject"], "variants": [variant]}],
        "card",
        "prepare",
        "已提交 WB 建卡，等待按卖家货号和本次规格条码确认。",
        barcodes=codes,
    )


def _owned_sizes(card, codes):
    mapping = {}
    for s in card.get("sizes") or []:
        barcodes = s.get("skus") or []
        if len(barcodes) != 1 or barcodes[0] not in codes or barcodes[0] in mapping:
            return None
        chrt = s.get("chrtID")
        if type(chrt) is not int or chrt <= 0 or chrt in mapping.values():
            return None
        mapping[barcodes[0]] = chrt
    return [mapping[code] for code in codes] if set(mapping) == set(codes) and codes else None


def _media_ready(item, card):
    photos = card.get("photos") or []
    return (
        len(photos) == item["photos"]
        and all(isinstance(p, dict) and any(p.values()) for p in photos)
        and (not item["video"] or bool(card.get("video")))
    )


def _batch_price(job, store, nm):
    """WB returns up to 1,000 complete per-size quotes in one request."""
    now = int(time.time())
    if job["quote_at"] > now - QUOTE_TTL and job["quote"]:
        return json.loads(job["quote"])
    with closing(shared.db()) as c:
        peers = c.execute(
            """SELECT d.id,l.nm FROM direct_listings d JOIN listings l ON l.id=d.id
            WHERE l.store_id=? AND d.revision=? AND d.phase IN ('price','stock','read_media') AND d.due IS NOT NULL
              AND l.nm IS NOT NULL AND d.quote_at<=? ORDER BY d.phase='read_media',d.due,d.id LIMIT 999""",
            (store["id"], job["revision"], now - QUOTE_TTL),
        ).fetchall()
    jobs = {r["id"]: r["nm"] for r in peers}
    jobs[job["id"]] = nm
    ids = list(dict.fromkeys(jobs.values()))
    rows = wb_catalog._price_request(store, "/api/v2/list/goods/filter", "POST", {"nmList": ids})
    wanted = set(ids)
    catalog_cache.put(store["id"], "price",
                      {r["nmID"]: wb_catalog._row_price_info(r) for r in rows if r.get("nmID") in wanted}, now)
    quotes = {
        r["nmID"]: {
            "currencyIsoCode4217": r.get("currencyIsoCode4217"),
            "sizes": [{"sizeID": s["sizeID"], "price": s.get("price")} for s in r.get("sizes") or []],
        }
        for r in rows
        if r.get("nmID") in ids
    }
    with closing(shared.db()) as c, c:
        c.executemany(
            """UPDATE direct_listings SET quote=?,quote_at=? WHERE id=? AND revision=? AND quote_at<=?
            AND phase IN ('price','stock','read_media')""",
            [(json.dumps(quotes.get(n)), now, lid, job["revision"], now) for lid, n in jobs.items()],
        )
    return quotes.get(nm)


def _inventory(store, wid, sizes):
    reply = wb_ops._ok(
        wb_ops.wb(store, "marketplace", "/api/v3/stocks/{}".format(wid), "POST", {"chrtIds": sizes})
    )
    rows = wb_ops._rows(reply, "stocks")
    quantities = {}
    requested = set(sizes)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("WB 仓库库存行格式无效。")
        size, amount = row.get("chrtId"), row.get("amount")
        if (
            type(size) is not int
            or size not in requested
            or size in quantities
            or type(amount) is not int
            or amount < 0
        ):
            raise ValueError("WB 仓库返回的规格或库存数量与本次查询不符。")
        quantities[size] = amount
    return quantities


def _verified_price(job, store, item, nm, sizes):
    job["bucket"] = "prices"
    price = _batch_price(job, store, nm)
    if price and price.get("currencyIsoCode4217") not in (None, "", "CNY"):
        _save(job, "review", "WB 返回的店铺币种与人民币预览不符，已停止初始化库存。", None)
        return False
    prices = {s.get("sizeID"): s.get("price") for s in (price or {}).get("sizes") or []}
    if (
        not price
        or price.get("currencyIsoCode4217") != "CNY"
        or any(prices.get(cid) != size["price"] for cid, size in zip(sizes, item["sizes"]))
    ):
        _wait(job, "等待 WB 价格接口确认所有规格的人民币原价。", 90)
        return False
    return True


def _stock_fence(c, sid, nm, wid, check_orders):
    if c.execute("""SELECT 1 FROM catalog_queue q
            WHERE q.store_id=? AND q.nm=? AND q.kind='stock' AND q.warehouse=? AND
            q.state IN ('waiting','dispatch','checking','ok','skip') LIMIT 1""",(sid,nm,wid)).fetchone():
        return "该仓已有人工库存操作，停止自动初始化，请核实实际库存。"
    manual = c.execute(
        "SELECT 1 FROM rights_cases WHERE store_id=? AND nm_id=? LIMIT 1", (sid, nm)
    ).fetchone()
    auto = c.execute(
        """SELECT 1 FROM rights_items i JOIN rights_claims r
                    ON i.store_id=r.store_id AND i.claim=r.claim
                    WHERE i.store_id=? AND i.nm=? AND (i.archived_intent=1 OR r.phase<>'skipped') LIMIT 1""",
        (sid, nm),
    ).fetchone()
    if manual or auto:
        return "该商品有关联侵权案件，库存写入已停止。"
    if (
        check_orders
        and c.execute(
            """SELECT 1 FROM wb_orders WHERE store_id=? AND nm_id=?
        AND (warehouse_id=? OR COALESCE(warehouse_id,'')='') LIMIT 1""",
            (sid, str(nm), str(wid)),
        ).fetchone()
    ):
        return "该商品在本仓已有订单，已停止首次入仓以免回补销量。"
    return ""


def _stock_step(job, store, item, collect=None):
    nm = job["nm"]
    wid = item["warehouse"]
    with wb_ops._withdraw_lock(store["id"], nm):
        with closing(shared.db()) as c:
            blocked = _stock_fence(c, store["id"], nm, wid, False)
            if blocked:
                _save(job, "review", blocked, None)
                return
        job["bucket"] = "cards"
        card_observed = int(time.time())
        active = wb_ops._by_id(store, nm)
        if not active:
            if wb_ops._by_id(store, nm, trash=True):
                _save(job, "review", "该商品已进入回收站，库存流程已停止。", None)
            else:
                _wait(job, "WB 暂未在目录中返回本次商品，等待重新核验。")
            return
        sizes = _owned_sizes(active, json.loads(job["barcodes"]))
        if not sizes or active.get("vendorCode") != item["vendor"]:
            _save(job, "review", "写入库存前，商品目录或规格已变化，已停止初始化。", None)
            return
        if job["phase"] == "stock":
            if not _media_ready(item, active):
                _wait(
                    job,
                    "WB 媒体尚未同步，本次需要 {} 张，当前回读 {} 张；库存尚未发送。".format(
                        item["photos"], len(active.get("photos") or [])
                    ),
                    45,
                )
                return
            now = int(time.time())
            if job["price_verified"] <= now - PRICE_RECHECK or job["quote_at"] > job["price_verified"]:
                if not _verified_price(job, store, item, nm, sizes):
                    return
                _save(job, "stock", "已重新核实规格价格，正在确认目标仓库存。", hold=True, price_verified=now)
        if collect is not None:
            collect.append((job,item,active,sizes,card_observed))
        else:
            _check_warehouse(store, job, item, active, sizes, card_observed)


@wb_ops.inventory_operation
def _check_warehouse(store, job, item, active, sizes, card_observed, combined=None):
    wid = item["warehouse"]
    job["bucket"] = "warehouse"
    if combined is None and wid not in {w["id"] for w in warehouses(store)}:
        _save(job, "review", "所选 FBS 仓库已不可用。", None)
        return
    job["bucket"] = "stocks"
    stock_observed = int(time.time())
    quantities = _inventory(store, wid, sizes) if combined is None else {
        s:combined[0][s] for s in sizes if s in combined[0]}
    target = item["stock"]
    if len(quantities) == len(sizes) and all(quantities[s] == target for s in sizes):
        detail = "已核实 WB 商品卡、媒体、各规格人民币原价，以及所选 FBS 仓各规格库存 {}。".format(target)
        try:
            with closing(shared.db()) as c:
                catalog_ready = (
                    c.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                    AND name IN ('catalog_cards','catalog_readings','catalog_sync')""").fetchone()[0]
                    == 3
                )
            if catalog_ready:
                catalog_cache.remember(store["id"], [active], False, card_observed)
                catalog_cache.put(store["id"], "stock:" + str(wid), quantities, stock_observed)
        except sqlite3.Error as exc:
            detail += " 商品页缓存暂未同步：" + shared.short_error(exc)
        _save(
            job,
            "done",
            detail,
            None,
        )
    elif job["phase"] == "read_stock":
        requested = {s: target for s in sizes}
        _wait(job, "已提交库存，仅回查，不重复写入。" + wb_ops._stock_difference(requested, quantities), 15)
    elif any(quantities.values()):
        _save(job, "review", "该仓已有不同的非零库存，已停止初始化。", None)
    elif quantities and len(quantities) != len(sizes):
        _save(job, "stock", "WB 仅返回部分规格，暂缓首次入仓，等待完整数据。", 90, empty_at=0)
    elif not quantities and (not job["empty_at"] or int(time.time()) - job["empty_at"] < EMPTY_RECHECK):
        _save(
            job,
            "stock",
            "本次新卡在目标仓尚无库存记录，正在二次确认后首次入仓。",
            EMPTY_RECHECK,
            empty_at=job["empty_at"] or int(time.time()),
        )
    else:
        with closing(shared.db()) as c:
            # Never overwrite a manual change, including a deliberate zero.
            manual = c.execute("""SELECT 1 FROM catalog_stock_checks h
                JOIN catalog_stock_targets t ON t.receipt=h.receipt
                WHERE h.store_id=? AND h.warehouse=? AND t.sent=1 AND t.state<>'refused'
                AND t.cid IN (""" + ",".join("?" for _ in sizes) + ") LIMIT 1",
                (store["id"], wid, *sizes)).fetchone()
        if manual or catalog_cache.protected_stock_rows(store["id"],wid,sizes):
            _save(job, "review", "所选规格已有库存或人工操作记录，已停止首次入仓，请按 WB 实际库存核对。", None)
            return
        if combined is not None:
            combined[1].append((job,item,sizes))
            return
        _send(
            job,
            store,
            "marketplace",
            "/api/v3/stocks/{}".format(wid),
            "PUT",
            {"stocks": [{"chrtId": s, "amount": target} for s in sizes]},
            "read_stock",
            "stock",
            "已提交 FBS 库存，等待逐规格回读。",
            stock_guard=item,
        )


def _step(job):
    item = json.loads(job["intent"])
    store = _bound_store([job])
    if not store:
        return
    phase = job["phase"]
    if phase == "prepare":
        _prepare(job, store, item)
        return
    if phase in ("stock", "read_stock"):
        _stock_step(job, store, item)
        return
    job["bucket"] = "cards"
    cards = list(wb_ops._matches(store, item["vendor"], "vendorCode"))
    if not cards:
        if next(wb_ops._matches(store, item["vendor"], "vendorCode", True), None):
            _save(job, "review", "该货号已在 WB 回收站，已停止自动上架。", None)
            return
        if phase == "card":
            job["bucket"] = "draft"
            error = _draft_error(store, item["vendor"], job["step_at"])
            if error:
                _save(job, "rejected", "WB 建卡失败：" + error, None)
                return
        _wait(job, "等待 WB 显示本次提交的商品卡和条码。", 90)
        return
    card = cards[0]
    sizes = _owned_sizes(card, json.loads(job["barcodes"]))
    if len(cards) != 1 or not sizes or (job["nm"] and job["nm"] != card.get("nmID")):
        _save(job, "review", "WB 此货号的商品或规格条码与本次提交不一致，已停止写入。", None)
        return
    nm = wb_ops._number(card.get("nmID"), "WB 商品编号")
    if phase == "card":
        _save(job, "media", "已通过本次生成的条码核实商品，准备上传主图及附图。", nm=nm)
    elif phase in ("media", "read_media"):
        if _media_ready(item, card) and phase == "read_media":
            exact = all(url in p.values() for p, url in zip(card["photos"], item["media"]))
            exact = exact and (not item["video"] or card.get("video") == item["media"][-1])
            if job["media_ack"] or exact:
                # Reuse this live, barcode-verified card in the scheduler. Stock
                # dispatch still checks the active card and media again.
                handoff = job.get("batch",False)
                _save(job, "price", "已回读媒体数量，等待 WB 返回各规格原价。",hold=handoff)
                if handoff and _verified_price(job,store,item,nm,sizes):
                    _save(job,"stock","已核实媒体及规格原价，准备初始化原仓库存。",price_verified=int(time.time()))
            else:
                _save(job, "read_media", "媒体请求缺少成功回执，WB 已转换的媒体地址无法匹配本次提交。", None)
        elif phase == "read_media":
            _wait(
                job,
                "WB 已回读图片 {}/{} 张{}，等待媒体处理完成。".format(
                    len(card.get("photos") or []), item["photos"],
                    ("，视频已返回" if card.get("video") else "，视频未返回") if item["video"] else ""
                ),
            )
        elif card.get("photos") or card.get("video"):
            _save(job, "review", "商品卡在上传前已有媒体，已停止覆盖。", None)
        else:
            _send(
                job,
                store,
                "content",
                "/content/v3/media/save",
                "POST",
                {"nmId": nm, "data": item["media"]},
                "read_media",
                "media",
                "已按主图、附图顺序提交媒体，等待 WB 处理。",
            )
    elif phase == "price" and _verified_price(job, store, item, nm, sizes):
        _save(
            job,
            "stock",
            "已按 WB 规格编号回读全部人民币原价，准备初始化所选仓库库存。",
            price_verified=int(time.time()),
        )


def queue_status(store):
    """Report only this connection's outstanding steps, without sending any WB requests."""
    sid = store["id"]
    now = int(time.time())
    with closing(shared.db()) as c:
        counts = dict(c.execute("""SELECT d.phase,count(*) FROM listings l JOIN direct_listings d ON l.id=d.id
            WHERE l.store_id=? AND d.revision=? AND d.due IS NOT NULL GROUP BY d.phase""",
            (sid, store["connection_version"])))
        waits = dict(c.execute("""SELECT bucket,retry_at FROM direct_listing_backoff
            WHERE store_id=? AND retry_at>?""", (sid, now)))
        review = c.execute("""SELECT count(*) FROM listings l JOIN direct_listings d ON l.id=d.id
            WHERE l.store_id=? AND d.revision=? AND l.stage='待复核'""", (sid,store["connection_version"])).fetchone()[0]
    return {"serverTime": now, "counts": counts, "waits": waits, "review": review}


def _send_group(store, entries, wid=None):
    # Reserve each item's readback before a single network write. Ambiguous results stay read-only.
    creating = wid is None
    area,path,method = (("content","/content/v2/cards/upload","POST") if creating else
                        ("marketplace","/api/v3/stocks/{}".format(wid),"PUT"))
    phase,prior = ("card","prepare") if creating else ("read_stock","stock")
    detail = "已合批提交建卡，等待核对货号及条码。" if creating else "已合批提交首次入仓，等待逐规格回读。"
    armed,values = [],[]
    for job,payload,guard in entries:
        if _save(job,phase,detail,delay=30,hold=True,**guard):
            armed.append((job,payload))
            values.extend(payload)
    if not armed:
        return
    body = values if creating else {"stocks":values}
    try:
        reply = wb_ops.wb(store,area,path,method=method,body=body,retry_rate=False)
        if isinstance(reply,dict) and reply.get("error") is True:
            raise shared.WBError(reply.get("errorText") or reply.get("message") or "WB 返回业务错误",business=True)
    except shared.WBError as exc:
        for job,payload in armed:
            if creating and exc.business and len(armed)>1 and exc.status!=429 and "used up your daily limit" not in str(exc).casefold():
                _wait(job,"WB 返回批次异常，按货号及新条码分别核验。"+shared.short_error(exc))
            else:
                _rejection(job,store,exc,phase,prior,body,detail)
        return
    for job,_ in armed:
        _save(job,phase,detail,15 if creating else 5)


def _create_group(store, ready):
    if not _reserve_slot(store):
        for job,_,_ in ready:
            _save(job,"prepare","等待下一批建卡。",7)
        return
    count = sum(len(item["sizes"]) for _,item,_ in ready)
    for job,_,_ in ready:
        job["bucket"] = "barcode"
    response = wb_ops.wb(store,"content","/content/v2/barcodes",method="POST",body={"count":count},retry_rate=False)
    codes = wb_ops._rows(response,"data")
    if len(codes)!=count or any(not isinstance(c,str) or not c for c in codes) or len(set(codes))!=count:
        raise ValueError("本批条码缺失或重复，未发送建卡请求。")
    pos,total,entries = 0,0,[]
    for job,item,attrs in ready:
        group = codes[pos:pos+len(item["sizes"])]
        pos += len(group)
        sizes = [dict(size,skus=[code]) for size,code in zip(item["sizes"],group)]
        variant = {k:item[k] for k in ("title","description","dimensions")}
        variant.update(vendorCode=item["vendor"],sizes=sizes,characteristics=attrs)
        payload = [{"subjectID":item["subject"],"variants":[variant]}]
        total += len(json.dumps(payload).encode()) + 2
        if total>9_900_000:
            if not entries:
                _save(job,"rejected","单商品建卡请求超过体积限制，请减少商品属性。",None)
            break
        entries.append((job,payload,{"barcodes":group}))
    if entries:
        _send_group(store,entries)


def _warehouse_group(store,ready):
    wid = ready[0][1]["warehouse"]
    for job,*_ in ready:
        job["bucket"] = "warehouse"
    if wid not in {w["id"] for w in warehouses(store)}:
        for job,*_ in ready:
            _save(job,"review","所选 FBS 仓库已不可用。",None)
        return
    ids = [cid for _,_,_,sizes,_ in ready for cid in sizes]
    if len(set(ids))!=len(ids):
        raise ValueError("商品之间出现相同的规格编号，已暂停写入。")
    with ExitStack() as stack:
        for job,*_ in ready:
            job["bucket"] = "stocks"
            stack.enter_context(wb_ops._withdraw_lock(store["id"],job["nm"]))
        readings = _inventory(store,wid,ids)
        requests = []
        for entry in ready:
            _check_warehouse(store,*entry,combined=(readings,requests))
        if requests:
            _send_group(store,[(job,[{"chrtId":cid,"amount":item["stock"]} for cid in sizes],
                                {"stock_guard":item}) for job,item,sizes in requests],wid)


def _bulk(jobs,lease):
    sid = jobs[0]["store_id"]
    creating = jobs[0]["phase"]=="prepare"
    started = time.monotonic()
    ready = []
    try:
        store = _bound_store(jobs)
        if not store:
            return
        for job in jobs:
            # Yield to urgent writes and other shop phases when individual WB lookups run slowly.
            if time.monotonic()-started>25:
                break
            item = json.loads(job["intent"])
            try:
                if creating:
                    attrs = _check_create(job,store,item)
                    if attrs is not None:
                        ready.append((job,item,attrs))
                else:
                    _stock_step(job,store,item,ready)
            except shared.WBError as exc:
                if exc.status==429:
                    _cooldown(sid,job.get("bucket","cards"),max(60,exc.retry_after))
                    _wait(job,shared.short_error(exc),max(60,exc.retry_after))
                    break
                _wait(job,shared.short_error(exc),60)
            except ValueError as exc:
                if creating and job.get("bucket")=="subject":
                    _save(job,"rejected",shared.short_error(exc),None)
                else:
                    _wait(job,shared.short_error(exc),60)
        if not ready:
            return
        with closing(shared.db()) as db:
            if not db.execute("""SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL AND connection_version=?
                                 AND readonly=0 AND expires>?""",(sid,store["connection_version"],int(time.time()))).fetchone():
                return
        if creating:
            _create_group(store,ready)
        else:
            _warehouse_group(store,ready)
    except Exception as exc:
        delay = max(60,getattr(exc,"retry_after",0))
        if getattr(exc,"status",0)==429:
            _cooldown(sid,(ready[0][0] if ready else jobs[0]).get("bucket","cards"),delay)
        for job in jobs:
            try:
                _wait(job,shared.short_error(exc),delay)
            except LeaseLost:
                pass
    finally:
        with closing(shared.db()) as db,db:
            db.execute("UPDATE direct_listings SET lease='',lease_until=0 WHERE lease=?",(lease,))


def run_one(batch=False):
    now = int(time.time())
    lease = secrets.token_hex(16)
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        selected = c.execute(
            """WITH backed_up AS (
                SELECT l.store_id FROM direct_listings d INDEXED BY direct_listing_ready
                CROSS JOIN listings l ON l.id=d.id
                WHERE d.due IS NOT NULL AND d.phase IN ('media','read_media','price','stock','read_stock')
                GROUP BY l.store_id HAVING count(*)>=40
            )
            SELECT d.id FROM direct_listings d INDEXED BY direct_listing_ready CROSS JOIN listings l ON l.id=d.id
            LEFT JOIN direct_listing_limits x ON x.store_id=l.store_id
            WHERE d.due<=:now AND d.lease_until<=:now AND COALESCE(x.retry_at,0)<=:now
              AND (d.phase<>'prepare' OR (COALESCE(x.next_create,0)<=:now AND l.store_id NOT IN
                   (SELECT store_id FROM backed_up WHERE store_id IN (SELECT store_id FROM direct_listing_backoff
                    WHERE bucket='media' AND retry_at>:now))))
              AND l.store_id NOT IN (SELECT o.store_id FROM direct_listings busy JOIN listings o ON o.id=busy.id
                                   WHERE busy.lease_until>0 AND busy.lease_until>:now)
              AND NOT EXISTS(SELECT 1 FROM direct_listing_backoff b WHERE b.store_id=l.store_id AND b.retry_at>:now AND (
                  b.bucket='cards' OR (b.bucket IN ('subject','barcode','create') AND d.phase='prepare')
                  OR (b.bucket='warehouse' AND d.phase IN ('prepare','stock','read_stock'))
                  OR (b.bucket='stocks' AND d.phase IN ('stock','read_stock'))
                  OR (b.bucket='media' AND d.phase='media') OR (b.bucket='draft' AND d.phase='card')
                  OR (b.bucket='prices' AND d.quote_at<=:quote_cutoff
                      AND (d.phase='price' OR (d.phase='stock' AND d.price_verified<=:verified_cutoff)))))
            ORDER BY COALESCE(x.last_dispatch,0),
              CASE WHEN d.phase IN ('read_stock','stock') THEN 0
                   WHEN d.phase='media' AND COALESCE(x.since_media,0)>=2 THEN 1
                   WHEN d.phase='prepare' AND COALESCE(x.since_prepare,0)>=4
                        AND l.store_id NOT IN (SELECT store_id FROM backed_up) THEN 1
                   WHEN d.phase IN ('price','read_media') THEN 2
                   WHEN d.phase='prepare' THEN 4 ELSE 3 END,
              d.due,d.id LIMIT 1""",
            {"now": now, "quote_cutoff": now - QUOTE_TTL, "verified_cutoff": now - PRICE_RECHECK},
        ).fetchone()
        if not selected:
            return False
        row = c.execute(
            """SELECT d.*,l.store_id,l.nm FROM direct_listings d JOIN listings l ON l.id=d.id
                           WHERE d.id=?""",
            (selected["id"],),
        ).fetchone()
        c.execute(
            """INSERT INTO direct_listing_limits(store_id,last_dispatch,since_prepare,since_media)
            VALUES(?,(SELECT COALESCE(MAX(last_dispatch),0)+1 FROM direct_listing_limits),?,?)
            ON CONFLICT(store_id) DO UPDATE SET last_dispatch=excluded.last_dispatch,
              since_media=CASE WHEN excluded.since_media=0 THEN 0 ELSE min(2,since_media+1) END,
              since_prepare=CASE WHEN excluded.since_prepare=0 THEN 0 ELSE min(4,since_prepare+1) END""",
            (row["store_id"], int(row["phase"] != "prepare"),int(row["phase"] != "media")),
        )
        c.execute(
            "UPDATE direct_listings SET lease=?,lease_until=? WHERE id=?", (lease, now + 180, row["id"])
        )
        peers = []
        if batch and row["phase"] in ("prepare","stock","read_stock"):
            create = row["phase"]=="prepare"
            first = json.loads(row["intent"])
            units = len(first["sizes"])
            for other in c.execute("""SELECT d.*,l.store_id,l.nm FROM direct_listings d JOIN listings l ON l.id=d.id
                    WHERE l.store_id=? AND d.revision=? AND d.due<=? AND d.lease_until<=? AND d.phase=?
                    ORDER BY d.due,d.id LIMIT ?""",
                    (row["store_id"],row["revision"],now,now,row["phase"],49 if create else 300)):
                product = json.loads(other["intent"])
                if not create and product["warehouse"]!=first["warehouse"]:
                    continue
                units += len(product["sizes"])
                if units>1000:
                    break
                peers.append(dict(other,lease=lease))
                if not create and units>=100:
                    break
            c.executemany("UPDATE direct_listings SET lease=?,lease_until=? WHERE id=?",
                          [(lease,now+180,p["id"]) for p in peers])
    job = dict(row, lease=lease, batch=batch)
    if peers:
        _bulk([job]+peers,lease)
        return True
    try:
        _step(job)
    except LeaseLost:
        pass
    except Exception as exc:
        delay = max(60, getattr(exc, "retry_after", 0))
        status = getattr(exc, "status", None)
        if status == 429:
            _cooldown(job["store_id"], job.get("bucket", "cards"), delay)
            _save(job, job["phase"], "{}；{} 秒后继续核验。".format(shared.short_error(exc), delay), delay)
        elif (
            job["phase"] == "prepare"
            and isinstance(exc, ValueError)
            and status not in (0, 429)
            and (status is None or status < 500)
        ):
            _save(job, "rejected", shared.short_error(exc), None)
        else:
            _wait(job, shared.short_error(exc), delay)
    return True


def tick():
    global _running
    with _worker:
        if _running >= MAX_SHOPS:
            return
        with closing(shared.db()) as c:
            _apply_renewals(c,int(time.time()))
            count = len(
                c.execute(
                    """SELECT DISTINCT l.store_id FROM direct_listings d JOIN listings l ON l.id=d.id
                WHERE d.due<=? AND d.lease_until<=? LIMIT ?""",
                    (int(time.time()), int(time.time()), MAX_SHOPS),
                ).fetchall()
            )
        count = max(0, count - _running)
        _running += count

    def drain():
        global _running
        try:
            for _ in range(64):
                if not run_one(batch=True):
                    break
        except Exception as exc:
            shared.event("WB 直接上架", shared.short_error(exc), level="error")
        finally:
            with _worker:
                _running -= 1

    for _ in range(count):
        threading.Thread(target=drain, daemon=True, name="wb-listing").start()


def recheck(listing_id, store_id):
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """SELECT d.*,l.detail FROM direct_listings d JOIN listings l ON l.id=d.id
                           WHERE d.id=? AND l.store_id=?""",
            (listing_id, store_id),
        ).fetchone()
        if not row:
            return None
        if row["phase"] in ("skip", "rejected", "done", "review"):
            return {"ok": True, "message": row["detail"]}
        # Never rewind an armed write to its sending phase. Manual checks expedite reads only.
        now = int(time.time())
        if row["lease_until"] <= now and (
            row["due"] is None or row["phase"] in ("card", "read_media", "price", "read_stock")
        ):
            c.execute("UPDATE direct_listings SET due=? WHERE id=?", (now, listing_id))
    return {"ok": True, "message": "服务器将在下一轮继续核验本店的上架记录。"}
