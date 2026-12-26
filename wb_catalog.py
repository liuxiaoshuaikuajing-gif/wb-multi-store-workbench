"""Online catalog management: browse products/prices/stocks and batch update prices, warehouse stocks, or trash."""

from collections import defaultdict
from datetime import datetime
import hashlib
import json
import math
import secrets
from threading import Lock, RLock, Thread
import time
from time import monotonic, sleep as sleep

import shared
import wb_ops
import catalog_cache as cache
import price_review
import catalog_card_verify


_wh_cache_lock = Lock()
_wh_cache = {}
_WH_TTL = 60
_price_locks = defaultdict(RLock)
_receipt_lock = Lock()


def invalidate_catalog_cache(store_id=None):
    with _wh_cache_lock:
        if store_id is None:
            _wh_cache.clear()
        else:
            _wh_cache.pop(str(store_id), None)
    if store_id is not None:
        cache.queue(str(store_id), restart=True)


def warehouses(store, force=False):
    """Return active FBS warehouses for one store."""
    sid = str(store["id"])
    now = monotonic()
    if not force:
        with _wh_cache_lock:
            hit = _wh_cache.get(sid)
            if hit and now - hit[0] < _WH_TTL:
                return [dict(w) for w in hit[1]]
    reply = wb_ops.wb(store, "marketplace", "/api/v3/warehouses")
    if not isinstance(reply, list):
        raise ValueError("WB 仓库接口返回格式异常")
    items = []
    for entry in reply:
        if (not isinstance(entry, dict) or entry.get("id") is None or entry.get("isDeleting")
                or entry.get("isProcessing") or entry.get("deliveryType") not in (None,1)):
            continue
        items.append({"id": int(entry["id"]), "name": str(entry.get("name") or ("仓库 " + str(entry["id"])))})
    items.sort(key=lambda w: (w["name"], w["id"]))
    with _wh_cache_lock:
        _wh_cache[sid] = (monotonic(), items)
    cache.put(sid, 'warehouses', {0: items}, int(time.time()))
    return [dict(w) for w in items]


def _row_price_info(row):
    sizes = [s for s in (row.get("sizes") or []) if isinstance(s, dict)]
    base_vals = [s.get("price") for s in sizes if isinstance(s.get("price"), (int, float))]
    net_vals = [
        s.get("discountedPrice") for s in sizes if isinstance(s.get("discountedPrice"), (int, float))
    ]
    return {
        "allPricesRead": bool(sizes) and len(base_vals) == len(sizes) == len(row.get("sizes") or []) and all(type(n) in (int,float) and n > 0 for n in base_vals),
        "netConsistent": not price_review.current_price_problem(row,row.get("discount"),row.get("currencyIsoCode4217")),
        "price": min(base_vals) if base_vals else None,
        "maxPrice": max(base_vals) if base_vals else None,
        "discount": row.get("discount"),
        "discountedPrice": min(net_vals) if net_vals else None,
        "currency": row.get("currencyIsoCode4217") or "",
        "editableSizePrice": bool(row.get("editableSizePrice")),
    }


def _price_request(store, path, method="GET", body=None):
    sid = store["id"]
    with _price_locks[sid]:
        wait = cache.status(sid).get("retry_at", 0) - int(time.time())
        if wait > 0:
            raise shared.WBError(f"WB 价格接口限流，约 {wait} 秒后可重试。", 429, wait)
        try:
            result = wb_ops._ok(wb_ops.wb(store, "prices", path, method=method, body=body, retry_rate=True))
        except shared.WBError as exc:
            if exc.status == 429:
                cache.limited(sid, exc.retry_after)
                raise shared.WBError("WB 价格接口限流，约 {} 秒后可重试。".format(
                    max(1, cache.status(sid)["retry_at"] - int(time.time()))), 429, exc.retry_after) from None
            raise
        cache.price_success(sid)
        rows = wb_ops._rows(result.get("data") if isinstance(result,dict) else None, "listGoods")
        if not all(isinstance(row,dict) for row in rows):
            raise ValueError("WB 价格目录返回了无效商品。")
        return rows


def _price_map(store, nm_ids, fresh_after=None):
    """Fetch price and discount metadata for nm_ids using WB's batch filter endpoint."""
    ids = [int(x) for x in dict.fromkeys(nm_ids) if int(x) > 0]
    out = {}
    for start in range(0, len(ids), 1000):
        chunk = ids[start : start + 1000]
        with _price_locks[store["id"]]:
            if fresh_after is not None:
                saved = cache.get(store["id"], "price", chunk)
                pending = cache.get(store["id"], "retryPrice", chunk)
                out.update((nm, p) for nm, (p, at) in saved.items() if at > fresh_after and nm not in pending)
                chunk = [nm for nm in chunk if nm not in out]
            if chunk:
                observed = int(time.time())
                rows = _price_request(store, "/api/v2/list/goods/filter", "POST", {"nmList": chunk})
                for row in rows:
                    if row.get("nmID"):
                        out[int(row["nmID"])] = _row_price_info(row)
                cache.put(store["id"], "price", {nm: out[nm] for nm in chunk if nm in out}, observed)
    return out


def _matches_query(search, nm_id, vendor_code="", title=""):
    tokens = str(search or "").strip().lower().split()
    if not tokens:
        return True
    hay = f"{nm_id or ''} {vendor_code or ''} {title or ''}".lower()
    return all(tok in hay for tok in tokens)


def _fetch_all_goods(store):
    sid = store["id"]
    all_goods = []
    offset = 0
    seen_ids = set()
    while True:
        path = wb_ops._query("/api/v2/list/goods/filter", limit=1000, offset=offset)
        with _price_locks[sid]:
            observed = int(time.time())
            rows = _price_request(store, path)
            ids = [wb_ops._number(r.get("nmID"), "WB 商品编号") for r in rows]
            if len(ids)!=len(set(ids)) or seen_ids.intersection(ids):
                raise ValueError("WB 价格目录分页发生重叠，请重新试算。")
            seen_ids.update(ids)
            cache.put(sid, "price", {int(r["nmID"]): _row_price_info(r) for r in rows}, observed)
        if not rows:
            break
        all_goods.extend(rows)
        if len(rows) < 1000:
            break
        offset += len(rows)
    return all_goods


def _search_catalog(store, search, limit, cursor, trash):
    offset = (cursor or {}).get("offset", 0)
    if not trash and not (cursor and "offset" in cursor):
        rows, more = wb_ops._page(store, search, limit, cursor)
        if rows or cursor:
            return rows, more, None, False
    # A cold prefix or title search should never wait for a full-store scan.
    # The background snapshot fills the searchable index and the UI refreshes on completion.
    observed = int(time.time())
    cards, more = wb_ops._page(store, "", 100, trash=trash)
    cache.remember(store["id"], cards, trash, observed)
    if more:
        page, next_cursor, count = cache.page(store["id"], trash, search, limit, offset)
        return page, next_cursor, count, True
    matched = [c for c in cards if _matches_query(search, c["nmID"], c.get("vendorCode"), c.get("title"))]
    end = offset + limit
    return matched[offset:end], {"offset": end} if end < len(matched) else None, len(matched), False


def _read_wh_stock(store, wh_id, chrt_ids):
    out = {}
    for off in range(0, len(chrt_ids), 1000):
        group = chrt_ids[off : off + 1000]
        stocks = wb_ops._stock(store, wh_id, group)
        out.update(stocks)
    return out


def _validate_cursor(cursor, trash):
    if cursor is None:
        return None
    if isinstance(cursor, dict) and set(cursor) == {"offset"}:
        off = cursor.get("offset")
        if type(off) is not int or not 0 <= off < 2**63 - 100:
            raise ValueError("商品分页游标无效，请重新查询。")
        return {"offset": off}
    date_key = "trashedAt" if trash else "updatedAt"
    if (
        not isinstance(cursor, dict)
        or set(cursor) != {date_key, "nmID"}
        or not isinstance(cursor[date_key], str)
        or len(cursor[date_key]) > 80
        or type(cursor["nmID"]) is not int
        or cursor["nmID"] <= 0
    ):
        raise ValueError("商品分页游标无效，请重新查询。")
    return cursor


def _stock_readings(store, wid, sizes, force=False):
    import catalog_stock_verify as verification
    sid, kind = store["id"], "stock:" + str(wid)
    now = int(time.time())
    saved = cache.get(sid, kind, sizes)
    needed = [cid for cid in sizes if force or cid not in saved or saved[cid][1] <= now - cache.FRESH]
    if needed:
        with wb_ops._connection() as db:
            remaining = verification.stock_cooldown(db, sid) - now
        if remaining > 0:
            raise shared.WBError("WB 库存接口限流", 429, remaining)
        try:
            amounts = _read_wh_stock(store, wid, needed)
        except shared.WBError as exc:
            verification.limited(sid, exc)
            raise
        values = {cid: amounts.get(cid) for cid in needed}
        cache.put(sid, kind, values, now)
        saved.update((cid, (amount, now)) for cid, amount in values.items())
    return saved


def catalog_status(sid):
    import catalog_stock_verify
    sync = cache.status(sid)
    with wb_ops._connection() as db:
        sync["stockRetryAt"] = catalog_stock_verify.stock_cooldown(db, sid)
    return sync


def _unfinished_listings(store, ids):
    if not ids:
        return {}
    with wb_ops._connection() as db:
        rows = db.execute("""SELECT l.nm,l.stage,l.detail,d.phase,d.intent,d.due FROM listings l
            JOIN direct_listings d ON d.id=l.id WHERE l.store_id=? AND d.revision=?
            AND d.phase NOT IN ('skip','done','rejected') AND l.nm IN (""" +
            ",".join("?" for _ in ids) + ") ORDER BY l.updated",
            (store["id"], store.get("connection_version", 1), *ids))
        result = {}
        for row in rows:
            intent = json.loads(row["intent"])
            result[row["nm"]] = {"stage": row["stage"], "warehouse": intent.get("warehouse"),
                                 "target": intent.get("stock"), "detail": row["detail"]}
    return result


def catalog_page(store, search="", limit=40, cursor=None, trash=False, warehouse_id=None):
    """Fetch one page of online cards enriched with prices, discounts, and warehouse stocks."""
    limit = max(1, min(int(limit or 40), 100))
    cursor = _validate_cursor(cursor, bool(trash))
    term = str(search or "").strip()
    sid = store["id"]
    cache.touch(sid)
    meta = cache.status(sid)
    observed = int(time.time())
    total_matched = None
    warnings = []
    offset = (cursor or {}).get("offset", 0)
    indexed = meta["cards_at"] > observed - cache.RETENTION
    if indexed:
        # A scan may finish while the browser still has a WB cursor. Never mix
        # WB's updatedAt order with the published snapshot's nm order.
        cards, next_cursor, total_matched = cache.page(sid, trash, term, limit, offset)
        if offset and offset >= total_matched:
            offset = max(0, (total_matched - 1) // limit) * limit
            cards, next_cursor, total_matched = cache.page(sid, trash, term, limit, offset)
    elif not term and cursor and "offset" in cursor:
        cards, next_cursor, total_matched = cache.page(sid, trash, term, limit, offset)
    else:
        try:
            partial = False
            if term:
                cards, next_cursor, total_matched, partial = _search_catalog(store, term, limit, cursor, bool(trash))
                if partial:
                    warnings.append("正在建立全店索引，当前显示已缓存的匹配商品，完成后自动更新。")
            else:
                cards, next_cursor = wb_ops._page(store, "", limit, cursor, trash=bool(trash))
            if not partial:
                cache.remember(sid, cards, trash, observed)
        except (ValueError, OSError) as exc:
            cards, next_cursor, total_matched = cache.page(sid, trash, term, limit, offset)
            warnings.append("暂时无法读取 WB 商品卡，显示服务器已缓存的商品：" + wb_ops.short_error(exc))
    wh_list = []
    stocks = {}
    stock_observed = {}
    price_rows = {}
    stale_prices = set()
    page_retry = False

    nm_ids = [int(c["nmID"]) for c in cards if c.get("nmID")]
    chrt_ids = []
    photo_pairs = []
    for c in cards:
        photos = c.get("photos") or []
        first = photos[0] if photos and isinstance(photos[0], dict) else {}
        url = (
            first.get("c516x688") or first.get("big") or first.get("c246x328") or first.get("tm") or ""
            if first
            else ""
        )
        if url and c.get("nmID"):
            photo_pairs.append((store["id"], int(c["nmID"]), url, int(time.time())))
        for sz in c.get("sizes") or []:
            cid = sz.get("chrtID") or sz.get("chrtId")
            if cid:
                chrt_ids.append(int(cid))

    if photo_pairs:
        try:
            with wb_ops._connection() as conn:
                conn.executemany(
                    """INSERT INTO product_images(store_id,nm_id,image_url,updated) VALUES(?,?,?,?)
                       ON CONFLICT(store_id,nm_id) DO UPDATE SET
                         image_url=excluded.image_url,updated=excluded.updated""",
                    photo_pairs,
                )
        except Exception:
            pass

    if not trash:
        price_rows = cache.get(sid, "price", nm_ids)
        pending = cache.get(sid, "retryPrice", nm_ids)
        needed = [nm for nm in nm_ids if nm in pending or nm not in price_rows or price_rows[nm][1] <= observed - cache.FRESH]
        if needed:
            try:
                current = _price_map(store, needed, fresh_after=observed - cache.FRESH)
                stale_prices.update(set(needed) - current.keys())
                price_rows = cache.get(sid, "price", nm_ids)
            except Exception as exc:
                stale_prices.update(needed)
                if getattr(exc, "status", None) == 429:
                    page_retry = True
                    cache.put(sid, "retryPrice", dict.fromkeys(needed, True), observed)
                else:
                    warnings.append("价格读取失败：" + wb_ops.short_error(exc))
        try:
            wh_list = warehouses(store)
        except Exception as exc:
            wh_list = cache.get(sid, "warehouses", [0]).get(0, ([], 0))[0]
            warnings.append("仓库读取受限：" + wb_ops.short_error(exc))
        target_wh_ids = [int(warehouse_id)] if warehouse_id else [w["id"] for w in wh_list]
        for wid in target_wh_ids:
            try:
                readings = _stock_readings(store, wid, chrt_ids)
            except Exception as exc:
                readings = cache.get(sid, "stock:" + str(wid), chrt_ids)
                if getattr(exc, "status", None) == 429:
                    page_retry = True
                else:
                    warnings.append("库存读取受限，显示已缓存库存或空值：" + wb_ops.short_error(exc))
            stocks.update(((wid, cid), value) for cid, (value, _) in readings.items())
            stock_observed.update(((wid,cid),stamp) for cid,(_,stamp) in readings.items())

    all_wh_keys = [int(w["id"]) for w in wh_list]
    if warehouse_id and int(warehouse_id) in all_wh_keys:
        shown_wh_ids = [int(warehouse_id)]
    else:
        shown_wh_ids = all_wh_keys

    import catalog_price_sync
    changes = catalog_price_sync.recent(store, nm_ids)
    unfinished = _unfinished_listings(store, nm_ids) if not trash else {}
    enriched = []
    for c in cards:
        nm = int(c["nmID"])
        base_card = wb_ops._card(c)
        raw_sizes = c.get("sizes") or []
        size_names = {
            int(s.get("chrtID") or s.get("chrtId")): str(s.get("techSize") or s.get("wbSize") or "").strip()
            for s in raw_sizes
            if (s.get("chrtID") or s.get("chrtId"))
        }
        card_wh_totals = dict.fromkeys(map(str,shown_wh_ids),0 if base_card["variants"] else None)
        variants = []
        for v in base_card["variants"]:
            cid = v.get("chrtId")
            var_stocks = {}
            for wid in shown_wh_ids:
                amt = stocks.get((wid,int(cid))) if cid else None
                var_stocks[str(wid)] = amt
                if amt is None:
                    card_wh_totals[str(wid)] = None
                elif card_wh_totals[str(wid)] is not None:
                    card_wh_totals[str(wid)] += amt
            variants.append(
                {
                    "chrtId": cid,
                    "skus": v.get("skus") or [],
                    "techSize": size_names.get(int(cid), "") if cid else "",
                    "stocks": var_stocks,
                }
            )
        pr, price_at = price_rows.get(nm, ({}, 0))
        enriched.append(
            {
                "nmId": nm,
                "listingPending": unfinished.get(nm),
                "vendorCode": base_card["vendorCode"],
                "title": base_card["title"],
                "photo": base_card["photo"],
                "variants": variants,
                "price": pr.get("price"),
                "priceAt": price_at,
                "priceChangeState": changes.get(nm, ("",""))[0],
                "priceChangeDetail": changes.get(nm, ("",""))[1],
                "priceStale": bool(price_at and nm in stale_prices),
                "maxPrice": pr.get("maxPrice"),
                "discount": pr.get("discount"),
                "discountedPrice": pr.get("discountedPrice"),
                "currency": pr.get("currency") or "",
                "editableSizePrice": bool(pr.get("editableSizePrice")),
                "stocks": card_wh_totals,
                "stockAt":min((stock_observed.get((wid,v["chrtId"]),0)
                               for v in variants for wid in shown_wh_ids),default=0),
                "totalStock": sum(card_wh_totals.values()) if wh_list and all(v is not None for v in card_wh_totals.values()) else None,
            }
        )

    sync = catalog_status(sid)
    if page_retry:
        retry_at = min((at for at in (sync["retry_at"],sync["stockRetryAt"]) if at > observed), default=observed+5)
    return {
        "storeId": store["id"],
        "storeName": store["name"],
        "readonly": bool(store.get("readonly")),
        "trash": bool(trash),
        "warehouses": wh_list,
        "items": enriched,
        "cursor": next_cursor,
        "totalMatched": total_matched,
        "indexed": indexed,
        "offset": offset,
        "warnings": warnings,
        "sync": sync,
        "pageRetryAt": retry_at if page_retry else 0,
        "serverTime": int(time.time()),
    }


def _check_upload_task(store, task_id):
    try:
        path = wb_ops._query("/api/v2/history/tasks", uploadID=task_id)
        response = wb_ops._ok(wb_ops.wb(store, "prices", path, retry_rate=False))
    except shared.WBError as exc:
        if exc.status == 404:
            return None, {}
        raise
    meta = response.get("data") if isinstance(response,dict) else None
    if meta is None:
        return None, {}
    if not isinstance(meta,dict):
        raise ValueError("WB 调价回执格式异常，稍后重新核对。")
    return meta.get("status"), meta


def _submit_price_payload(store, payload_rows, skipped, event_action="批量调价", currencies=None):
    import catalog_queue
    import catalog_price_sync as tracking
    import workflow

    if not payload_rows:
        return {"jobState": "完成", "submitted": 0, "skipped": skipped, "tasks": [], "detail": "所选商品的现行价格与折扣已一致。"}
    actor = shared.catalog_staff(store)
    try:
        ref = tracking.begin(store, payload_rows, currencies or {}, skipped, workflow.current_job_id())
    except tracking.ExistingPrice as prior:
        if prior.ref:
            with wb_ops._connection() as conn:
                return tracking.result(conn, prior.ref)
        note = f"（原任务 #{prior.jid}）" if prior.jid else ""
        return {"jobState":"已跳过","detail":f"目标与处理中调价一致，已跳过重复提交{note}。",
                "submitted":0,"skipped":len(payload_rows)+skipped,"tasks":[]}
    stopped = False
    for off in range(0, len(payload_rows), 500):
        part, batch = off // 500, payload_rows[off:off + 500]
        if stopped:
            tracking.change(ref, part, "queued", "failed", "前批提交异常，此批未发送", 0)
            continue
        now = int(time.time())
        tracking.change(ref, part, "queued", "sending", "提交回执待核实", now + 300)
        try:
            response = wb_ops._ok(wb_ops.wb(store, "prices", "/api/v2/upload/task", method="POST",
                                            body={"data": batch}, retry_rate=True))
            data = response.get("data") if isinstance(response,dict) else None
            if not isinstance(data,dict):
                raise ValueError("WB 调价提交回执格式异常。")
            tid = data.get("id")
            if type(tid) is not int or tid <= 0:
                raise ValueError("WB 未返回可核实的调价任务编号")
        except (ValueError, OSError) as exc:
            status = getattr(exc, "status", 0)
            rejected = (400 <= status < 500 and status != 408) or getattr(exc, "business", False)
            state = "failed" if rejected else "sending"
            message = shared.short_error(exc) if rejected else "WB 提交回执不明确，将只读核对现价"
            if status == 429:
                message = "WB 调价限流，本批未被接受，请约 {} 秒后重新核价提交。".format(
                    max(1, getattr(exc, "retry_after", 0) or 5))
            tracking.change(ref, part, "sending", state, message, 0 if rejected else now + 90)
            if status == 429:
                cache.limited(store["id"], getattr(exc, "retry_after", 0))
                catalog_queue.limited(ref,getattr(exc,"retry_after",0))
            stopped = True
            continue
        tracking.accepted(ref, part, tid, actor, len(batch), data.get("alreadyExists") is False)
        # The receipt worker owns this readback. A retryPrice marker here used to
        # race that worker and a page refresh for the very same WB request.
    # Keep the user-facing job short even when a full-store change produced many uploads.
    tracking._check_batch(store, ref, 0)
    with wb_ops._connection() as conn:
        outcome = tracking.result(conn, ref)
    shared.event(event_action, outcome["detail"], store["id"])
    return outcome


def _settle_price_work(store, task_id, meta):
    """WB's processed upload receipt reports the actual successful item count for a partial batch."""
    if not isinstance(meta,dict) or meta.get("uploadID") != task_id or meta.get("status") not in (3,4,5,6):
        return
    state = meta["status"]
    with wb_ops._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute("""SELECT * FROM catalog_work_price_tasks WHERE store_id=? AND task_id=?
             AND agent_id IS ?""", (store["id"],task_id,store.get("owner_agent_id"))).fetchone()
        if not task:
            return
        if task["historical"]:
            try:
                stamp = datetime.fromisoformat(str(meta["uploadDate"]).replace("Z","+00:00"))
                age = task["at"]-stamp.timestamp() if stamp.tzinfo is not None else None
            except (KeyError,ValueError,OverflowError):
                age = None
            if age is not None and not -5<=age<=600:
                conn.execute("DELETE FROM catalog_work_price_tasks WHERE store_id=? AND task_id=?",(store["id"],task_id))
                return
            if age is None or "overAllGoodsNumber" not in meta or "successGoodsNumber" not in meta:
                return
        expected = task["expected"]
        total = meta.get("overAllGoodsNumber", expected)
        if type(total) is not int or total != expected:
            if task["historical"] and type(total) is int:
                conn.execute("DELETE FROM catalog_work_price_tasks WHERE store_id=? AND task_id=?",(store["id"],task_id))
            return
        success = meta.get("successGoodsNumber", expected if state==3 else 0 if state in (4,6) else None)
        if type(success) is not int or not 0<=success<=expected:
            return
        if ((state==3 and success!=expected) or (state==5 and not 0<success<expected)
                or (state in (4,6) and success!=0)):
            return
        snapshot = tuple(task[k] for k in ("at","agent_id","user_id","actor_name","store_id","store_name"))
        shared.record_catalog_work(conn,snapshot,"price","wb-upload:"+str(task_id),success)
        conn.execute("DELETE FROM catalog_work_price_tasks WHERE store_id=? AND task_id=?", (store["id"],task_id))


_DUE_PRICE_WORK = """FROM catalog_work_price_tasks p JOIN stores s ON s.id=p.store_id AND s.owner_agent_id IS p.agent_id
    LEFT JOIN catalog_sync c ON c.store_id=p.store_id
    WHERE p.due<=:now AND s.removed_at IS NULL AND s.sandbox=0 AND s.expires>:now
    AND coalesce(c.retry_at,0)<=:now AND NOT EXISTS (
        SELECT 1 FROM direct_listing_backoff b WHERE b.store_id=p.store_id AND b.bucket='prices' AND b.retry_at>:now)
    AND (p.historical=0 OR (
        NOT (coalesce(c.phase,'')='prices' AND c.due<=:now AND c.visited>:fresh)
        AND NOT EXISTS(SELECT 1 FROM catalog_readings r WHERE r.store_id=p.store_id AND r.kind='retryPrice'
                         AND c.pending_due<=:now AND c.visited>:fresh)
        AND NOT EXISTS(SELECT 1 FROM direct_listings d JOIN listings l ON l.id=d.id WHERE l.store_id=p.store_id
                         AND d.phase IN ('price','stock') AND d.due<=:soon)))"""


def _receipt_clock(now):
    return {"now":now, "fresh":now-cache.RETENTION, "soon":now+90}


def _pending_price_work(now, limit=5):
    with wb_ops._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        tasks = conn.execute("""SELECT * FROM (SELECT p.store_id,p.task_id,p.agent_id,p.historical,p.due,
            row_number() OVER (PARTITION BY p.store_id ORDER BY historical,p.due,p.at DESC) AS rank """
            + _DUE_PRICE_WORK + ") WHERE rank=1 ORDER BY historical,due LIMIT :limit",
            dict(_receipt_clock(now),limit=limit)).fetchall()
        for task in tasks:
            conn.execute("UPDATE catalog_work_price_tasks SET due=? WHERE store_id=? AND task_id=?",
                         (now+(86400 if task["historical"] else 300),task["store_id"],task["task_id"]))
            conn.execute("UPDATE catalog_work_price_tasks SET due=? WHERE store_id=? AND historical=1 AND due<?",
                         (now+90,task["store_id"],now+90))
    for task in tasks:
        try:
            store = shared.store(task["store_id"])
            if store.get("owner_agent_id") != task["agent_id"]:
                continue
            path = wb_ops._query("/api/v2/history/tasks",uploadID=task["task_id"])
            reply = wb_ops._ok(wb_ops.wb(store,"prices",path,retry_rate=False))
            _settle_price_work(store, task["task_id"], reply.get("data"))
        except (ValueError, shared.WBError, OSError) as exc:
            retry = max(300, int(getattr(exc,"retry_after",0) or 0))
            if getattr(exc,"status",0) in (401,402,403,404):
                retry = 86400 if task["historical"] else 3600
            if getattr(exc,"status",0)==429:
                import direct_listing
                wb_delay = max(1,exc.retry_after or 15)
                cache.limited(task["store_id"],wb_delay)
                direct_listing._cooldown(task["store_id"],"prices",wb_delay)
            with wb_ops._connection() as conn:
                conn.execute("UPDATE catalog_work_price_tasks SET due=? WHERE store_id=? AND task_id=?",
                             (now+retry,task["store_id"],task["task_id"]))
                if getattr(exc,"status",0)==429:
                    conn.execute("UPDATE catalog_work_price_tasks SET due=MAX(due,?) WHERE store_id=?",
                                 (now+retry,task["store_id"]))


def work_receipt_tick():
    now = int(time.time())
    with wb_ops._connection() as conn:
        due = conn.execute("SELECT 1 " + _DUE_PRICE_WORK + " LIMIT 1",_receipt_clock(now)).fetchone()
        trash = conn.execute("SELECT 1 " + _DUE_TRASH_WORK + """ UNION ALL SELECT 1 FROM catalog_work_trash_pending
            WHERE at<=:old LIMIT 1""",{"now":now,"old":now-86400}).fetchone()
    if (due or trash) and _receipt_lock.acquire(False):
        def collect():
            try:
                if trash:
                    _pending_trash_work(now)
                if due:
                    _pending_price_work(now)
            except (OSError, ValueError) as exc:
                shared.event("商品工作量回查",shared.short_error(exc),level="warning")
            finally:
                _receipt_lock.release()
        Thread(target=collect,daemon=True,name="catalog-price-receipts").start()


def price_inputs(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 1000:
        raise ValueError("每次最多批量调价 1 至 1000 个商品。")
    cleaned = {}
    expected = {}
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("调价明细格式不正确。")
        nm = wb_ops._number(entry.get("nmId"), "WB 商品编号")
        raw_price = entry.get("price")
        raw_discount = entry.get("discount")
        price_val = None
        discount_val = None
        if raw_price not in (None, ""):
            if isinstance(raw_price, bool):
                raise ValueError("价格格式不正确。")
            try:
                p_float = float(raw_price)
            except (TypeError, ValueError):
                raise ValueError("价格须为正数。") from None
            if not math.isfinite(p_float):
                raise ValueError("价格须为有限的正数。")
            price_val = int(round(p_float))
            if not 1 <= price_val <= 9_999_999:
                raise ValueError("原价须在 1 至 9,999,999 之间。")
        if raw_discount not in (None, ""):
            if isinstance(raw_discount, bool) or not str(raw_discount).strip().isdigit():
                raise ValueError("卖家折扣须为 0 至 99 的整数。")
            discount_val = int(str(raw_discount).strip())
            if not 0 <= discount_val <= 99:
                raise ValueError("卖家折扣须在 0 至 99 之间。")
        if price_val is None and discount_val is None:
            raise ValueError("每个商品至少须设置新原价或新折扣。")
        cleaned[nm] = {"nmID": nm}
        expected[nm] = {server: entry[client] for client,server in (
            ("expectedPrice","price"), ("expectedMaxPrice","maxPrice"), ("currency","currency"),
            ("expectedDiscount","discount")) if entry.get(client) is not None}
        if price_val is not None:
            cleaned[nm]["price"] = price_val
        if discount_val is not None:
            cleaned[nm]["discount"] = discount_val

    return cleaned, expected


def batch_update_prices(store, items):
    """Submit batch price/discount updates via WB upload/task and summarize receipts."""
    import catalog_price_sync as tracking
    import catalog_queue
    cleaned, expected = price_inputs(items)
    if cache.status(store["id"]).get("retry_at", 0) <= time.time():
        tracking.check_previous(store, cleaned)
    live = _price_map(store, list(cleaned.keys()))
    active = tracking.active_targets(store)
    payload_rows = []
    skipped = 0
    for nm, upd in cleaned.items():
        cur = live.get(nm)
        if catalog_queue.dispatching() and nm in active and not (
                active[nm]["state"]=="quarantine" and tracking.replaces(active[nm],upd)):
            catalog_queue.reject_item(nm,f"WB {nm} 还有调价或隔离未结束，请先核查原任务。")
            continue
        if expected[nm] and (not cur or any(cur.get(k)!=v for k,v in expected[nm].items())):
            catalog_queue.reject_item(nm,f"WB {nm} 的现行价格、折扣或币种与预览不一致，请刷新后重新预览。")
            continue
        if cur:
            same_price = "price" not in upd or (cur.get("allPricesRead") and cur.get("price") == upd["price"] and cur.get("maxPrice") == upd["price"])
            same_disc = "discount" not in upd or cur.get("discount") == upd["discount"]
            if same_price and same_disc and nm not in active:
                if cur.get("currency") and not cur.get("netConsistent"):
                    catalog_queue.reject_item(nm,f"WB {nm} 原价与折扣已到目标，折后价仍在同步，请稍后刷新。")
                    continue
                skipped += 1
                continue
        payload_rows.append(upd)

    return _submit_price_payload(store, payload_rows, skipped, currencies={nm:p["currency"] for nm,p in live.items()})


def _compute_rule_target(cur_price, cur_max_price, cur_disc, price_mode, price_val, disc_mode, disc_val):
    upd = {}
    new_p = cur_price
    if price_mode == "fixed":
        new_p = int(round(price_val))
    elif price_mode == "delta":
        if cur_price is None:
            return None, None, None
        new_p = int(round(cur_price + price_val))
    elif price_mode == "pct":
        if cur_price is None:
            return None, None, None
        new_p = int(round(cur_price * (1.0 + price_val / 100.0)))
    elif price_mode != "keep":
        raise ValueError("原价调整方式无效。")
    if price_mode != "keep":
        if not 1 <= new_p <= 9_999_999:
            raise ValueError("计算后的原价超出允许范围（1 至 9,999,999）：%s" % new_p)
        if cur_price is None or cur_price != new_p or (cur_max_price is not None and cur_max_price != new_p):
            upd["price"] = new_p

    new_d = cur_disc
    if disc_mode == "fixed":
        new_d = int(round(disc_val))
    elif disc_mode == "delta":
        if type(cur_disc) is not int or not 0 <= cur_disc <= 99:
            raise ValueError("WB 未返回有效的现行卖家折扣，无法计算折扣增减。")
        new_d = int(round(new_d + disc_val))
    elif disc_mode != "keep":
        raise ValueError("折扣调整方式无效。")
    if disc_mode != "keep":
        if not 0 <= new_d <= 99:
            raise ValueError(f"计算后的折扣超出允许范围（0% 至 99%）：{new_d}")
        if cur_disc != new_d:
            upd["discount"] = new_d

    return upd, new_p, new_d


def batch_update_store_prices(
    store,
    price_mode="keep",
    price_val=None,
    disc_mode="keep",
    disc_val=None,
    search="",
    preview_only=False,
    preview_key=None,
):
    """Scan all active prices in the store and preview or submit store-wide price/discount updates."""
    import catalog_price_sync as tracking
    price_mode = str(price_mode or "keep")
    disc_mode = str(disc_mode or "keep")
    if price_mode == "keep" and disc_mode == "keep":
        raise ValueError("请至少选择修改原价或修改折扣。")
    p_num = None
    if price_mode != "keep":
        if price_val in (None, "") or isinstance(price_val, bool):
            raise ValueError("请填写原价调整数值。")
        try:
            p_num = float(price_val)
        except (TypeError, ValueError):
            raise ValueError("原价调整数值必须为数字。") from None
    d_num = None
    if disc_mode != "keep":
        if disc_val in (None, "") or isinstance(disc_val, bool):
            raise ValueError("请填写折扣调整数值。")
        try:
            d_num = float(disc_val)
        except (TypeError, ValueError):
            raise ValueError("折扣调整数值必须为整数。") from None

    all_goods = _fetch_all_goods(store)
    active = tracking.active_targets(store)

    matched = 0
    skipped = 0
    payload_rows = []
    preview = []
    currencies = {}
    snapshot = []
    for row in all_goods:
        nm = row.get("nmID")
        if not nm:
            continue
        vendor = str(row.get("vendorCode") or "")
        if not _matches_query(search, nm, vendor):
            continue
        matched += 1
        sizes = [s for s in (row.get("sizes") or []) if isinstance(s, dict)]
        base_vals = [s.get("price") for s in sizes if isinstance(s.get("price"), (int, float))]
        cur_p = min(base_vals) if base_vals else None
        cur_max = max(base_vals) if base_vals else None
        cur_d = row.get("discount")
        currencies[int(nm)] = row.get("currencyIsoCode4217") or ""
        if price_mode in ("delta", "pct") and (cur_p is None or cur_p != cur_max):
            raise ValueError(f"WB {nm} 各规格原价不同或缺失，无法按统一原价计算涨跌。")
        upd, new_p, new_d = _compute_rule_target(cur_p, cur_max, cur_d, price_mode, p_num, disc_mode, d_num)
        if int(nm) in active:
            intended = {}
            if price_mode != "keep":
                intended["price"] = new_p
            if disc_mode != "keep":
                intended["discount"] = new_d
            if tracking.replaces(active[int(nm)],intended):
                upd = intended
        snapshot.append((int(nm),currencies[int(nm)],cur_p,cur_max,cur_d,new_p,new_d))
        if not upd:
            skipped += 1
            continue
        upd["nmID"] = int(nm)
        payload_rows.append(upd)
        if len(preview) < 30:
            est_net = round(new_p * (100 - new_d) / 100.0, 2) if new_p is not None and new_d is not None else None
            preview.append(
                {
                    "nmId": int(nm),
                    "vendorCode": vendor,
                    "oldPrice": cur_p,
                    "oldMaxPrice": cur_max,
                    "currency": currencies[int(nm)],
                    "newPrice": upd.get("price"),
                    "oldDiscount": cur_d,
                    "newDiscount": upd.get("discount"),
                    "estimatedNet": est_net,
                }
            )

    if price_mode in ("delta", "fixed") and ("" in currencies.values() or len(set(currencies.values())) > 1):
        raise ValueError("匹配商品币种缺失或不一致，请确认币种后分开调整原价。")
    signature = hashlib.sha256(json.dumps(
        [store["id"],price_mode,p_num,disc_mode,d_num,search,sorted(snapshot)],
        ensure_ascii=False,separators=(",",":")).encode("utf-8")).hexdigest()
    if preview_key is not None and preview_key != signature:
        raise ValueError("匹配商品或现行售价与上次试算不一致，请重新试算。")
    if preview_only:
        return {
            "previewKey": signature,
            "scanned": len(all_goods),
            "matched": matched,
            "changedCount": len(payload_rows),
            "skipped": skipped,
            "preview": preview,
        }
    with wb_ops._connection() as db:
        busy = {r[0] for r in db.execute("""SELECT nm FROM catalog_queue WHERE store_id=? AND version=?
              AND kind='price' AND state IN ('waiting','dispatch','checking')""",(store["id"],store["connection_version"]))}
    if any(r["nmID"] in busy for r in payload_rows):
        raise ValueError("匹配商品中有待同步的人工调价，请先完成或撤销，再重新试算全店价格。")
    return _submit_price_payload(store, payload_rows, skipped, event_action="全店批量调价", currencies=currencies)


def stock_inputs(updates):
    if not isinstance(updates, list) or not 1 <= len(updates) <= 1000:
        raise ValueError("每次最多调整 1 至 1000 个商品规格的库存。")

    targets, expected = {}, {}
    for entry in updates:
        if not isinstance(entry, dict):
            raise ValueError("库存明细格式不正确。")
        cid = wb_ops._number(entry.get("chrtId"), "规格编号")
        raw_amt = entry.get("amount")
        if isinstance(raw_amt, bool) or not str(raw_amt).strip().isdigit():
            raise ValueError("库存数量须为 0 至 100,000 的非负整数。")
        amt = int(str(raw_amt).strip())
        if not 0 <= amt <= 100_000:
            raise ValueError("库存数量须在 0 至 100,000 之间。")
        if cid in targets:
            raise ValueError("库存明细重复指定了规格 {}。".format(cid))
        targets[cid] = amt
        if "expectedAmount" in entry:
            start = entry["expectedAmount"]
            if type(start) is not int or start<0:
                raise ValueError("增减库存的原读数须为非负整数。")
            expected[cid] = start

    return targets, expected


@wb_ops.inventory_operation
def batch_update_stocks(store, warehouse_id, updates):
    """Update and verify warehouse SKU stock quantities in one selected FBS warehouse."""
    import catalog_stock_verify as verification
    import catalog_queue
    wid = wb_ops._number(warehouse_id, "目标仓库编号")
    wh_list = warehouses(store)
    wh_info = next((w for w in wh_list if w["id"] == wid), None)
    if not wh_info:
        raise ValueError("该店铺找不到目标仓库（或仓库已停用）。")
    targets, expected = stock_inputs(updates)
    all_cids = list(targets.keys())
    with wb_ops._connection() as db:
        until = verification.stock_cooldown(db,store["id"])
        blocked = catalog_queue.blocked_stocks(db)
    if until>time.time():
        raise shared.WBError("该店 WB 库存接口限流，约 {} 秒后可重试，本批未提交。".format(max(1,until-int(time.time()))),429,max(1,until-int(time.time())))
    try:
        current = _read_wh_stock(store, wid, all_cids)
    except shared.WBError as exc:
        verification.limited(store["id"],exc)
        raise
    cache.put(store["id"],"stock:"+str(wid),{cid:current.get(cid) for cid in all_cids},int(time.time()))
    for entry in updates:
        cid = int(entry["chrtId"])
        if targets[cid] and cid in blocked:
            catalog_queue.reject_item(cid,"该商品待下架、在回收站或有关联案件，不回补库存。")
            targets.pop(cid)
            expected.pop(cid,None)
        elif catalog_queue.dispatching() and "baseline" in entry and current.get(cid)!=targets[cid]:
            expected[cid] = entry["baseline"]
    stale = {cid:start for cid,start in expected.items() if current.get(cid)!=start}
    for cid in stale:
        actual = "WB 未返回读数" if cid not in current else "WB 当前为 {}".format(current[cid])
        catalog_queue.reject_item(cid,"规格 {} 原库存为 {}，{}。{}未提交，请刷新后重新确认增减量。".format(
            cid,expected[cid],actual,"该规格" if catalog_queue.dispatching() else "本批"))
        del targets[cid]
    changed = {cid:amt for cid,amt in targets.items() if current.get(cid)!=amt}
    skipped = len(all_cids) - len(changed)

    if not changed:
        return {
            "warehouseId": wid,
            "warehouseName": wh_info["name"],
            "updatedCount": 0,
            "confirmedCount": 0,
            "pendingCount": 0,
            "failedCount": 0,
            "jobState": "完成",
            "skippedCount": skipped,
            "detail": f"仓库「{wh_info['name']}」的所选规格库存均已为目标值，无需修改。",
        }

    url = f"/api/v3/stocks/{wid}"
    receipt, send = verification.begin(store,wid,wh_info["name"],changed,current,skipped)
    refused, note, accepted = set(), "", False
    if send:
        payload = [{"chrtId":cid,"amount":amt} for cid,amt in send.items()]
        try:
            wb_ops._ok(wb_ops.wb(store,"marketplace",url,method="PUT",body={"stocks":payload},retry_rate=False))
            accepted = True
        except shared.WBError as exc:
            verification.limited(store["id"],exc)
            note = shared.short_error(exc)
            if exc.status==409 and exc.wb_errors:
                reasons = []
                for item in exc.wb_errors[:4]:
                    ids = "、".join(map(str,item["chrtIds"][:4]))
                    reasons.append("{} {}{}".format(item["code"],item["message"],"（规格 "+ids+"）" if ids else "").strip())
                note += "。WB 返回："+"；".join(reasons)
            if exc.business or (400<=exc.status<500 and exc.status!=408):
                refused = set(send)
                if exc.status==409 and exc.wb_errors and all(e["chrtIds"] for e in exc.wb_errors):
                    named = {cid for e in exc.wb_errors for cid in e["chrtIds"]}
                    if named and named<=send.keys():
                        refused = named
                        accepted = True
                if exc.status==429:
                    catalog_queue.limited(receipt,exc.retry_after)
                    note += "。WB 限流，{} 秒后可重新提交。".format(exc.retry_after or 60)
            else:
                note += "。WB 写入回执不明，仅回查库存。"
        except ValueError as exc:
            refused, note = set(send),shared.short_error(exc)
    else:
        note = "同一目标已有待核实提交，本次只回查。"
    verification.submitted(receipt,accepted,refused,note)
    watch = {cid:amt for cid,amt in changed.items() if cid not in refused}
    with wb_ops._connection() as db:
        until = verification.stock_cooldown(db,store["id"])
    if watch and until>time.time():
        observed,error = {},shared.WBError("WB 库存读取限流",429,max(1,until-int(time.time())))
    else:
        observed,error = wb_ops._read_stock_targets(store,wid,watch)
    result = verification.observe(receipt,observed,error)
    shared.event("批量调整库存",result["detail"],store["id"],level="info" if result["jobState"]=="完成" else "warning")
    return result


def _trash_time(card):
    try:
        value = datetime.fromisoformat(str(card.get("trashedAt") or "").replace("Z","+00:00"))
        return value.timestamp() if value.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _trash_snapshot(store, wanted, pages):
    """Read newest trash cards first; only a complete scan proves an absent card was outside trash."""
    observed = {}
    newest = None
    cursor = {"limit":100}
    for page in range(pages):
        try:
            response = wb_ops._ok(wb_ops.wb(store,"content","/content/v2/get/cards/trash",method="POST",
                body={"settings":{"cursor":cursor,"sort":{"ascending":False}}},retry_rate=False))
            cards = wb_ops._rows(response,"cards")
            if not all(isinstance(card,dict) for card in cards):
                raise ValueError("WB 回收站返回的商品格式异常")
        except (ValueError,OSError) as exc:
            return observed,newest,False,exc
        if page==0 and cards:
            newest = _trash_time(cards[0])
        observed.update((card["nmID"],card) for card in cards if card.get("nmID") in wanted)
        nxt = response.get("cursor") or {}
        if not isinstance(nxt,dict):
            return observed,newest,False,ValueError("WB 回收站游标格式异常")
        if type(nxt.get("total")) is int and 0<=nxt["total"]<100 and nxt["total"]==len(cards):
            return observed,newest,True,None
        if (len(observed)==len(wanted) or not nxt.get("trashedAt") or not nxt.get("nmID")
                or (cursor.get("trashedAt"),cursor.get("nmID"))==(nxt["trashedAt"],nxt["nmID"])):
            break
        cursor = {"limit":100,"trashedAt":nxt["trashedAt"],"nmID":nxt["nmID"]}
    return observed,newest,False,None


def _queue_trash_work(store,actor,submitted,wanted,live,before,newest,scanned):
    import workflow
    version = store.get("connection_version")
    if version is None or actor[1] != store.get("owner_agent_id") or actor[4] != store["id"]:
        return None
    jid = workflow.current_job_id()
    operation = "job:"+str(jid) if jid else secrets.token_hex(16)
    rows = []
    for nm in wanted:
        if nm in live:
            basis = "live"
        elif nm in before:
            continue
        elif scanned:
            basis = "absent"
        elif newest is not None:
            basis = "newer"
        else:
            continue
        rows.append((submitted,*actor[1:],nm,operation,basis,newest,submitted+60,version))
    with wb_ops._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("""SELECT 1 FROM stores WHERE id=? AND owner_agent_id IS ? AND connection_version=?
                AND sandbox=0 AND removed_at IS NULL""",(store["id"],actor[1],version)).fetchone():
            return None
        conn.executemany("""INSERT INTO catalog_work_trash_pending
            (at,agent_id,user_id,actor_name,store_id,store_name,nm,operation,basis,edge,due,version)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    return operation if rows else None


def _settle_trash_work(store, cards, operations):
    if not cards:
        return
    with wb_ops._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute("""SELECT p.* FROM catalog_work_trash_pending p JOIN stores s ON s.id=p.store_id
            AND s.owner_agent_id IS p.agent_id AND s.connection_version=p.version AND s.sandbox=0 AND s.removed_at IS NULL
            WHERE p.store_id=? AND p.agent_id IS ? AND p.version=? ORDER BY p.at,p.operation""",
            (store["id"],store.get("owner_agent_id"),store.get("connection_version")))
        candidates = defaultdict(list)
        for row in pending:
            nm = row["nm"]
            if nm not in cards:
                continue
            stamp = _trash_time(cards[nm])
            # A subsequent removal belongs to a separate operation, even if the card is still in trash.
            if stamp is None or not -5<=stamp-row["at"]<=1800:
                continue
            if row["basis"]=="newer" and not (row["edge"] is not None and stamp>row["edge"]):
                continue
            candidates[nm].append(row)
        for nm, rows in candidates.items():
            if any(row["operation"] not in operations for row in rows):
                # A newer submission can arrive while WB is being read. Verify it with a fresh read.
                continue
            if len({r["user_id"] for r in rows})==1:
                snapshot = tuple(rows[0][k] for k in ("at","agent_id","user_id","actor_name","store_id","store_name"))
                shared.record_trash_work(conn,snapshot,nm,cards[nm])
            conn.executemany("""DELETE FROM catalog_work_trash_pending
                WHERE store_id=? AND agent_id IS ? AND version=? AND nm=? AND operation=?""",
                [(r["store_id"],r["agent_id"],r["version"],nm,r["operation"]) for r in rows])


_DUE_TRASH_WORK = """FROM catalog_work_trash_pending p JOIN stores s ON s.id=p.store_id
    AND s.owner_agent_id IS p.agent_id AND s.connection_version=p.version
    WHERE s.sandbox=0 AND s.removed_at IS NULL AND s.expires>:now
    AND p.due<=:now AND p.at>:old AND NOT EXISTS(SELECT 1 FROM direct_listing_backoff b
        WHERE b.store_id=p.store_id AND b.bucket='cards' AND b.retry_at>:now)"""


def _pending_trash_work(now):
    clock = {"now":now,"old":now-86400}
    with wb_ops._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM catalog_work_trash_pending WHERE at<=:old",clock)
        seller = conn.execute("SELECT p.store_id,p.agent_id,p.version " + _DUE_TRASH_WORK
                              + " ORDER BY p.due LIMIT 1",clock).fetchone()
        if not seller:
            return
        sid, aid, version = seller
        rows = conn.execute("""SELECT p.nm,p.operation FROM catalog_work_trash_pending p WHERE p.store_id=?
                AND p.agent_id IS ? AND p.version=? AND EXISTS(SELECT 1 FROM catalog_work_trash_pending q
                WHERE q.store_id=p.store_id AND q.nm=p.nm AND q.agent_id IS p.agent_id
                AND q.version=p.version AND q.due<=?)""",(sid,aid,version,now)).fetchall()
        wanted = {r[0] for r in rows}
        operations = {r[1] for r in rows}
        conn.execute("""UPDATE catalog_work_trash_pending SET due=?+min(3600,max(120,(?-at)/2))
                        WHERE store_id=? AND agent_id IS ? AND version=? AND due<=?""",(now,now,sid,aid,version,now))
    try:
        store = shared.store(sid)
    except ValueError:
        return
    if store.get("owner_agent_id") != aid or store.get("connection_version") != version:
        return
    started = time.time()
    found, _, _, error = _trash_snapshot(store,wanted,3)
    catalog_card_verify.observe(store, list(found.values()), True, started)
    _settle_trash_work(store,found,operations)
    _trash_backoff(store,error)


def _trash_backoff(store,error):
    if getattr(error,"status",0)==429:
        import direct_listing
        delay = max(1,error.retry_after or 60)
        direct_listing._cooldown(store["id"],"cards",delay)
        with wb_ops._connection() as conn:
            conn.execute("""UPDATE catalog_work_trash_pending SET due=max(due,?) WHERE store_id=?
                AND agent_id IS ? AND version=?""",
                (int(time.time())+delay,store["id"],store.get("owner_agent_id"),store.get("connection_version")))


def _submit_card_move(store, nm_ids, trash, note=""):
    jid = catalog_card_verify.reserve(store, nm_ids, trash, note)
    path = "/content/v2/cards/" + ("delete/trash" if trash else "recover")
    try:
        wb_ops._ok(wb_ops.wb(store, "content", path, method="POST", body={"nmIDs":nm_ids}, retry_rate=False))
    except shared.WBError as exc:
        if exc.business or (exc.status and exc.status < 500 and exc.status != 408):
            catalog_card_verify.submitted(jid, refused=True)
            raise
    except ValueError:
        catalog_card_verify.submitted(jid, refused=True)
        raise
    except OSError:
        pass
    else:
        catalog_card_verify.submitted(jid)
        invalidate_catalog_cache(store["id"])
        return jid, True
    catalog_card_verify.submitted(jid, acknowledged=False, note="提交时未取得明确回执，后台只读取商品状态。")
    invalidate_catalog_cache(store["id"])
    return jid, False


@wb_ops.inventory_operation
def batch_trash(store, nm_ids, zero_stocks=True, *, allow_unlisted=False):
    """Optionally zero all FBS warehouse stocks first, then move selected cards to WB trash."""
    if not isinstance(nm_ids, list) or not 1 <= len(nm_ids) <= 200:
        raise ValueError("每次最多批量下架 1 至 200 个商品。")
    clean_ids = list(dict.fromkeys(wb_ops._number(x, "WB 商品编号") for x in nm_ids))
    import catalog_queue
    catalog_queue.stop_pending(store,clean_ids)
    waiting = catalog_card_verify.outstanding(store, clean_ids, True)
    if waiting:
        return waiting

    actor = shared.catalog_staff(store)
    wanted = set(clean_ids)
    live_cards = set()
    zeroed_cards = 0
    unlisted = 0
    if zero_stocks:
        # Browsing omits warehouses under maintenance; clearing inventory requires the complete FBS set.
        wh_ids = wb_ops._warehouses(store)
        if wh_ids:
            all_sizes = []
            for nm in clean_ids:
                card = wb_ops._by_id(store, nm)
                if not card:
                    if wb_ops._by_id(store, nm, trash=True):
                        continue
                    raise ValueError(f"WB 商品 {nm} 未查到在售规格或回收站记录，无法核对库存，本次下架尚未提交。")
                live_cards.add(nm)
                sizes = wb_ops._sizes(card)
                if sizes:
                    all_sizes.extend(sizes)
                    zeroed_cards += 1
            unique_sizes = sorted(set(all_sizes))
            if unique_sizes:
                for wid in wh_ids:
                    unlisted += wb_ops._clear_warehouse(store, wid, unique_sizes, allow_unlisted=allow_unlisted)

    before, newest, scanned, before_error = {}, None, False, None
    if actor and live_cards != wanted:
        before, newest, scanned, before_error = _trash_snapshot(store,wanted-live_cards,1)
    submitted = int(time.time())
    stock_note = ""
    if zero_stocks:
        stock_note = f"已核对清零范围内 {zeroed_cards} 件商品的 FBS 仓库存。"
        if unlisted:
            stock_note += f"其中 {unlisted} 个仓库规格经 WB 连续查询未返回记录，已按所选条件跳过。"
    jid, acknowledged = _submit_card_move(store, clean_ids, True, stock_note)
    started = time.time()
    operation = _queue_trash_work(store,actor,submitted,wanted,live_cards,before,newest,scanned) if actor and acknowledged else None
    after, error = {}, before_error
    if getattr(before_error,"status",0)!=429:
        after, _, _, error = _trash_snapshot(store,wanted,3)
    _trash_backoff(store,error)
    catalog_card_verify.observe(store, list(after.values()), True, started)
    confirmed = len(after)
    pending_count = 0
    if operation:
        _settle_trash_work(store,after,{operation})
        with wb_ops._connection() as conn:
            pending_count = conn.execute("""SELECT COUNT(*) FROM catalog_work_trash_pending
                WHERE store_id=? AND agent_id IS ? AND version=? AND operation=?""",
                (store["id"],store.get("owner_agent_id"),store.get("connection_version"),operation)).fetchone()[0]

    detail = f"已提交 {len(clean_ids)} 个商品移入回收站（已确认在回收站 {confirmed} 个）。" + stock_note
    if pending_count:
        detail += "已为 %d 个商品保留经办记录，后台将继续核对 WB 回收站。" % pending_count
    if confirmed < len(clean_ids):
        detail += "另有 %d 个尚未在回收站查到，可稍后刷新回收站核对。" % (len(clean_ids)-confirmed)
    shared.event("批量下架删除商品", detail, store["id"])
    return {"trashed": len(clean_ids), "confirmed": confirmed, "pendingWork":pending_count, "zeroedCards": zeroed_cards,
            "jobState":"完成" if confirmed == len(clean_ids) else "待核实", "cardCheck":jid, "detail": detail}


@wb_ops.inventory_operation
def batch_recover(store, nm_ids):
    """Restore selected cards from WB trash back to active catalog."""
    if not isinstance(nm_ids, list) or not 1 <= len(nm_ids) <= 200:
        raise ValueError("每次最多恢复 1 至 200 个商品。")
    clean_ids = list(dict.fromkeys(wb_ops._number(x, "WB 商品编号") for x in nm_ids))
    waiting = catalog_card_verify.outstanding(store, clean_ids, False)
    if waiting:
        return waiting
    jid, acknowledged = _submit_card_move(store, clean_ids, False)
    if acknowledged:
        with wb_ops._connection() as conn:
            conn.executemany("""DELETE FROM catalog_work_trash_pending
                WHERE store_id=? AND agent_id IS ? AND version=? AND nm=?""",
                [(store["id"],store.get("owner_agent_id"),store.get("connection_version"),nm) for nm in clean_ids])
    started = time.time()
    found = []
    for nm in clean_ids[:3]:
        try:
            card = wb_ops._by_id(store,nm)
        except (OSError,ValueError) as exc:
            _trash_backoff(store,exc)
            break
        if card:
            found.append(card)
    catalog_card_verify.observe(store,found,False,started)
    detail = f"已申请恢复 {len(clean_ids)} 件，其中 {len(found)} 件已在 WB 在售列表核实。"
    shared.event("批量恢复商品", detail, store["id"])
    return {"recovered": len(clean_ids), "confirmed":len(found), "cardCheck":jid,
            "jobState":"完成" if len(found)==len(clean_ids) else "待核实", "detail": detail}
