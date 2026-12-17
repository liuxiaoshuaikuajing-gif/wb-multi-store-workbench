"""Online catalog management: browse products/prices/stocks and batch update prices, warehouse stocks, or trash."""

from collections import defaultdict
from threading import Lock, RLock
import time
from time import monotonic, sleep

import shared
import wb_ops
import catalog_cache as cache


_wh_cache_lock = Lock()
_wh_cache = {}
_WH_TTL = 60
_price_locks = defaultdict(RLock)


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
        if not isinstance(entry, dict) or entry.get("id") is None or entry.get("isDeleting"):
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
            raise shared.WBError("WB 价格接口限流", 429, wait)
        try:
            result = wb_ops._ok(wb_ops.wb(store, "prices", path, method=method, body=body, retry_rate=False))
        except shared.WBError as exc:
            if exc.status == 429:
                cache.limited(sid, exc.retry_after)
            raise
        cache.price_success(sid)
        return wb_ops._rows(result.get("data") or {}, "listGoods")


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
                cache.put(store["id"], "price", {nm: out.get(nm, {}) for nm in chunk}, observed)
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
    seen_pages = set()
    for _ in range(50):
        path = wb_ops._query("/api/v2/list/goods/filter", limit=1000, offset=offset)
        observed = int(time.time())
        rows = _price_request(store, path)
        cache.put(sid, "price", {int(r["nmID"]): _row_price_info(r) for r in rows}, observed)
        if not rows:
            break
        marker = tuple(r.get("nmID") for r in rows[:20])
        if marker in seen_pages:
            break
        seen_pages.add(marker)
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
        if type(off) is not int or off < 0:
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
    sid, kind = store["id"], "stock:" + str(wid)
    now = int(time.time())
    saved = cache.get(sid, kind, sizes)
    needed = [cid for cid in sizes if force or cid not in saved or saved[cid][1] <= now - cache.FRESH]
    if needed:
        amounts = _read_wh_stock(store, wid, needed)
        values = {cid: amounts.get(cid, 0) for cid in needed}
        cache.put(sid, kind, values, now)
        saved.update((cid, (amount, now)) for cid, amount in values.items())
    return saved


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
    if ((meta["cards_at"] > observed - cache.RETENTION and (not cursor or "offset" in cursor))
            or (not term and cursor and "offset" in cursor)):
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
                _price_map(store, needed, fresh_after=observed - cache.FRESH)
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
        target_wh_ids = [int(warehouse_id)] if warehouse_id else [w["id"] for w in wh_list[:6]]
        for wid in target_wh_ids:
            try:
                readings = _stock_readings(store, wid, chrt_ids)
            except Exception as exc:
                readings = cache.get(sid, "stock:" + str(wid), chrt_ids)
                warnings.append("库存读取受限，显示已缓存库存或空值：" + wb_ops.short_error(exc))
            stocks.update(((wid, cid), value) for cid, (value, _) in readings.items())

    all_wh_keys = [int(w["id"]) for w in wh_list]
    if warehouse_id and int(warehouse_id) in all_wh_keys:
        shown_wh_ids = [int(warehouse_id)]
    else:
        shown_wh_ids = all_wh_keys[:6]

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
        card_wh_totals = {str(wid): 0 for wid in shown_wh_ids}
        variants = []
        for v in base_card["variants"]:
            cid = v.get("chrtId")
            var_stocks = {}
            if cid:
                for wid in shown_wh_ids:
                    amt = stocks.get((wid, int(cid)))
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
                "vendorCode": base_card["vendorCode"],
                "title": base_card["title"],
                "photo": base_card["photo"],
                "variants": variants,
                "price": pr.get("price"),
                "priceAt": price_at,
                "priceStale": bool(price_at and nm in stale_prices),
                "maxPrice": pr.get("maxPrice"),
                "discount": pr.get("discount"),
                "discountedPrice": pr.get("discountedPrice"),
                "currency": pr.get("currency") or "",
                "editableSizePrice": bool(pr.get("editableSizePrice")),
                "stocks": card_wh_totals,
                "totalStock": sum(card_wh_totals.values()) if wh_list and all(v is not None for v in card_wh_totals.values()) else None,
            }
        )

    sync = cache.status(sid)
    return {
        "storeId": store["id"],
        "storeName": store["name"],
        "readonly": bool(store.get("readonly")),
        "trash": bool(trash),
        "warehouses": wh_list,
        "items": enriched,
        "cursor": next_cursor,
        "totalMatched": total_matched,
        "warnings": warnings,
        "sync": sync,
        "pageRetryAt": max(1, sync["retry_at"]) if page_retry else 0,
        "serverTime": int(time.time()),
    }


def _check_upload_task(store, task_id):
    for attempt in range(4):
        if attempt:
            sleep(1.5)
        for endpoint in ("/api/v2/history/tasks", "/api/v2/buffer/tasks"):
            try:
                res = wb_ops._ok(wb_ops.wb(store, "prices", wb_ops._query(endpoint, uploadID=task_id)))
                meta = res.get("data") or {}
                if meta:
                    state = meta.get("status")
                    if state in (3, 4, 5, 6):
                        return state, meta
            except wb_ops.WBError as exc:
                if exc.status != 404:
                    raise
    return None, {}


def _submit_price_payload(store, payload_rows, skipped, event_action="批量调价"):
    if not payload_rows:
        return {"submitted": 0, "skipped": skipped, "tasks": [], "detail": "所选商品当前价格与折扣已一致，无需重复提交。"}

    tasks = []
    failed_msgs = []
    for off in range(0, len(payload_rows), 500):
        batch = payload_rows[off : off + 500]
        resp = wb_ops._ok(
            wb_ops.wb(store, "prices", "/api/v2/upload/task", method="POST", body={"data": batch})
        )
        tid = (resp.get("data") or {}).get("id")
        if tid:
            tasks.append(int(tid))

    for tid in tasks[:5]:
        state, _ = _check_upload_task(store, tid)
        if state in (5, 6):
            detail = wb_ops._ok(
                wb_ops.wb(store, "prices", wb_ops._query("/api/v2/history/goods/task", uploadID=tid, limit=100, offset=0))
            )
            errs = [
                r.get("errorText")
                for r in wb_ops._rows(detail.get("data") or {}, "historyGoods")
                if r.get("errorText")
            ]
            if errs:
                failed_msgs.extend(list(dict.fromkeys(errs))[:5])

    if failed_msgs:
        raise ValueError("WB 调价返回错误：" + "；".join(failed_msgs))

    detail = "已向「%s」提交 %d 个商品的%s（跳过未变更 %d 个，任务号 %s）。" % (
        store["name"],
        len(payload_rows),
        event_action,
        skipped,
        ", ".join(map(str, tasks)) or "—",
    )
    shared.event(event_action, detail, store["id"])
    cache.put(store["id"], "retryPrice", {row["nmID"]: True for row in payload_rows}, int(time.time()))
    invalidate_catalog_cache(store["id"])
    return {"submitted": len(payload_rows), "skipped": skipped, "tasks": tasks, "detail": detail}


def batch_update_prices(store, items):
    """Submit batch price/discount updates via WB upload/task and summarize receipts."""
    if not isinstance(items, list) or not 1 <= len(items) <= 1000:
        raise ValueError("每次最多批量调价 1 至 1000 个商品。")
    cleaned = {}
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
        if price_val is not None:
            cleaned[nm]["price"] = price_val
        if discount_val is not None:
            cleaned[nm]["discount"] = discount_val

    live = _price_map(store, list(cleaned.keys()))
    payload_rows = []
    skipped = 0
    for nm, upd in cleaned.items():
        cur = live.get(nm)
        if cur:
            same_price = "price" not in upd or (cur.get("price") == upd["price"] and cur.get("maxPrice") == upd["price"])
            same_disc = "discount" not in upd or cur.get("discount") == upd["discount"]
            if same_price and same_disc:
                skipped += 1
                continue
        payload_rows.append(upd)

    return _submit_price_payload(store, payload_rows, skipped, event_action="批量调价")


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

    new_d = cur_disc if cur_disc is not None else 0
    if disc_mode == "fixed":
        new_d = int(round(disc_val))
    elif disc_mode == "delta":
        new_d = int(round(new_d + disc_val))
    elif disc_mode != "keep":
        raise ValueError("折扣调整方式无效。")
    if disc_mode != "keep":
        if not 0 <= new_d <= 99:
            raise ValueError("计算后的折扣超出允许范围（0% 至 99%）：%s" % new_d)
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
):
    """Scan all active prices in the store and preview or submit store-wide price/discount updates."""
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

    matched = 0
    skipped = 0
    payload_rows = []
    preview = []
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
        upd, new_p, new_d = _compute_rule_target(cur_p, cur_max, cur_d, price_mode, p_num, disc_mode, d_num)
        if not upd:
            skipped += 1
            continue
        upd["nmID"] = int(nm)
        payload_rows.append(upd)
        if len(preview) < 30:
            est_net = round(new_p * (100 - (new_d or 0)) / 100.0, 2) if new_p is not None else None
            preview.append(
                {
                    "nmId": int(nm),
                    "vendorCode": vendor,
                    "oldPrice": cur_p,
                    "newPrice": upd.get("price"),
                    "oldDiscount": cur_d,
                    "newDiscount": upd.get("discount"),
                    "estimatedNet": est_net,
                }
            )

    if preview_only:
        return {
            "scanned": len(all_goods),
            "matched": matched,
            "changedCount": len(payload_rows),
            "skipped": skipped,
            "preview": preview,
        }
    return _submit_price_payload(store, payload_rows, skipped, event_action="全店批量调价")


def batch_update_stocks(store, warehouse_id, updates):
    """Update and verify warehouse SKU stock quantities in one selected FBS warehouse."""
    wid = wb_ops._number(warehouse_id, "目标仓库编号")
    wh_list = warehouses(store)
    wh_info = next((w for w in wh_list if w["id"] == wid), None)
    if not wh_info:
        raise ValueError("该店铺找不到目标仓库（或仓库已停用）。")
    if not isinstance(updates, list) or not 1 <= len(updates) <= 1000:
        raise ValueError("每次最多调整 1 至 1000 个商品规格的库存。")

    targets = {}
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
        targets[cid] = amt

    all_cids = list(targets.keys())
    current = _read_wh_stock(store, wid, all_cids)
    changed = [{"chrtId": cid, "amount": amt} for cid, amt in targets.items() if current.get(cid, 0) != amt]
    skipped = len(all_cids) - len(changed)

    if not changed:
        return {
            "warehouseId": wid,
            "warehouseName": wh_info["name"],
            "updatedCount": 0,
            "skippedCount": skipped,
            "detail": f"仓库「{wh_info['name']}」的所选规格库存均已为目标值，无需修改。",
        }

    url = f"/api/v3/stocks/{wid}"
    for off in range(0, len(changed), 1000):
        chunk = changed[off : off + 1000]
        wb_ops._ok(wb_ops.wb(store, "marketplace", url, method="PUT", body={"stocks": chunk}))
        observed = wb_ops._stock(store, wid, [row["chrtId"] for row in chunk])
        mismatch = [
            row["chrtId"] for row in chunk if observed.get(row["chrtId"], 0) != row["amount"]
        ]
        if mismatch:
            raise ValueError(
                "仓库「%s」有 %d 个规格库存回读未达目标值，请核查外部 ERP 是否覆盖库存。"
                % (wh_info["name"], len(mismatch))
            )
        cache.put(store["id"], "stock:" + str(wid), {row["chrtId"]: row["amount"] for row in chunk}, int(time.time()))

    detail = "仓库「%s」已更新并核对 %d 个规格库存（跳过无变化 %d 个）。" % (
        wh_info["name"],
        len(changed),
        skipped,
    )
    shared.event("批量调整库存", detail, store["id"])
    return {
        "warehouseId": wid,
        "warehouseName": wh_info["name"],
        "updatedCount": len(changed),
        "skippedCount": skipped,
        "detail": detail,
    }


def batch_trash(store, nm_ids, zero_stocks=True):
    """Optionally zero all FBS warehouse stocks first, then move selected cards to WB trash."""
    if not isinstance(nm_ids, list) or not 1 <= len(nm_ids) <= 200:
        raise ValueError("每次最多批量下架 1 至 200 个商品。")
    clean_ids = list(dict.fromkeys(wb_ops._number(x, "WB 商品编号") for x in nm_ids))

    zeroed_cards = 0
    if zero_stocks:
        wh_ids = [w["id"] for w in warehouses(store)]
        if wh_ids:
            all_sizes = []
            for nm in clean_ids:
                card = wb_ops._by_id(store, nm)
                if not card:
                    continue
                sizes = [
                    wb_ops._number(s.get("chrtID") or s.get("chrtId"), "规格编号")
                    for s in (card.get("sizes") or [])
                    if (s.get("chrtID") or s.get("chrtId"))
                ]
                if sizes:
                    all_sizes.extend(sizes)
                    zeroed_cards += 1
            unique_sizes = sorted(set(all_sizes))
            if unique_sizes:
                for wid in wh_ids:
                    wb_ops._clear_warehouse(store, wid, unique_sizes)

    for off in range(0, len(clean_ids), 1000):
        chunk = clean_ids[off : off + 1000]
        wb_ops._ok(
            wb_ops.wb(
                store,
                "content",
                "/content/v2/cards/delete/trash",
                method="POST",
                body={"nmIDs": chunk},
            )
        )

    confirmed = len(clean_ids)
    if len(clean_ids) <= 15:
        confirmed = sum(1 for nm in clean_ids if wb_ops._by_id(store, nm, trash=True))

    detail = "已将 %d 个商品移入回收站（已确认在回收站 %d 个%s）。" % (
        len(clean_ids),
        confirmed,
        "；下架前已清零 %d 个商品的全仓库存" % zeroed_cards if zero_stocks else "",
    )
    shared.event("批量下架删除商品", detail, store["id"])
    invalidate_catalog_cache(store["id"])
    return {"trashed": len(clean_ids), "confirmed": confirmed, "zeroedCards": zeroed_cards, "detail": detail}


def batch_recover(store, nm_ids):
    """Restore selected cards from WB trash back to active catalog."""
    if not isinstance(nm_ids, list) or not 1 <= len(nm_ids) <= 200:
        raise ValueError("每次最多恢复 1 至 200 个商品。")
    clean_ids = list(dict.fromkeys(wb_ops._number(x, "WB 商品编号") for x in nm_ids))
    for off in range(0, len(clean_ids), 1000):
        wb_ops._ok(
            wb_ops.wb(
                store,
                "content",
                "/content/v2/cards/recover",
                method="POST",
                body={"nmIDs": clean_ids[off : off + 1000]},
            )
        )
    detail = "已从回收站恢复 %d 个商品。" % len(clean_ids)
    shared.event("批量恢复商品", detail, store["id"])
    invalidate_catalog_cache(store["id"])
    return {"recovered": len(clean_ids), "detail": detail}
