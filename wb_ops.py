"""WB listing, communication and rights-holder case operations."""

from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from math import ceil
from functools import wraps
import os
from sqlite3 import IntegrityError
from threading import Lock, RLock
import time
from time import monotonic, sleep
from urllib.parse import urlencode

import shared
from shared import WBError, db, short_error, wb as _call_wb


_action_lock = RLock()
_inventory_locks = defaultdict(RLock)


def inventory_operation(fn):
    @wraps(fn)
    def serialized(store, *args, **kwargs):
        with _inventory_locks[store["id"]]:
            return fn(store, *args, **kwargs)
    return serialized


_rate_lock = Lock()
_next_request = {}
_limited_until = {}
_msg_cache_lock = Lock()
_msg_cache = {}
_MSG_CACHE_TTL = 45
_IMAGE_HIT_TTL = 24 * 3600
_IMAGE_MISS_TTL = 3600


def wb(store, area, path, method="GET", body=None, *, retry_rate=True):
    key = (store["id"], area)
    # The same store's listing, sync, discount and interactive traffic must observe
    # a shared retry deadline. A media cap must not freeze reads of product cards.
    bucket = ("prices" if area == "prices" else
              "stocks" if area == "marketplace" and path.startswith("/api/v3/stocks/") else
              "media" if area == "content" and path == "/content/v3/media/save" else None)
    gate = (store["id"], store.get("connection_version"), bucket)
    interval = (
        1.1
        if store["sandbox"]
        else {"prices": 0.65, "calendar": 0.65, "content": 0.62, "feedback": 0.35, "marketplace": 0.21}[area]
    )
    for attempt in range(2):
        with _rate_lock:
            now = monotonic()
            wait = ceil(_limited_until.get(gate, 0) - now)
            if wait > 0:
                raise WBError("WB 接口限流，预计 {} 秒后可重试。".format(wait), 429, wait)
            start = max(now, _next_request.get(key, 0))
            _next_request[key] = start + interval
        if start > now:
            sleep(start - now)
            with _rate_lock:
                wait = ceil(_limited_until.get(gate, 0) - monotonic())
                if wait > 0:
                    raise WBError("WB 接口限流，预计 {} 秒后可重试。".format(wait), 429, wait)
        try:
            return _call_wb(store, area, path, method=method, body=body)
        except WBError as exc:
            if bucket and exc.status == 429 and exc.retry_after > 0:
                with _rate_lock:
                    _limited_until[gate] = max(_limited_until.get(gate, 0), monotonic() + exc.retry_after)
            # Retry only an explicit throttle. Never replay an ambiguous upload,
            # or keep a user's confirmed price waiting across a long cooldown.
            maximum = 3 if path == "/api/v2/upload/task" else 8
            if exc.status != 429 or not retry_rate or attempt or exc.retry_after > maximum:
                raise
            sleep(max(interval, exc.retry_after))


@contextmanager
def _connection():
    conn = db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_ops():
    with _connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reply_templates (
                id INTEGER PRIMARY KEY, store_id TEXT NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL,
                UNIQUE(store_id,kind,name)
            );
            CREATE TABLE IF NOT EXISTS rights_cases (
                id INTEGER PRIMARY KEY, store_id TEXT NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
                case_no TEXT NOT NULL, nm_id INTEGER NOT NULL, reply_text TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open', detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                submitted_at TEXT,
                UNIQUE(store_id,case_no,nm_id)
            );
            CREATE TABLE IF NOT EXISTS product_images (
                store_id TEXT NOT NULL, nm_id INTEGER NOT NULL, image_url TEXT NOT NULL,
                updated INTEGER NOT NULL, PRIMARY KEY(store_id, nm_id)
            );
        """
        )
        conn.execute("BEGIN IMMEDIATE")
        if "submitted_at" not in {row["name"] for row in conn.execute("PRAGMA table_info(rights_cases)")}:
            conn.execute("ALTER TABLE rights_cases ADD COLUMN submitted_at TEXT")
    import rights_auto
    rights_auto.init()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _number(value, label):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit() or int(value) <= 0:
        raise ValueError(label + "必须是正整数")
    return int(value)


def _string(value, label, maximum, minimum=1):
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
        raise ValueError("{}需为 {} 至 {} 个字符".format(label, minimum, maximum))
    return value.strip()


def _query(path, **params):
    return path + "?" + urlencode(params)


def _ok(response):
    if isinstance(response, dict) and response.get("error"):
        raise ValueError("WB 返回错误：" + str(response.get("errorText") or "请求未成功")[:350])
    return response


def _rows(response, key):
    if not isinstance(response, dict) or not isinstance(response.get(key), list):
        raise ValueError("WB 返回数据缺少 " + key + " 列表")
    return response[key]


def _card(card):
    variants = [
        {"chrtId": size.get("chrtID") or size.get("chrtId"), "skus": size.get("skus") or []}
        for size in card.get("sizes") or []
    ]
    first = next(iter(card.get("photos") or []), {})
    return {
        "nmId": card["nmID"],
        "vendorCode": card.get("vendorCode", ""),
        "title": card.get("title", ""),
        "photo": next((first[k] for k in ("big", "c516x688", "tm", "c246x328", "hq", "square") if first.get(k)), ""),
        "variants": variants,
    }


def _page(store, search, limit, cursor=None, trash=False):
    position = dict(cursor or {})
    position["limit"] = max(1, min(int(limit), 100))
    filters = {"textSearch": str(search)} if search else {}
    if not trash:
        filters["withPhoto"] = -1
    path = "/content/v2/get/cards/" + ("trash" if trash else "list")
    data = _ok(
        wb(
            store,
            "content",
            path,
            method="POST",
            body={"settings": {"cursor": position, "filter": filters}},
        )
    )
    cards = _rows(data, "cards")
    date_key = "trashedAt" if trash else "updatedAt"
    out = data.get("cursor") or {}
    more = None
    if len(cards) >= position["limit"]:
        if not out.get(date_key) or not out.get("nmID"):
            raise ValueError("WB 未返回完整的商品分页游标")
        more = {date_key: out[date_key], "nmID": out["nmID"]}
    return cards, more


def products(store, search="", limit=100, cursor=None):
    cards, more = _page(store, search, limit, cursor)
    return {"items": [_card(c) for c in cards], "cursor": more}


def _matches(store, query, field, trash=False):
    cursor = None
    visited = set()
    while True:
        cards, cursor = _page(store, query, 100, cursor, trash)
        for item in cards:
            if str(item.get(field)) == str(query):
                yield item
        if not cursor:
            return
        marker = tuple(cursor.items())
        if marker in visited:
            raise ValueError("WB 返回了重复的商品分页游标，无法确认匹配结果")
        visited.add(marker)


def exact_product(store, vendor_code):
    code = _string(vendor_code, "卖家货号", 512)
    matched = {}
    for card in _matches(store, code, "vendorCode"):
        matched[card["nmID"]] = card
        if len(matched) > 1:
            raise ValueError("本店有多个商品精确匹配该货号，请按 WB 商品编号核对")
    if not matched:
        raise ValueError("本店尚未查到与该货号精确匹配的商品")
    return _card(next(iter(matched.values())))


def _by_id(store, nm_id, trash=False):
    return next(_matches(store, nm_id, "nmID", trash), None)


def _price(store, nm_id):
    path = _query("/api/v2/list/goods/filter", filterNmID=nm_id, limit=1)
    data = _ok(wb(store, "prices", path))
    return next((x for x in _rows(data.get("data") or {}, "listGoods") if x.get("nmID") == nm_id), None)


def _discount_result(status, task, nm_id, detail, current=None):
    return {"status": status, "task_id": task, "nmId": nm_id, "detail": detail, "discount": current}


def discount(store, nm_id, percent=49):
    nm_id = _number(nm_id, "商品编号")
    if int(percent) != 49:
        raise ValueError("本工作台的上架卖家折扣为 49%")
    with _action_lock:
        price = _price(store, nm_id)
        if price and price.get("discount") == 49:
            return _discount_result("applied", None, nm_id, "已核对商品当前卖家折扣为 49%", 49)
        if not price:
            return _discount_result("pending", None, nm_id, "价格接口尚未查到本店该商品，请稍后重新提交")
        data = _ok(
            wb(
                store,
                "prices",
                "/api/v2/upload/task",
                method="POST",
                body={"data": [{"nmID": nm_id, "discount": 49}]},
            )
        )
        task = (data.get("data") or {}).get("id")
        if not task:
            raise ValueError("WB 未返回折扣任务编号，请先核对商品折扣再重试")
        return _discount_result("pending", task, nm_id, "WB 已接收，等待任务和商品折扣回查")


def check_discount(store, nm_id, task_id):
    nm_id = _number(nm_id, "商品编号")
    task = _number(task_id, "折扣任务编号")
    try:
        history = _ok(wb(store, "prices", _query("/api/v2/history/tasks", uploadID=task)))
        meta = history.get("data") or {}
    except WBError as exc:
        if exc.status != 404:
            raise
        meta = {}
    if not meta:
        try:
            buffered = _ok(wb(store, "prices", _query("/api/v2/buffer/tasks", uploadID=task)))
            meta = buffered.get("data") or {}
        except WBError as exc:
            if exc.status != 404:
                raise
        if not meta:
            return _discount_result(
                "pending", task, nm_id, "WB 尚未返回该任务的处理记录，稍后按原任务编号复查"
            )
    state = meta.get("status")
    if meta.get("uploadID") not in (None, task):
        raise ValueError("WB 返回的折扣任务编号不匹配")
    if state == 4:
        return _discount_result("failed", task, nm_id, "WB 已取消该任务")
    if state not in (3, 5, 6):
        return _discount_result("pending", task, nm_id, "等待 WB 处理折扣任务")
    path = _query("/api/v2/history/goods/task", uploadID=task, limit=1000, offset=0)
    detail = _ok(wb(store, "prices", path))
    rows = [r for r in _rows(detail.get("data") or {}, "historyGoods") if r.get("nmID") == nm_id]
    if not rows:
        return _discount_result("pending", task, nm_id, "任务已有结果，尚未读到该商品的处理明细")
    errors = [
        r.get("errorText") or "WB 未应用折扣" for r in rows if r.get("errorText") or r.get("status") == 3
    ]
    if errors or state == 6:
        return _discount_result(
            "failed", task, nm_id, "；".join(dict.fromkeys(errors)) or "WB 返回全部商品处理失败"
        )
    if any(r.get("status") != 2 or r.get("discount") != 49 for r in rows):
        return _discount_result("pending", task, nm_id, "尚未确认该商品已按 49% 处理")
    price = _price(store, nm_id)
    current = price.get("discount") if price else None
    if current != 49:
        return _discount_result("pending", task, nm_id, "任务已处理，商品折扣等待读回", current)
    return _discount_result("applied", task, nm_id, "任务明细及商品当前卖家折扣已核对", current)


def _kind(kind):
    if kind not in ("feedback", "question"):
        raise ValueError("消息类型应为 feedback 或 question")
    return kind


def templates(store):
    with _connection() as conn:
        rows = conn.execute(
            "SELECT id,kind,name,text FROM reply_templates WHERE store_id=? ORDER BY kind,name",
            (store["id"],),
        )
        return [dict(row) for row in rows]


def save_template(store, kind, name, text, template_id=None):
    values = (_kind(kind), _string(name, "模板名称", 100), _string(text, "模板内容", 5000, 2))
    with _connection() as conn:
        old = conn.execute(
            "SELECT id FROM reply_templates WHERE kind=? AND name=? AND store_id=?",
            (values[0], values[1], store["id"]),
        ).fetchone()
        if old and str(old["id"]) != str(template_id):
            raise ValueError("本店该消息类型已有同名模板")
        if template_id is None:
            item = conn.execute(
                "INSERT INTO reply_templates(kind,name,text,store_id) VALUES(?,?,?,?)",
                values + (store["id"],),
            )
            template_id = item.lastrowid
        else:
            item = conn.execute(
                "UPDATE reply_templates SET kind=?,name=?,text=? WHERE store_id=? AND id=?",
                values + (store["id"], template_id),
            )
            if item.rowcount != 1:
                raise ValueError("本店无此模板")
    return {"id": int(template_id), "kind": values[0], "name": values[1], "text": values[2]}


def delete_template(store, template_id):
    with _connection() as conn:
        item = conn.execute(
            "DELETE FROM reply_templates WHERE store_id=? AND id=?", (store["id"], template_id)
        )
        if item.rowcount != 1:
            raise ValueError("本店无此模板")
    return {"deleted": True}


def _card_thumb(card):
    first = next(iter((card or {}).get("photos") or []), {})
    if not isinstance(first, dict):
        return ""
    return first.get("c246x328") or first.get("c516x688") or first.get("big") or first.get("tm") or ""


def resolve_product_images(store, nm_ids):
    """Return {nm_id: image_url} using SQLite cache, local order images, then WB Content API."""
    sid = str(store["id"])
    clean_ids = []
    for raw in nm_ids or ():
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in clean_ids:
            clean_ids.append(n)
    if not clean_ids:
        return {}
    now = int(time.time())
    result = {}
    missing = []
    placeholders = ",".join("?" for _ in clean_ids)
    with _connection() as conn:
        cached = {
            r["nm_id"]: (r["image_url"], r["updated"])
            for r in conn.execute(
                f"SELECT nm_id,image_url,updated FROM product_images WHERE store_id=? AND nm_id IN ({placeholders})",
                (sid, *clean_ids),
            )
        }
        for nm in clean_ids:
            if nm in cached:
                url, upd = cached[nm]
                ttl = _IMAGE_HIT_TTL if url else _IMAGE_MISS_TTL
                if now - upd < ttl:
                    result[nm] = url
                    continue
            missing.append(nm)
        if missing and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_orders'"
        ).fetchone():
            m_ph = ",".join("?" for _ in missing)
            order_imgs = {
                int(r["nm_id"]): r["image_url"]
                for r in conn.execute(
                    f"""SELECT nm_id,image_url FROM wb_orders
                        WHERE store_id=? AND image_url<>'' AND nm_id IN ({m_ph})
                        GROUP BY nm_id""",
                    (sid, *[str(x) for x in missing]),
                )
                if str(r["nm_id"]).isdigit()
            }
            if order_imgs:
                conn.executemany(
                    "INSERT OR REPLACE INTO product_images(store_id,nm_id,image_url,updated) VALUES(?,?,?,?)",
                    [(sid, nm, url, now) for nm, url in order_imgs.items()],
                )
                result.update(order_imgs)
                missing = [nm for nm in missing if nm not in order_imgs]
    if missing and (store.get("sandbox") or (int(store.get("scopes") or 0) & (1 << 1))):
        fetched = []
        for nm in missing[:15]:
            url = ""
            try:
                card = _by_id(store, nm, trash=False) or _by_id(store, nm, trash=True)
                url = _card_thumb(card)
            except Exception:
                continue
            result[nm] = url
            fetched.append((sid, nm, url, now))
        if fetched:
            with _connection() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO product_images(store_id,nm_id,image_url,updated) VALUES(?,?,?,?)",
                    fetched,
                )
    return {nm: url for nm, url in result.items() if url}


def product_image_url(store, nm_id):
    nm = _number(nm_id, "商品编号")
    return resolve_product_images(store, [nm]).get(nm, "")


def invalidate_message_cache(store_id=None):
    with _msg_cache_lock:
        if store_id is None:
            _msg_cache.clear()
        else:
            for key in [k for k in _msg_cache if k[0] == str(store_id)]:
                _msg_cache.pop(key, None)


def _buyer_photos(entry):
    out = []
    for p in entry.get("photoLinks") or ():
        if isinstance(p, dict):
            full = p.get("fullSize") or p.get("miniSize") or ""
            mini = p.get("miniSize") or p.get("fullSize") or ""
            if full:
                out.append({"full": full, "mini": mini})
    return out


def messages(
    store,
    kind,
    answered=False,
    limit=50,
    skip=0,
    date_to=None,
    date_from=None,
    *,
    include_images=False,
):
    key = _kind(kind) + "s"
    path = _query(
        "/api/v1/" + key,
        isAnswered=str(bool(answered)).lower(),
        take=min(_number(limit, "每页条数"), 100),
        skip=max(0, int(skip)),
        order="dateDesc",
        **({"dateTo": int(date_to)} if date_to is not None else {}),
        **({"dateFrom": int(date_from)} if date_from is not None else {}),
    )
    result = _ok(wb(store, "feedback", path))
    data = result.get("data") or {}
    items = []
    for entry in _rows(data, key):
        product = entry.get("productDetails") or {}
        items.append(
            {
                "id": entry["id"],
                "storeId": store["id"],
                "storeName": store.get("name", ""),
                "readonly": bool(store.get("readonly")),
                "kind": kind,
                "text": entry.get("text") or "",
                "pros": entry.get("pros") or "",
                "cons": entry.get("cons") or "",
                "rating": entry.get("productValuation"),
                "date": entry.get("createdDate") or "",
                "title": product.get("productName") or "",
                "article": product.get("supplierArticle") or "",
                "size": product.get("size") or "",
                "color": entry.get("color") or "",
                "nmId": product.get("nmId"),
                "imageUrl": "",
                "buyerPhotos": _buyer_photos(entry),
                "answer": (entry.get("answer") or {}).get("text") or "",
                "state": entry.get("state") or "",
            }
        )
    if include_images and items:
        img_map = resolve_product_images(store, [it["nmId"] for it in items if it.get("nmId")])
        for it in items:
            if it.get("nmId") in img_map:
                it["imageUrl"] = img_map[it["nmId"]]
    return {"items": items, "unanswered": data.get("countUnanswered")}


def _cached_store_messages(store, kind, answered, limit=50, skip=0, refresh=False):
    cache_key = (str(store["id"]), kind, bool(answered), int(limit), int(skip))
    now = monotonic()
    if not refresh:
        with _msg_cache_lock:
            hit = _msg_cache.get(cache_key)
            if hit and now - hit[0] < _MSG_CACHE_TTL:
                return {
                    "items": [dict(x) for x in hit[1]["items"]],
                    "unanswered": hit[1]["unanswered"],
                }
    data = messages(store, kind, answered=answered, limit=limit, skip=skip, include_images=False)
    with _msg_cache_lock:
        if len(_msg_cache) > 400:
            _msg_cache.clear()
        _msg_cache[cache_key] = (monotonic(), data)
    return {"items": [dict(x) for x in data["items"]], "unanswered": data["unanswered"]}


def all_messages(
    stores_list,
    kind,
    answered=False,
    page=1,
    page_size=30,
    search="",
    rating=None,
    refresh=False,
):
    kind = _kind(kind)
    page = max(1, int(page))
    page_size = max(1, min(50, int(page_size)))
    term = str(search or "").strip().lower()
    star_filter = int(rating) if str(rating or "").isdigit() and 1 <= int(rating) <= 5 else None
    eligible = [
        s
        for s in stores_list
        if s.get("sandbox") or (int(s.get("scopes") or 0) & (1 << 7))
    ]
    per_store_take = 50 if len(eligible) <= 15 else 25
    merged = []
    store_counts = {}
    unanswered_total = 0
    errors = []

    def fetch_one(meta):
        try:
            full = meta if "token" in meta else shared.store(meta["id"])
            res = _cached_store_messages(full, kind, answered, limit=per_store_take, skip=0, refresh=refresh)
            return meta, res, None
        except Exception as exc:
            return meta, None, short_error(exc)

    if eligible:
        with ThreadPoolExecutor(max_workers=min(8, len(eligible))) as pool:
            for meta, res, err in pool.map(fetch_one, eligible):
                if err:
                    errors.append({"storeId": meta["id"], "storeName": meta["name"], "error": err})
                    continue
                cnt = res.get("unanswered")
                if isinstance(cnt, int):
                    unanswered_total += cnt
                items = res.get("items") or []
                if items:
                    store_counts[meta["id"]] = {
                        "storeId": meta["id"],
                        "storeName": meta["name"],
                        "loaded": len(items),
                        "unanswered": cnt if isinstance(cnt, int) else len(items),
                    }
                    merged.extend(items)
                elif isinstance(cnt, int) and cnt > 0:
                    store_counts[meta["id"]] = {
                        "storeId": meta["id"],
                        "storeName": meta["name"],
                        "loaded": 0,
                        "unanswered": cnt,
                    }

    filtered = []
    for it in merged:
        if star_filter is not None and kind == "feedback" and it.get("rating") != star_filter:
            continue
        if term:
            haystack = " ".join(
                str(it.get(k) or "")
                for k in ("storeName", "title", "article", "nmId", "text", "pros", "cons", "answer")
            ).lower()
            if term not in haystack:
                continue
        filtered.append(it)
    filtered.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
    total = len(filtered)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    slice_items = filtered[(page - 1) * page_size : page * page_size]

    # Resolve product images only for the visible page so 60-store views remain fast.
    by_store_nm = {}
    for it in slice_items:
        if it.get("nmId"):
            by_store_nm.setdefault(it["storeId"], set()).add(it["nmId"])
    if by_store_nm:
        store_by_id = {s["id"]: s for s in eligible}

        def load_imgs(item):
            sid, nms = item
            try:
                st = store_by_id[sid]
                full = st if "token" in st else shared.store(sid)
                return sid, resolve_product_images(full, list(nms))
            except Exception:
                return sid, {}

        img_maps = {}
        with ThreadPoolExecutor(max_workers=min(6, len(by_store_nm))) as pool:
            for sid, m in pool.map(load_imgs, by_store_nm.items()):
                img_maps[sid] = m
        for it in slice_items:
            it["imageUrl"] = img_maps.get(it["storeId"], {}).get(it.get("nmId"), "")

    return {
        "items": slice_items,
        "total": total,
        "page": page,
        "pageSize": page_size,
        "unanswered": unanswered_total,
        "storeCounts": sorted(store_counts.values(), key=lambda x: (-x["unanswered"], x["storeName"])),
        "errors": errors,
    }


class AlreadyAnswered(ValueError):
    pass


def message_answer(store, kind, message_id):
    path = _query("/api/v1/" + _kind(kind), id=_string(message_id, "消息编号", 200))
    result = _ok(wb(store, "feedback", path))
    row = result.get("data") or {}
    if row.get("id") != message_id:
        raise ValueError("在本店中未按编号查到这条消息")
    return (row.get("answer") or {}).get("text") or ""


def reply(store, kind, message_id, text, before_send=None, on_accepted=None):
    kind = _kind(kind)
    message_id = _string(message_id, "消息编号", 200)
    text = _string(text, "回复", 5000, 2)
    with _action_lock:
        existing = message_answer(store, kind, message_id)
        if existing == text:
            return {"status": "applied", "detail": "已核对相同的回复"}
        if existing:
            raise AlreadyAnswered("本消息已有其他回复，请重新打开核对")
        if before_send is not None:
            before_send()
        if kind == "feedback":
            _ok(
                wb(
                    store,
                    "feedback",
                    "/api/v1/feedbacks/answer",
                    method="POST",
                    body={"id": message_id, "text": text},
                )
            )
        else:
            _ok(
                wb(
                    store,
                    "feedback",
                    "/api/v1/questions",
                    method="PATCH",
                    body={"id": message_id, "answer": {"text": text}, "state": "wbRu"},
                )
            )
        if on_accepted is not None:
            on_accepted()
        invalidate_message_cache(store["id"])
        if message_answer(store, kind, message_id) == text:
            return {"status": "applied", "detail": "已从 WB 读回并核对回复内容"}
        return {"status": "pending", "detail": "WB 已接收，等待读回或审核"}


def _attach_case_meta(rows, stores_by_id):
    if not rows:
        return []
    out = []
    with _connection() as conn:
        img_rows = {}
        by_store = {}
        for r in rows:
            by_store.setdefault(r["store_id"], set()).add(int(r["nm_id"]))
        for sid, nms in by_store.items():
            ph = ",".join("?" for _ in nms)
            for ir in conn.execute(
                f"SELECT nm_id,image_url FROM product_images WHERE store_id=? AND image_url<>'' AND nm_id IN ({ph})",
                (sid, *nms),
            ):
                img_rows[(sid, int(ir["nm_id"]))] = ir["image_url"]
            if len(img_rows) < len(nms) and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_orders'"
            ).fetchone():
                for ir in conn.execute(
                    f"SELECT nm_id,image_url FROM wb_orders WHERE store_id=? AND image_url<>'' AND nm_id IN ({ph}) GROUP BY nm_id",
                    (sid, *[str(x) for x in nms]),
                ):
                    if str(ir["nm_id"]).isdigit():
                        img_rows.setdefault((sid, int(ir["nm_id"])), ir["image_url"])
    for r in rows:
        d = dict(r)
        st = stores_by_id.get(d["store_id"]) or {}
        d["store_name"] = st.get("name") or d["store_id"]
        d["readonly"] = bool(st.get("readonly"))
        d["imageUrl"] = img_rows.get((d["store_id"], int(d["nm_id"])), "")
        out.append(d)
    return out


def cases(store):
    with _connection() as conn:
        rows = conn.execute(
            "SELECT * FROM rights_cases WHERE store_id=? ORDER BY updated_at DESC,id DESC", (store["id"],)
        ).fetchall()
    return _attach_case_meta(rows, {store["id"]: store})


def all_cases(stores_list):
    if not stores_list:
        return []
    by_id = {s["id"]: s for s in stores_list}
    ids = list(by_id.keys())
    ph = ",".join("?" for _ in ids)
    with _connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM rights_cases WHERE store_id IN ({ph}) ORDER BY updated_at DESC,id DESC",
            ids,
        ).fetchall()
    return _attach_case_meta(rows, by_id)


def recognize_case(store, case_no, nm_id, reply_text=""):
    """Upsert a rights case captured by the browser arbitration assistant."""
    case_no = _string(case_no, "案件编号", 140)
    nm_id = _number(nm_id, "商品编号")
    if not isinstance(reply_text, str) or len(reply_text) > 50000:
        raise ValueError("案件回复最多 50000 个字符")
    with _connection() as conn:
        existing = conn.execute(
            "SELECT * FROM rights_cases WHERE store_id=? AND case_no=? AND nm_id=?",
            (store["id"], case_no, nm_id),
        ).fetchone()
        if existing:
            if reply_text.strip():
                conn.execute(
                    "UPDATE rights_cases SET reply_text=?,updated_at=? WHERE id=? AND store_id=?",
                    (reply_text, _now(), existing["id"], store["id"]),
                )
            case_id = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO rights_cases(store_id,case_no,nm_id,reply_text,updated_at) VALUES(?,?,?,?,?)",
                (store["id"], case_no, nm_id, reply_text, _now()),
            )
            case_id = cur.lastrowid
    try:
        resolve_product_images(store, [nm_id])
    except Exception:
        pass
    return _attach_case_meta([_get_case(store, case_id)], {store["id"]: store})[0]


def _get_case(store, case_id):
    with _connection() as conn:
        row = conn.execute(
            "SELECT * FROM rights_cases WHERE store_id=? AND id=?", (store["id"], case_id)
        ).fetchone()
        if not row:
            raise ValueError("本店无此投诉案件")
        return dict(row)


def save_case(store, case_no, nm_id, reply_text, case_id=None):
    case_no = _string(case_no, "案件编号", 140)
    nm_id = _number(nm_id, "商品编号")
    if not isinstance(reply_text, str) or len(reply_text) > 50000:
        raise ValueError("案件回复最多 50000 个字符")
    with _connection() as conn:
        if case_id is None:
            try:
                cur = conn.execute(
                    "INSERT INTO rights_cases(store_id,case_no,nm_id,reply_text,updated_at) VALUES(?,?,?,?,?)",
                    (store["id"], case_no, nm_id, reply_text, _now()),
                )
            except IntegrityError:
                raise ValueError("请确认店铺有效，且本店尚未录入同一案件与商品") from None
            case_id = cur.lastrowid
        else:
            cur = conn.execute(
                """UPDATE rights_cases SET reply_text=?,updated_at=?
                                  WHERE store_id=? AND id=? AND case_no=? AND nm_id=?""",
                (reply_text, _now(), store["id"], case_id, case_no, nm_id),
            )
            if cur.rowcount != 1:
                raise ValueError("案件不属于所选店铺，或案件编号和关联商品已变更")
    return _get_case(store, case_id)


def case_pdf(store, case_id):
    from wb_pdf import reply_pdf

    case = _get_case(store, case_id)
    if not case["reply_text"].strip():
        raise ValueError("请先填写案件回复正文")
    return reply_pdf(case["case_no"], case["nm_id"], store["name"], case["reply_text"])


def set_case_submitted(store, case_id, submitted=True):
    if type(submitted) is not bool:
        raise ValueError("仲裁登记状态须为布尔值")
    with _connection() as conn:
        when = _now()
        cursor = conn.execute(
            """UPDATE rights_cases
            SET submitted_at=CASE WHEN ? THEN COALESCE(submitted_at,?) ELSE NULL END, updated_at=?
            WHERE id=? AND store_id=?""",
            (submitted, when, when, case_id, store["id"]),
        )
        if cursor.rowcount != 1:
            raise ValueError("本店无此投诉案件")
    return _get_case(store, case_id)


def _case_status(store, case_id, status, detail, trash_work=None):
    with _connection() as conn:
        conn.execute(
            "UPDATE rights_cases SET status=?,detail=?,updated_at=? WHERE id=? AND store_id=?",
            (status, detail[:1200], _now(), case_id, store["id"]),
        )
        if trash_work:
            actor,card = trash_work
            shared.record_trash_work(conn,actor,card["nmID"],card)
    return _get_case(store, case_id)


def _warehouses(store):
    entries = wb(store, "marketplace", "/api/v3/warehouses")
    if not isinstance(entries, list):
        raise ValueError("未取得完整卖家仓库列表")
    ids = set()
    for row in entries:
        if row.get("deliveryType") not in (1, 2, 3, 5, 6):
            raise ValueError("仓库配送类型未知，请先核对 FBS 仓库")
        if row["deliveryType"] == 1:
            if row.get("isDeleting") or row.get("isProcessing"):
                raise ValueError("有 FBS 仓正在变更，暂时不能核实全部库存")
            ids.add(_number(row.get("id"), "FBS 仓库编号"))
    if not ids:
        raise ValueError("本店未查到可核实库存的 FBS 仓")
    return sorted(ids)


def _stock(store, warehouse, sizes, *, retry_rate=True):
    url = "/api/v3/stocks/{}".format(warehouse)
    options = {} if retry_rate else {"retry_rate":False}
    result = _ok(wb(store, "marketplace", url, method="POST", body={"chrtIds": sizes}, **options))
    rows = _rows(result, "stocks")
    quantities = {}
    requested = set(sizes)
    for row in rows:
        if not isinstance(row,dict) or type(row.get("chrtId")) is not int:
            raise ValueError("仓 {} 返回的库存规格编号无效".format(warehouse))
        size = row.get("chrtId")
        if size in requested:
            amount = row.get("amount")
            if type(amount) is not int or amount < 0 or size in quantities:
                raise ValueError("仓 {} 返回无效库存数量或重复规格".format(warehouse))
            quantities[size] = amount
    return quantities


class StockUnverified(ValueError):
    jobState = "待复核"


def _read_stock_targets(store, warehouse, targets, attempts=3):
    """Read unresolved SKUs only. None is an omitted reading, never a numeric zero."""
    remaining = set(targets)
    observed = {}
    error = None
    for attempt in range(attempts):
        if not remaining:
            break
        if attempt:
            sleep((1.0, 2.0)[min(attempt-1,1)])
        try:
            readings = _stock(store,warehouse,sorted(remaining),retry_rate=False)
        except (ValueError,OSError) as exc:
            error = exc
            if getattr(exc,"status",0) in (400,401,403,404,409,429) or getattr(exc,"business",False):
                break
            continue
        error = None
        for cid in list(remaining):
            observed[cid] = readings.get(cid)
            if observed[cid] == targets[cid]:
                remaining.remove(cid)
        if not remaining:
            break
    return observed,error


def _stock_difference(targets, observed):
    samples = []
    for cid, amount in targets.items():
        if observed.get(cid) != amount:
            value = "WB 未返回读数" if observed.get(cid) is None else "WB 返回 {}".format(observed[cid])
            samples.append("规格 {} 目标 {}，{}".format(cid,amount,value))
            if len(samples)==3:
                break
    return "；".join(samples)


def _clear_warehouse(store, warehouse, sizes, *, allow_unlisted=False):
    import catalog_cache as cache
    import catalog_queue
    catalog_queue.stop_pending(store,sizes=sizes)

    url = "/api/v3/stocks/{}".format(warehouse)
    with _connection() as db:
        can_cache = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_readings'").fetchone())
    allow_unlisted = allow_unlisted is True and can_cache
    kind = "stock:"+str(warehouse)
    skipped = 0
    for offset in range(0, len(sizes), 1000):
        group = sizes[offset : offset + 1000]
        protected = cache.protected_stock_rows(store["id"],warehouse,group) if allow_unlisted else set()
        current = _stock(store, warehouse, group)
        missing = set(group)-current.keys()
        ignored = set()
        if missing:
            sleep(1.0)
            try:
                reread = _stock(store,warehouse,sorted(missing),retry_rate=False)
            except (ValueError,OSError) as exc:
                raise StockUnverified("仓 {} 库存读取未完成，未提交下架。{}".format(warehouse,short_error(exc))) from None
            current.update(reread)
            if allow_unlisted:
                ignored = missing-reread.keys()-protected
        if can_cache:
            cache.put(store["id"],kind,{cid:current.get(cid) for cid in group},int(time.time()))
        update = [{"chrtId": size, "amount": 0} for size in group if current.get(size,0)>0]
        if update:
            if can_cache:
                cache.put(store["id"],"pending-zero-"+kind,{r["chrtId"]:True for r in update},int(time.time()))
            try:
                _ok(wb(store, "marketplace", url, method="PUT", body={"stocks": update}, retry_rate=False))
            except WBError as exc:
                if exc.business or (exc.status and exc.status<500 and exc.status!=408):
                    raise
                raise StockUnverified("仓 {} 清零请求回执不明，尚未提交下架。{}".format(warehouse,short_error(exc))) from None
            targets = {cid:0 for cid in group if cid not in ignored}
            current,error = _read_stock_targets(store,warehouse,targets)
            if can_cache:
                cache.put(store["id"],kind,current,int(time.time()))
            if error or any(current.get(size)!=0 for size in targets):
                detail = _stock_difference(targets,current)
                if error:
                    detail += "；"+short_error(error)
                raise StockUnverified("仓 {} 已提交清零，尚未核实零库存，未提交下架。{}".format(warehouse,detail))
        required = {cid:0 for cid in group if cid not in ignored}
        if any(current.get(size) != 0 for size in required):
            raise StockUnverified("仓 {} 尚未逐规格读回零库存，未提交下架。{}".format(
                warehouse,_stock_difference(required,current)))
        skipped += len(ignored)
    return skipped


def _sizes(card):
    result = sorted(
        {
            _number(s.get("chrtID") or s.get("chrtId"), "WB 规格编号")
            for s in (card or {}).get("sizes") or []
        }
    )
    if not result:
        raise ValueError("未取得完整商品规格，库存未核对")
    return result


def _verify_all_zero(store, warehouses, sizes, card):
    if _sizes(card) != sizes or _warehouses(store) != warehouses:
        raise ValueError("仓库或商品规格在核对期间变更，请重新核对")
    for warehouse in warehouses:
        for off in range(0, len(sizes), 1000):
            group = sizes[off : off + 1000]
            observed = _stock(store, warehouse, group)
            if any(observed.get(size) != 0 for size in group):
                raise ValueError(
                    "仓 {} 最新库存非零或缺少读数。{}".format(warehouse,_stock_difference(dict.fromkeys(group,0),observed))
                )


@contextmanager
def _withdraw_lock(store_id, nm_id):
    # The OS releases this product lock on process exit. Independent workbench processes
    # may use different HTTP ports while sharing the same local database.
    folder = shared.DATA / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    key = sha256((str(store_id) + "|" + str(nm_id)).encode("utf-8")).hexdigest()
    with (folder / (key + ".lock")).open("a+b") as fp:
        if fp.tell() == 0:
            fp.write(b"0")
            fp.flush()
        fp.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("同店铺的这件商品已有处置任务，请等待完成后核对") from None
        # The store lock also covers multi-product FBS updates that share these warehouses.
        with _inventory_locks[store_id]:
            yield


def withdraw_case(store, case_id, nm_id):
    nm_id = _number(nm_id, "确认处置的商品编号")
    case = _get_case(store, case_id)
    if case["nm_id"] != nm_id:
        raise ValueError("确认的商品与该店铺案件关联商品不符")
    with _withdraw_lock(store["id"], nm_id):
        import catalog_queue
        catalog_queue.stop_pending(store,[nm_id])
        actor = shared.catalog_staff(store)
        card = _by_id(store, nm_id)
        trash = False
        if not card:
            card = _by_id(store, nm_id, trash=True)
            if not card:
                raise ValueError("未能在本店商品目录或回收站中定位该商品")
            trash = True
        sizes = _sizes(card)
        warehouses = _warehouses(store)
        _case_status(store, case_id, "checking", "正在逐仓核实并清零规格库存")
        phase = "stock_unverified"
        try:
            for warehouse in warehouses:
                _clear_warehouse(store, warehouse, sizes)
            if not trash:
                latest = _by_id(store, nm_id)
                _verify_all_zero(store, warehouses, sizes, latest)
                phase = "trash_unverified"
                _case_status(store, case_id, "zero_verified", "全部 FBS 仓及规格已读回零库存")
                _ok(
                    wb(
                        store,
                        "content",
                        "/content/v2/cards/delete/trash",
                        method="POST",
                        body={"nmIDs": [nm_id]},
                    )
                )
            phase = "trash_unverified"
            trashed_card = _by_id(store, nm_id, trash=True)
            if not trashed_card:
                return _case_status(store, case_id, phase, "尚未在回收站查到商品，请稍后复核")
            phase = "trash_stock_unverified"
            _verify_all_zero(store, warehouses, sizes, trashed_card)
            return _case_status(
                store,
                case_id,
                "trashed",
                "商品已进入回收站，移入后已复核 {} 个 FBS 仓、{} 个规格为零库存".format(
                    len(warehouses), len(sizes)
                ),
                trash_work=(actor,trashed_card) if actor and not trash else None,
            )
        except Exception as exc:
            _case_status(store, case_id, phase, short_error(exc))
            raise
