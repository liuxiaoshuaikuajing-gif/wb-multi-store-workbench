"""Multi-store WB promo calendar overview and regular promotion batch join."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from urllib.parse import urlencode

import shared
import wb_ops


_PROMO_CACHE_LOCK = Lock()
_PROMO_CACHE = {}
_PROMO_CACHE_TTL = 45
SELLER_PORTAL_CALENDAR_URL = "https://seller.wildberries.cn/promo-calendar"


def _utc_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _promo_status(start_raw, end_raw, now):
    st = _parse_iso(start_raw)
    en = _parse_iso(end_raw)
    if en and en < now:
        return "ended", "已结束"
    if st and st > now:
        return "upcoming", "即将开始"
    return "active", "进行中"


def invalidate_cache(store_id=None):
    with _PROMO_CACHE_LOCK:
        if store_id is None:
            _PROMO_CACHE.clear()
        else:
            _PROMO_CACHE.pop(str(store_id), None)


def _fetch_store_promotions(store, now=None, force=False):
    sid = str(store["id"])
    now = now or datetime.now(timezone.utc)
    cached_at = monotonic()
    if not force:
        with _PROMO_CACHE_LOCK:
            hit = _PROMO_CACHE.get(sid)
            if hit and cached_at - hit[0] < _PROMO_CACHE_TTL:
                return [dict(item) for item in hit[1]]
    start_dt = _utc_iso(now - timedelta(days=7))
    end_dt = _utc_iso(now + timedelta(days=60))
    rows = []
    offset = 0
    while True:
        qs = urlencode(
            {
                "startDateTime": start_dt,
                "endDateTime": end_dt,
                "allPromo": "true",
                "limit": 1000,
                "offset": offset,
            }
        )
        reply = wb_ops._ok(wb_ops.wb(store, "calendar", "/api/v1/calendar/promotions?" + qs))
        batch = ((reply.get("data") or {}).get("promotions")) or []
        if not isinstance(batch, list):
            raise ValueError("WB 促销日历返回格式异常")
        rows.extend(item for item in batch if isinstance(item, dict) and item.get("id"))
        if len(batch) < 1000 or offset >= 5000:
            break
        offset += len(batch)

    details_by_id = {}
    promo_ids = list(dict.fromkeys(int(r["id"]) for r in rows))
    for idx in range(0, len(promo_ids), 50):
        chunk = promo_ids[idx : idx + 50]
        query = "&".join("promotionIDs=" + str(pid) for pid in chunk)
        det_reply = wb_ops._ok(
            wb_ops.wb(store, "calendar", "/api/v1/calendar/promotions/details?" + query)
        )
        for item in ((det_reply.get("data") or {}).get("promotions")) or []:
            if isinstance(item, dict) and item.get("id"):
                details_by_id[int(item["id"])] = item

    out = []
    for base in rows:
        pid = int(base["id"])
        det = details_by_id.get(pid) or {}
        ptype = str(det.get("type") or base.get("type") or "regular").strip().lower()
        start_at = str(det.get("startDateTime") or base.get("startDateTime") or "")
        end_at = str(det.get("endDateTime") or base.get("endDateTime") or "")
        st_code, st_label = _promo_status(start_at, end_at, now)
        out.append(
            {
                "storeId": sid,
                "storeName": store["name"],
                "promotionId": pid,
                "name": str(det.get("name") or base.get("name") or f"活动 {pid}"),
                "type": ptype,
                "startDateTime": start_at,
                "endDateTime": end_at,
                "status": st_code,
                "statusLabel": st_label,
                "description": str(det.get("description") or ""),
                "advantages": [str(a) for a in (det.get("advantages") or []) if a],
                "ranging": [r for r in (det.get("ranging") or []) if isinstance(r, dict)],
                "inActionTotal": int(det.get("inPromoActionTotal") or 0),
                "inActionLeftovers": int(det.get("inPromoActionLeftovers") or 0),
                "notInActionTotal": int(det.get("notInPromoActionTotal") or 0),
                "notInActionLeftovers": int(det.get("notInPromoActionLeftovers") or 0),
                "exceptionCount": int(det.get("exceptionProductsCount") or 0),
                "participationPct": int(det.get("participationPercentage") or 0),
                "canApiJoin": ptype != "auto" and st_code != "ended",
                "canApiViewItems": ptype != "auto",
                "portalUrl": SELLER_PORTAL_CALENDAR_URL,
            }
        )
    with _PROMO_CACHE_LOCK:
        _PROMO_CACHE[sid] = (monotonic(), out)
    return [dict(item) for item in out]


def promotions_overview(stores, promo_type="", status="", search="", force=False):
    """Fetch promotion calendar across formal stores with multi-store summary metrics."""
    formal = [s for s in (stores or []) if not s.get("sandbox")]
    now = datetime.now(timezone.utc)
    all_items = []
    warnings = []

    def run_store(st):
        try:
            full = shared.store(st["id"])
            return _fetch_store_promotions(full, now=now, force=force), ""
        except Exception as exc:
            return [], f"{st['name']}：{shared.short_error(exc)}"

    if formal:
        workers = min(6, len(formal))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for items, err in pool.map(run_store, formal):
                all_items.extend(items)
                if err:
                    warnings.append(err)

    summary = {
        "totalStores": len(formal),
        "failedStores": len(warnings),
        "totalPromos": len(all_items),
        "autoPromos": sum(1 for x in all_items if x["type"] == "auto"),
        "autoActiveOrUpcoming": sum(
            1 for x in all_items if x["type"] == "auto" and x["status"] in ("active", "upcoming")
        ),
        "regularPromos": sum(1 for x in all_items if x["type"] != "auto"),
        "autoInAction": sum(x["inActionTotal"] for x in all_items if x["type"] == "auto"),
        "autoNotInAction": sum(x["notInActionTotal"] for x in all_items if x["type"] == "auto"),
        "autoExceptions": sum(x["exceptionCount"] for x in all_items if x["type"] == "auto"),
    }

    want_type = str(promo_type or "").strip().lower()
    want_status = str(status or "").strip().lower()
    want_search = str(search or "").strip().lower()
    filtered = []
    for item in all_items:
        if want_type and item["type"] != want_type:
            continue
        if want_status and item["status"] != want_status:
            continue
        if want_search:
            hay = f"{item['storeName']} {item['name']} {item['promotionId']}".lower()
            if want_search not in hay:
                continue
        filtered.append(item)

    status_rank = {"active": 0, "upcoming": 1, "ended": 2}
    filtered.sort(
        key=lambda x: (
            0 if x["type"] == "auto" else 1,
            status_rank.get(x["status"], 9),
            x["startDateTime"] or "",
            x["storeName"],
            x["promotionId"],
        )
    )
    return {"items": filtered, "summary": summary, "warnings": warnings}


def _vendor_code_map(store, nm_ids):
    ids = [int(x) for x in dict.fromkeys(nm_ids) if int(x) > 0]
    out = {}
    for idx in range(0, len(ids), 200):
        chunk = ids[idx : idx + 200]
        reply = wb_ops._ok(
            wb_ops.wb(store, "prices", "/api/v2/list/goods/filter", method="POST", body={"nmList": chunk})
        )
        for row in wb_ops._rows(reply.get("data") or {}, "listGoods"):
            nm = row.get("nmID")
            if nm:
                out[int(nm)] = str(row.get("vendorCode") or "")
    return out


def _require_regular_promotion(store, promotion_id):
    pid = int(promotion_id)
    if pid <= 0:
        raise ValueError("促销活动编号无效。")
    det = wb_ops._ok(
        wb_ops.wb(store, "calendar", f"/api/v1/calendar/promotions/details?promotionIDs={pid}")
    )
    promos = ((det.get("data") or {}).get("promotions")) or []
    if not promos:
        raise ValueError("找不到该促销活动，或店铺暂无该活动权限。")
    info = promos[0]
    if str(info.get("type") or "").lower() == "auto":
        raise ValueError(
            "该活动属于平台自动促销（auto），WB 官方接口返回 422 且不支持通过 API 读取明细或加入/退出商品，请前往 WB 卖家后台处理。"
        )
    return info


def promotion_nomenclatures(store, promotion_id, in_action=False, page=1, page_size=50, search=""):
    """Fetch participating or eligible goods for a regular promotion with vendorCode enrichment."""
    if store.get("sandbox"):
        raise ValueError("沙盒店铺不支持促销日历接口，请选择正式店铺。")
    info = _require_regular_promotion(store, promotion_id)
    pid = int(promotion_id)
    page = max(1, int(page or 1))
    page_size = max(10, min(100, int(page_size or 50)))
    query_str = str(search or "").strip().lower()
    flag = "true" if in_action else "false"

    if not query_str:
        offset = (page - 1) * page_size
        qs = urlencode({"promotionID": pid, "inAction": flag, "limit": page_size, "offset": offset})
        try:
            reply = wb_ops._ok(wb_ops.wb(store, "calendar", "/api/v1/calendar/promotions/nomenclatures?" + qs))
        except shared.WBError as exc:
            if exc.status == 422:
                raise ValueError("WB 促销接口不支持读取该活动商品（可能为自动促销），请前往卖家后台查看。") from None
            raise
        raw = ((reply.get("data") or {}).get("nomenclatures")) or []
        total_hint = int(info.get("inPromoActionTotal" if in_action else "notInPromoActionTotal") or 0)
        has_more = len(raw) == page_size and (offset + len(raw) < total_hint or total_hint == 0)
        vcodes = _vendor_code_map(store, [r.get("id") for r in raw if r.get("id")]) if raw else {}
        items = [_format_nom(r, vcodes) for r in raw if isinstance(r, dict) and r.get("id")]
        return {
            "promotion": {
                "promotionId": pid,
                "name": str(info.get("name") or f"活动 {pid}"),
                "type": str(info.get("type") or "regular"),
                "inActionTotal": int(info.get("inPromoActionTotal") or 0),
                "notInActionTotal": int(info.get("notInPromoActionTotal") or 0),
            },
            "items": items,
            "page": page,
            "pageSize": page_size,
            "total": total_hint,
            "hasMore": has_more,
        }

    all_raw = []
    offset = 0
    while offset < 10000:
        qs = urlencode({"promotionID": pid, "inAction": flag, "limit": 1000, "offset": offset})
        reply = wb_ops._ok(wb_ops.wb(store, "calendar", "/api/v1/calendar/promotions/nomenclatures?" + qs))
        batch = ((reply.get("data") or {}).get("nomenclatures")) or []
        all_raw.extend(r for r in batch if isinstance(r, dict) and r.get("id"))
        if len(batch) < 1000:
            break
        offset += len(batch)
    vcodes = _vendor_code_map(store, [r["id"] for r in all_raw]) if all_raw else {}
    matched = [
        _format_nom(r, vcodes)
        for r in all_raw
        if query_str in str(r["id"]).lower() or query_str in vcodes.get(int(r["id"]), "").lower()
    ]
    start = (page - 1) * page_size
    slice_items = matched[start : start + page_size]
    return {
        "promotion": {
            "promotionId": pid,
            "name": str(info.get("name") or f"活动 {pid}"),
            "type": str(info.get("type") or "regular"),
            "inActionTotal": int(info.get("inPromoActionTotal") or 0),
            "notInActionTotal": int(info.get("notInPromoActionTotal") or 0),
        },
        "items": slice_items,
        "page": page,
        "pageSize": page_size,
        "total": len(matched),
        "hasMore": start + len(slice_items) < len(matched),
    }


def _format_nom(row, vcodes):
    nm = int(row["id"])
    return {
        "nmId": nm,
        "vendorCode": vcodes.get(nm, ""),
        "inAction": bool(row.get("inAction")),
        "price": row.get("price"),
        "planPrice": row.get("planPrice"),
        "discount": row.get("discount"),
        "planDiscount": row.get("planDiscount"),
        "currency": str(row.get("currencyCode") or ""),
    }


def join_promotion(store, promotion_id, nm_ids=None, *, join_all=False, upload_now=True):
    """Add selected or all eligible goods into a regular promotion via POST /api/v1/calendar/promotions/upload."""
    if store.get("sandbox"):
        raise ValueError("沙盒店铺不支持促销日历接口，请选择正式店铺。")
    if store.get("readonly") or not (int(store.get("scopes") or 0) & (1 << shared.CATEGORIES["prices"])):
        raise ValueError("该店铺令牌缺少「价格与折扣」写权限，无法加入促销。")
    info = _require_regular_promotion(store, promotion_id)
    pid = int(promotion_id)

    if join_all:
        targets = []
        offset = 0
        while offset < 20000:
            qs = urlencode({"promotionID": pid, "inAction": "false", "limit": 1000, "offset": offset})
            reply = wb_ops._ok(wb_ops.wb(store, "calendar", "/api/v1/calendar/promotions/nomenclatures?" + qs))
            batch = ((reply.get("data") or {}).get("nomenclatures")) or []
            targets.extend(int(r["id"]) for r in batch if isinstance(r, dict) and r.get("id"))
            if len(batch) < 1000:
                break
            offset += len(batch)
        targets = list(dict.fromkeys(targets))
    else:
        targets = []
        seen = set()
        for raw in nm_ids or []:
            try:
                val = int(raw)
            except (TypeError, ValueError):
                raise ValueError("WB 商品编号须为正整数。") from None
            if val <= 0:
                raise ValueError("WB 商品编号须为正整数。")
            if val not in seen:
                seen.add(val)
                targets.append(val)

    if not targets:
        raise ValueError("没有可加入该促销活动的商品。")

    tasks = []
    for idx in range(0, len(targets), 1000):
        chunk = targets[idx : idx + 1000]
        reply = wb_ops._ok(
            wb_ops.wb(
                store,
                "calendar",
                "/api/v1/calendar/promotions/upload",
                method="POST",
                body={"data": {"promotionID": pid, "uploadNow": bool(upload_now), "nomenclatures": chunk}},
            )
        )
        data = reply.get("data") or {}
        if data.get("uploadID") is not None:
            tasks.append(data["uploadID"])

    invalidate_cache(store["id"])
    promo_name = str(info.get("name") or f"活动 {pid}")
    mode_text = "立即生效" if upload_now else "活动开始时生效"
    detail = f"{store['name']} · {promo_name}（#{pid}）已提交加入 {len(targets)} 个商品（{mode_text}）"
    shared.event("批量加入促销活动", detail, store["id"])
    return {
        "ok": True,
        "promotionId": pid,
        "promotionName": promo_name,
        "submitted": len(targets),
        "uploadNow": bool(upload_now),
        "uploadIds": tasks,
        "message": detail,
    }
