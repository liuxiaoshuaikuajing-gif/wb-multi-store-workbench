import argparse
import io
import json
import mimetypes
import os
import re
import socket
import threading
import time
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import orders_sync
import auth
import customer_schedule
import discount_daily
import history
import shared
import wb_catalog
import wb_ops
import wb_promotions
import workflow

COOKIE_NAME = "wb_desk_session"


class UnauthorizedError(PermissionError):
    pass


def _extension_zip_bytes(folder_name="extension"):
    """Build an in-memory ZIP archive of a browser extension directory, excluding dev tests."""
    root_dir = (shared.ROOT / folder_name).resolve()
    if not root_dir.is_dir():
        raise ValueError("找不到扩展目录。")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(root_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(root_dir)
            if any(part in ("tests", "__pycache__", ".git") for part in rel.parts):
                continue
            zf.write(file_path, f"{folder_name}/{rel.as_posix()}")
    return buf.getvalue()


def _resolve_user(user):
    if user is not None:
        return user
    if not auth.is_configured():
        return auth.local_bootstrap_admin()
    raise UnauthorizedError("请先登录工作台。")


def _allowed_store_ids(user):
    if user.get("role") == "admin" or user.get("storeScope") == "all":
        return None
    return [s["id"] for s in auth.visible_stores(user, shared.stores())]


def _require_store_access(user, sid):
    if not auth.can_access_store(user, sid):
        raise PermissionError("当前账号无权操作该店铺。")


def require_write(s, *areas):
    if s["readonly"] or s["expires"] <= time.time():
        raise ValueError("该店铺的令牌只读或已过期，请更换读写令牌。")
    for area in areas:
        if not s["sandbox"] and not s["scopes"] & (1 << shared.CATEGORIES[area]):
            raise ValueError("该令牌缺少所需的 WB 接口类别：" + area)


def selected(value, user=None, store_ids=None):
    if store_ids:
        clean_ids = [str(x).strip() for x in store_ids if str(x).strip()]
        if clean_ids:
            if user is not None:
                for item_id in clean_ids:
                    _require_store_access(user, item_id)
            ph = ",".join("?" for _ in clean_ids)
            return (
                f"store_id IN (SELECT id FROM stores WHERE id IN ({ph}) AND removed_at IS NULL)",
                clean_ids,
            )
    if value:
        if user is not None:
            _require_store_access(user, value)
        return "store_id IN (SELECT id FROM stores WHERE id=? AND removed_at IS NULL)", [value]
    if user is not None:
        allowed = _allowed_store_ids(user)
        if allowed is not None:
            if not allowed:
                return "0", []
            ph = ",".join("?" for _ in allowed)
            return (
                f"store_id IN (SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL AND id IN ({ph}))",
                list(allowed),
            )
    return "store_id IN (SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL)", []


def _parse_overview_dates(days=30, start_date="", end_date=""):
    today = datetime.now(workflow.CN).date()
    start_raw = str(start_date or "").strip()
    end_raw = str(end_date or "").strip()
    if start_raw or end_raw:
        try:
            end_d = datetime.strptime(end_raw, "%Y-%m-%d").date() if end_raw else today
            start_d = datetime.strptime(start_raw, "%Y-%m-%d").date() if start_raw else end_d
        except ValueError:
            raise ValueError("日期格式无效，应为 YYYY-MM-DD。") from None
        if start_d > end_d:
            raise ValueError("开始日期不能晚于结束日期。")
        if (end_d - start_d).days >= 90:
            raise ValueError("单次查看日期跨度不能超过 90 天。")
        return start_d, end_d
    span = max(1, min(90, int(days or 30)))
    return today - timedelta(days=span - 1), today


def _empty_status_buckets():
    return {
        key: {"key": key, "label": label, "count": 0, "amount": 0.0}
        for key, label in orders_sync.LIFECYCLE_LABELS.items()
    }


def overview(sid, days=30, user=None, start_date="", end_date="", store_ids=None):
    clean_multi = [str(x).strip() for x in (store_ids or []) if str(x).strip()]
    where, args = selected(sid, user, store_ids=clean_multi)
    allowed = None if user is None else _allowed_store_ids(user)
    if clean_multi:
        allowed = clean_multi
    elif sid:
        allowed = [sid]
    today = datetime.now(workflow.CN).date()
    start_d, end_d = _parse_overview_dates(days, start_date, end_date)
    begin = start_d.isoformat()
    end = end_d.isoformat()
    span_days = (end_d - start_d).days + 1
    with closing(shared.db()) as c:
        points = {
            r[0]: dict(r)
            for r in c.execute(
                """SELECT substr(created_at,1,10) day, count(*) orders,
            COALESCE(SUM(CAST(seller_price AS REAL)),0) sales, COUNT(seller_price) priced FROM wb_orders
            WHERE """
                + where
                + " AND is_canceled=0 AND substr(created_at,1,10)>=? AND substr(created_at,1,10)<=? GROUP BY day",
                args + [begin, end],
            )
        }
        threshold = orders_sync.current_threshold(agent_id=auth.tenant_id(user) if user else None)

        def warns(cost, price, invalid, canceled):
            return int(
                not canceled and not invalid and orders_sync.cost_state(cost, price, threshold)["warning"] == "预警"
            )

        c.create_function("cost_warning", 4, warns)
        counts = c.execute(
            """SELECT count(*) total,
            SUM(CASE WHEN is_canceled=0 AND cost_invalid=0 AND (cost IS NULL OR cost='') THEN 1 ELSE 0 END) pending,
            SUM(cost_warning(cost,seller_price,cost_invalid,is_canceled)) warning
            FROM wb_orders WHERE """
            + where,
            args,
        ).fetchone()
        today_row = c.execute(
            """SELECT count(*) orders,
            COALESCE(SUM(CAST(seller_price AS REAL)),0) sales, COUNT(seller_price) priced FROM wb_orders
            WHERE """
            + where
            + " AND is_canceled=0 AND substr(created_at,1,10)=?",
            args + [today.isoformat()],
        ).fetchone()

        status_summary = _empty_status_buckets()
        transit_shipping = 0
        transit_preparing = 0
        total_status_count = 0
        total_status_amount = 0.0
        by_store_map = {}

        for r in c.execute(
            """SELECT store_id, store_name, supplier_status, wb_status, is_canceled, seller_price, order_amount
               FROM wb_orders WHERE """
            + where
            + " AND substr(created_at,1,10)>=? AND substr(created_at,1,10)<=?",
            args + [begin, end],
        ):
            lc, _, sub = orders_sync.classify_order_lifecycle(
                r["supplier_status"], r["wb_status"], r["is_canceled"]
            )
            sp = r["seller_price"]
            oa = r["order_amount"]
            raw_amt = float(sp) if sp not in (None, "") and float(sp) > 0 else (float(oa) if oa not in (None, "") else 0.0)
            status_summary[lc]["count"] += 1
            status_summary[lc]["amount"] += raw_amt
            total_status_count += 1
            total_status_amount += raw_amt
            if lc == "in_transit":
                if sub == "shipping":
                    transit_shipping += 1
                else:
                    transit_preparing += 1
            st_entry = by_store_map.setdefault(
                r["store_id"],
                {
                    "storeId": r["store_id"],
                    "storeName": r["store_name"],
                    "totalCount": 0,
                    "totalAmount": 0.0,
                    **_empty_status_buckets(),
                },
            )
            st_entry["totalCount"] += 1
            st_entry["totalAmount"] += raw_amt
            st_entry[lc]["count"] += 1
            st_entry[lc]["amount"] += raw_amt

        for entry in status_summary.values():
            entry["amount"] = round(entry["amount"], 2)
        by_store = sorted(by_store_map.values(), key=lambda x: (-x["totalCount"], x["storeName"]))
        for st_entry in by_store:
            st_entry["totalAmount"] = round(st_entry["totalAmount"], 2)
            for k in orders_sync.LIFECYCLE_LABELS:
                st_entry[k]["amount"] = round(st_entry[k]["amount"], 2)

        case_count = c.execute(
            "SELECT count(*) FROM rights_cases WHERE "
            + where
            + " AND (status<>'trashed' OR submitted_at IS NULL)",
            args,
        ).fetchone()[0]
        queue_count = discount_daily.pending_count(sid if not clean_multi else "", allowed)
        fresh = c.execute("SELECT max(watermark) FROM order_sync_state WHERE " + where, args).fetchone()[0]
        recent = [
            orders_sync.decorated(dict(r), threshold)
            for r in c.execute(
                "SELECT * FROM wb_orders WHERE "
                + where
                + " AND substr(created_at,1,10)>=? AND substr(created_at,1,10)<=? ORDER BY created_at DESC LIMIT 12",
                args + [begin, end],
            )
        ]
    trend = []
    for i in range(span_days):
        day = (start_d + timedelta(days=i)).isoformat()
        trend.append(points.get(day, {"day": day, "orders": 0, "sales": 0, "priced": 0}))
    period_orders = sum(p["orders"] for p in trend)
    period_sales = round(sum(float(p["sales"] or 0) for p in trend), 2)
    period_priced = sum(p["priced"] for p in trend)
    return {
        "trend": trend,
        "dateRange": {"startDate": begin, "endDate": end, "days": span_days},
        "period": {"orders": period_orders, "sales": period_sales, "priced": period_priced},
        "today": {
            "day": today.isoformat(),
            "orders": int(today_row["orders"] or 0),
            "sales": round(float(today_row["sales"] or 0), 2),
            "priced": int(today_row["priced"] or 0),
        },
        "statusSummary": {
            "totalCount": total_status_count,
            "totalAmount": round(total_status_amount, 2),
            "transitShipping": transit_shipping,
            "transitPreparing": transit_preparing,
            "buckets": status_summary,
        },
        "statusByStore": by_store,
        "pending": counts["pending"] or 0,
        "warnings": counts["warning"] or 0,
        "total": counts["total"],
        "cases": case_count,
        "queue": queue_count,
        "lastSync": fresh,
        "recent": recent,
    }


def config(user=None):
    tid = auth.tenant_id(user) if user else None
    can_settings = user is None or auth.has_feature(user, "settings")
    conf = {
        k: shared.setting(k, agent_id=tid)
        for k in shared.DEFAULT_CONFIG
        if can_settings
        or k
        in (
            "threshold",
            "feishu_url",
            "feishu_old_url",
            "feishu_monthly",
            "feishu_old_since",
            "daily_time",
            "cost_interval",
            "schedule_enabled",
        )
    }
    conf.update(workflow.purchase_status(agent_id=tid))
    app_id, _ = shared.feishu_credentials(agent_id=tid) if can_settings else ("", "")
    conf.update(
        {
            "feishuConnected": bool(shared.setting("feishu_auth", agent_id=tid)) if not can_settings else bool(app_id),
            "feishuApp": app_id,
            "extensionAvailable": (shared.ROOT / "extension").is_dir(),
            "extensionPath": str(shared.ROOT / "extension") if (shared.ROOT / "extension").is_dir() else "",
            "arbitrationExtensionPath": str(shared.ROOT / "arbitration-extension"),
            "feishuBusinessUrl": orders_sync.business_sheet_url("new", agent_id=tid),
            "feishuOldBusinessUrl": orders_sync.business_sheet_url("old", agent_id=tid),
        }
    )
    return conf


def _enriched_stores(user):
    stores = auth.visible_stores(user, shared.stores())
    if user and user.get("role") == "admin":
        agent_names = {}
        try:
            with closing(shared.db()) as c:
                agent_names = dict(
                    c.execute("SELECT id, display_name FROM users WHERE role='agent'").fetchall()
                )
        except Exception:
            pass
        for s in stores:
            aid = s.get("owner_agent_id")
            s["ownerAgentName"] = agent_names.get(aid, "") if aid else ""
    return stores


def _log_actors(user):
    if not user or user.get("role") not in ("admin", "agent"):
        return []
    try:
        with closing(shared.db()) as c:
            if user["role"] == "agent":
                rows = c.execute(
                    "SELECT id,username,display_name,role,parent_id FROM users WHERE id=? OR parent_id=? ORDER BY (role='agent') DESC,id ASC",
                    (int(user["id"]), int(user["id"])),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id,username,display_name,role,parent_id FROM users ORDER BY (role='admin') DESC,(role='agent') DESC,id ASC"
                ).fetchall()
        return [
            {
                "id": r["id"],
                "username": r["username"],
                "displayName": r["display_name"],
                "role": r["role"],
                "parentId": r["parent_id"],
            }
            for r in rows
        ]
    except Exception:
        return []


def list_queue(sid, paging=None, user=None):
    where, args = selected(sid, user)
    with closing(shared.db()) as c:
        if paging is not None:
            status = paging.get("status", "").strip()
            if status:
                where += " AND stage=?"
                args.append(status)
            # Only a review belonging to this exact listing and discount submission can replace its result.
            source = """(
                SELECT l.id,l.store_id,s.name AS store_name,l.vendor,l.nm,l.task,l.created,
                       COALESCE(d.state,l.stage) AS stage,COALESCE(d.detail,l.detail) AS detail,
                       COALESCE(d.updated,l.updated) AS updated
                FROM listings l JOIN stores s ON s.id=l.store_id
                LEFT JOIN discount_items d ON d.store_id=l.store_id AND d.nm=l.nm
                    AND d.vendor=l.vendor AND d.task=l.task AND l.task<>0 AND l.stage='折扣失败'
                    AND (d.review_evidence=1 OR d.review_info IS NOT NULL)
            ) AS queue"""
            return history.query_page(
                c,
                paging,
                columns="*",
                source=source,
                where=where,
                args=args,
                order="updated DESC,id DESC",
                searchable=(
                    "store_name",
                    "store_id",
                    "vendor",
                    "nm",
                    "stage",
                    "detail",
                    "datetime(updated,'unixepoch','+8 hours')",
                    "strftime('%m/%d %H:%M',updated,'unixepoch','+8 hours')",
                ),
            )
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM listings WHERE " + where + " ORDER BY updated DESC,id DESC LIMIT 200", args
            )
        ]


def public_store(s):
    return {
        k: s[k]
        for k in ("id", "name", "sandbox", "readonly", "scopes", "expires", "checked", "client_id")
        if k in s
    }


@lru_cache(maxsize=64)
def load_thumbnail(url):
    from orders_feishu import _get_bytes, _safe_cdn

    _safe_cdn(url)
    raw = _get_bytes(Request(url, headers={"Accept": "image/*", "User-Agent": "WB-Desk/1"}), 2 * 1024 * 1024)
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return raw, "image/webp"
    for signature, mime in (
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"GIF8", "image/gif"),
    ):
        if raw.startswith(signature):
            return raw, mime
    raise ValueError("商品主图格式无法显示。")


def order_thumbnail(store_id, order_id, user=None):
    user = _resolve_user(user)
    auth.require_feature(user, "orders", "overview")
    _require_store_access(user, store_id)
    with closing(shared.db()) as conn:
        row = conn.execute(
            """SELECT o.image_url FROM wb_orders o JOIN stores s ON s.id=o.store_id
               WHERE o.store_id=? AND o.order_id=? AND s.removed_at IS NULL""",
            (store_id, order_id),
        ).fetchone()
    if not row or not row[0]:
        raise ValueError("该订单尚无主图。")
    return load_thumbnail(row[0])


def product_thumbnail(store_id, nm_id, user=None):
    user = _resolve_user(user)
    auth.require_feature(user, "products", "messages", "rights", "listings", "orders")
    _require_store_access(user, store_id)
    s = shared.store(store_id)
    url = wb_ops.product_image_url(s, nm_id)
    if not url:
        raise ValueError("该商品暂无主图。")
    return load_thumbnail(url)


def _match_arbitration_store(user, store_id="", store_name=""):
    visible = [s for s in auth.visible_stores(user, shared.stores()) if not s["sandbox"]]
    if not visible:
        visible = auth.visible_stores(user, shared.stores())
    sid = str(store_id or "").strip()
    if sid:
        found = next((s for s in visible if s["id"] == sid), None)
        if not found:
            raise PermissionError("当前账号无权操作该店铺，或店铺不存在。")
        return shared.store(found["id"])
    name = str(store_name or "").strip()
    if not name:
        raise ValueError("请指定或识别目标店铺。")
    exact = next((s for s in visible if s["name"] == name), None)
    if not exact:
        low = name.lower()
        exact = next((s for s in visible if s["name"].lower() == low), None)
    if not exact:
        low = name.lower()
        candidates = [s for s in visible if s["name"].lower() in low or low in s["name"].lower()]
        if len(candidates) == 1:
            exact = candidates[0]
    if not exact:
        raise ValueError("未匹配到工作台店铺「%s」，请在插件下拉框中手动选择。" % name[:60])
    return shared.store(exact["id"])


def get_api(path, q, user=None):
    sid = q.get("store", "")
    if path == "health":
        return {"app": "wb-desk-local", "ok": True}
    user = _resolve_user(user)
    with shared.actor_context(user):
        return _get_api_inner(path, q, sid, user)


def _get_api_inner(path, q, sid, user):
    allowed = _allowed_store_ids(user)
    if path == "init":
        branding = auth.resolve_branding(user, host=q.get("_host", ""), brand_slug=q.get("brand", ""))
        res = {
            "stores": _enriched_stores(user),
            "settings": config(user),
            "user": user,
            "features": auth.FEATURES,
            "branding": branding,
            "logActors": _log_actors(user),
            "date": datetime.now(workflow.CN).isoformat(),
        }
        if user.get("role") == "admin":
            res["agents"] = [
                {"id": a["id"], "username": a["username"], "displayName": a["displayName"]}
                for a in auth.list_agents_summary()
            ]
        return res
    if path == "users":
        if user.get("role") not in ("admin", "agent"):
            raise PermissionError("仅主账户或代理账户可管理子账户。")
        out = {
            "users": auth.list_users(acting_user=user),
            "features": auth.FEATURES,
            "stores": _enriched_stores(user),
        }
        if user.get("role") == "admin":
            out["agents"] = auth.list_agents_summary()
        return out
    if path == "agents":
        if user.get("role") != "admin":
            raise PermissionError("仅总账户可管理代理商。")
        return {"agents": auth.list_agents_summary(), "features": auth.FEATURES}
    if path == "agents/detail":
        if user.get("role") != "admin":
            raise PermissionError("仅总账户可查看代理详情。")
        return auth.agent_detail(int(q["id"]))
    if path == "arbitration/tokens":
        auth.require_feature(user, "rights")
        if user.get("id") is None:
            return {"needsAdmin": True, "tokens": []}
        return {"needsAdmin": False, "tokens": auth.list_arbitration_tokens(user["id"])}
    if path == "overview":
        auth.require_feature(user, "overview")
        raw_stores = [x.strip() for x in q.get("stores", "").split(",") if x.strip()]
        return overview(
            sid,
            q.get("days", 30),
            user,
            start_date=q.get("startDate", ""),
            end_date=q.get("endDate", ""),
            store_ids=raw_stores,
        )
    if path == "settings":
        auth.require_feature(user, "settings")
        return config(user)
    if path == "stores":
        return _enriched_stores(user)
    if path == "orders":
        auth.require_feature(user, "orders")
        term = q.get("search", "").strip()
        where, args = selected(sid, user)
        if term:
            where += " AND (instr(order_id,?) OR instr(lower(article),lower(?)) OR instr(nm_id,?) OR instr(store_name,?))"
            args.extend([term] * 4)
        offset = max(0, int(q.get("offset", 0)))
        with closing(shared.db()) as c:
            groups = dict(c.execute("SELECT id, store_group FROM stores"))
            rs = c.execute("SELECT * FROM wb_orders WHERE " + where + " ORDER BY created_at DESC", args)
            threshold = orders_sync.current_threshold(agent_id=auth.tenant_id(user))
            status = q.get("status")
            found = 0
            rows = []
            for r in rs:
                d = orders_sync.decorated(dict(r), threshold)
                d["store_group"] = groups.get(d["store_id"], "new")
                if status and d["warning"] != status:
                    continue
                if offset <= found < offset + 50:
                    rows.append(d)
                found += 1
            return {"items": rows, "total": found}
    if path == "queue":
        auth.require_feature(user, "listings")
        paged = any(key in q for key in ("page", "pageSize", "search", "status"))
        return list_queue(sid, q if paged else None, user)
    if path == "discount/results":
        auth.require_feature(user, "listings")
        paged = any(key in q for key in ("page", "pageSize", "search"))
        return discount_daily.results(sid, q if paged else None, allowed)
    if path == "discount/reviews":
        auth.require_feature(user, "listings")
        return discount_daily.review_results(sid, allowed)
    if path == "discount/rules":
        auth.require_feature(user, "listings")
        return discount_daily.all_rules(allowed)
    if path == "logs":
        auth.require_feature(user, "logs")
        if sid:
            _require_store_access(user, sid)
        if "section" in q:
            return history.log_page(q["section"], sid, q, allowed, user=user)
        with closing(shared.db()) as c:
            if allowed is None:
                events = [dict(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 80")]
            elif not allowed:
                events = []
            else:
                ph = ",".join("?" for _ in allowed)
                events = [
                    dict(r)
                    for r in c.execute(
                        f"SELECT * FROM events WHERE store_id IN ({ph}) ORDER BY id DESC LIMIT 80", allowed
                    )
                ]
            issues = orders_sync.list_sync_issues()
            if allowed is not None:
                aset = set(allowed)
                issues = [i for i in issues if i["store_id"] in aset]
            return {
                "events": events,
                "jobs": [dict(r) for r in c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 30")],
                "issues": issues,
            }
    if path == "job":
        with closing(shared.db()) as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (int(q["id"]),)).fetchone()
            if row:
                return dict(row)
            raise ValueError("任务不存在。")
    if path == "messages" and not sid:
        auth.require_feature(user, "messages")
        visible = [s for s in auth.visible_stores(user, shared.stores()) if not s["sandbox"]]
        return wb_ops.all_messages(
            visible,
            q.get("kind", "feedback"),
            q.get("answered") == "1",
            page=int(q.get("page", 1)),
            page_size=int(q.get("pageSize", 30)),
            search=q.get("search", ""),
            rating=q.get("rating", ""),
            refresh=q.get("refresh") == "1",
        )
    if path == "cases" and not sid:
        auth.require_feature(user, "rights")
        visible = [s for s in auth.visible_stores(user, shared.stores()) if not s["sandbox"]]
        return wb_ops.all_cases(visible)
    if path == "promotions":
        auth.require_feature(user, "promotions")
        if sid:
            _require_store_access(user, sid)
            target_stores = [shared.store(sid)]
        else:
            target_stores = [st for st in auth.visible_stores(user, shared.stores()) if not st["sandbox"]]
        return wb_promotions.promotions_overview(
            target_stores,
            promo_type=q.get("type", ""),
            status=q.get("status", ""),
            search=q.get("search", ""),
            force=q.get("refresh") == "1",
        )
    _require_store_access(user, sid)
    s = shared.store(sid)
    if path == "discount/rule":
        auth.require_feature(user, "listings")
        return discount_daily.rule(s)
    if path == "customer/schedule":
        auth.require_feature(user, "messages")
        return customer_schedule.config(s)
    if path == "products":
        auth.require_feature(user, "products", "listings")
        return wb_ops.products(s, q.get("search", ""), 50)
    if path == "catalog":
        auth.require_feature(user, "products")
        raw_cursor = q.get("cursor", "").strip()
        cursor = json.loads(raw_cursor) if raw_cursor else None
        raw_wh = q.get("warehouseId", "").strip()
        wh_id = int(raw_wh) if raw_wh.isdigit() else None
        return wb_catalog.catalog_page(
            s,
            search=q.get("search", ""),
            limit=int(q.get("limit", 40)),
            cursor=cursor,
            trash=q.get("trash") == "1",
            warehouse_id=wh_id,
        )
    if path == "promotions/nomenclatures":
        auth.require_feature(user, "promotions")
        return wb_promotions.promotion_nomenclatures(
            s,
            q.get("promotionId", 0),
            in_action=q.get("inAction") == "1",
            page=int(q.get("page", 1)),
            page_size=int(q.get("pageSize", 50)),
            search=q.get("search", ""),
        )
    if path == "messages":
        auth.require_feature(user, "messages")
        if any(k in q for k in ("page", "pageSize", "search", "rating", "refresh")):
            return wb_ops.all_messages(
                [s],
                q.get("kind", "feedback"),
                q.get("answered") == "1",
                page=int(q.get("page", 1)),
                page_size=int(q.get("pageSize", 30)),
                search=q.get("search", ""),
                rating=q.get("rating", ""),
                refresh=q.get("refresh") == "1",
            )
        return wb_ops.messages(
            s,
            q.get("kind", "feedback"),
            q.get("answered") == "1",
            30,
            int(q.get("offset", 0)),
            include_images=True,
        )
    if path == "templates":
        auth.require_feature(user, "messages")
        customer_schedule.seed(s["id"])
        return wb_ops.templates(s)
    if path == "cases":
        auth.require_feature(user, "rights")
        return wb_ops.cases(s)
    if path == "case-pdf":
        auth.require_feature(user, "rights")
        return wb_ops.case_pdf(s, int(q["id"]))
    raise ValueError("未知接口。")


def post_api(path, b, user=None):
    user = _resolve_user(user)
    with shared.actor_context(user):
        return _post_api_inner(path, b, user)


def _post_api_inner(path, b, user):
    tid = auth.tenant_id(user)
    if path == "auth/password":
        if user.get("id") is None:
            raise ValueError("当前为未设密码的本机过渡状态，请先初始化总账户。")
        return auth.change_own_password(user["id"], b.get("oldPassword", ""), b.get("newPassword", ""))
    if path == "users/save":
        if user.get("role") not in ("admin", "agent"):
            raise PermissionError("仅主账户或代理账户可管理子账户。")
        return auth.save_user(b, acting_user=user)
    if path == "users/delete":
        if user.get("role") not in ("admin", "agent"):
            raise PermissionError("仅主账户或代理账户可删除子账户。")
        return auth.delete_user(b.get("id"), acting_user=user)
    if path == "agents/save":
        if user.get("role") != "admin":
            raise PermissionError("仅总账户可管理代理商。")
        saved = auth.save_user({**b, "role": "agent"}, acting_user=user)
        brand_fields = ("brandName", "brandSub", "brandMark", "accentColor", "slug", "domain", "footerText")
        if any(k in b for k in brand_fields):
            auth.save_agent_branding(saved["id"], b)
        saved["branding"] = auth.get_agent_branding(saved["id"])
        return saved
    if path == "agents/branding":
        if user.get("role") != "admin":
            raise PermissionError("仅总账户可配置代理贴牌。")
        return auth.save_agent_branding(b.get("agentId"), b)
    if path == "agents/delete":
        if user.get("role") != "admin":
            raise PermissionError("仅总账户可删除代理商。")
        return auth.delete_user(b.get("id"), acting_user=user)
    if path == "arbitration/token":
        auth.require_feature(user, "rights")
        return auth.create_arbitration_token(user, b.get("label", ""))
    if path == "arbitration/tokens/revoke":
        auth.require_feature(user, "rights")
        if user.get("id") is not None:
            return auth.revoke_arbitration_tokens(user["id"])
        return {"ok": True}
    if path == "settings":
        auth.require_feature(user, "settings")
        v = {}
        for k in shared.DEFAULT_CONFIG:
            if k not in b:
                continue
            sv = str(b[k]).strip()
            if k == "threshold":
                value = orders_sync.decimal_value(sv)
                if value is None or not 0 <= value <= 1000:
                    raise ValueError("预警阈值须为 0 至 1000 之间的百分数。")
            if k == "daily_time" and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", sv):
                raise ValueError("时间格式应为 HH:MM。")
            if k == "cost_interval" and (not sv.isdigit() or not 1 <= int(sv) <= 1440):
                raise ValueError("成本检查间隔为 1 至 1440 分钟。")
            if k in ("schedule_enabled", "feishu_monthly") and sv not in ("1", "0"):
                raise ValueError("开关选项无效。")
            if k in ("feishu_url", "feishu_old_url"):
                if k == "feishu_old_url" and not sv:
                    v[k] = ""
                    continue
                u = urlsplit(sv)
                if not (
                    u.scheme == "https"
                    and (u.hostname or "").endswith(".feishu.cn")
                    and not u.username
                    and not u.password
                    and u.port in (None, 443)
                    and re.fullmatch(r"/(wiki|sheets)/[A-Za-z0-9]+/?", u.path)
                ):
                    raise ValueError("请输入飞书知识库或电子表格 HTTPS 链接。")
            if k in ("feishu_sheet_id", "feishu_old_sheet_id") and sv and not re.fullmatch(r"[\w-]{1,100}", sv):
                raise ValueError("工作表 ID 格式不正确。")
            if k == "feishu_old_since" and sv:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))?", sv):
                    raise ValueError("老店铺起始日期格式应为 YYYY-MM-DD。")
            v[k] = sv
        if b.get("feishuSecret"):
            shared.save_feishu(str(b.get("feishuApp", "")).strip(), str(b["feishuSecret"]).strip(), agent_id=tid)
        if (
            v.get("feishu_url")
            and v["feishu_url"] != shared.setting("feishu_url", agent_id=tid)
            and "feishu_sheet_id" not in v
        ):
            v["feishu_sheet_id"] = ""
        if (
            "feishu_old_url" in v
            and v["feishu_old_url"] != shared.setting("feishu_old_url", agent_id=tid)
            and "feishu_old_sheet_id" not in v
        ):
            v["feishu_old_sheet_id"] = ""
        workflow.save_settings(v, agent_id=tid)
        shared.event("保存工作台设置")
        return config(user)
    if path == "stores/add":
        auth.require_feature(user, "stores")
        token = str(b.get("token", "")).strip()
        group = str(b.get("group", "new")).strip() or "new"
        meta = shared.token_meta(token)
        actual = shared.check_store(dict(meta, token=token))
        sid = shared.save_store(
            str(b.get("name", "")).strip() or actual,
            token,
            True,
            store_group=group,
            owner_agent_id=tid,
        )
        shared.event("接入店铺", "API 认证已通过（%s）" % ("老店铺" if group == "old" else "新店铺"), sid)
        return {"id": sid}
    if path == "stores/group":
        auth.require_feature(user, "stores")
        _require_store_access(user, str(b.get("store", "")).strip())
        return shared.set_store_group(str(b.get("store", "")).strip(), str(b.get("group", "")).strip())
    if path == "stores/remove":
        auth.require_feature(user, "stores")
        sid = b.get("store")
        if not isinstance(sid, str) or not sid or b.get("confirmation") != sid:
            raise ValueError("请确认要从工作台删除的具体店铺。")
        _require_store_access(user, sid)
        return shared.remove_store(sid, b.get("version"))
    if path == "sync":
        auth.require_feature(user, "orders", "overview")
        req_stores = b.get("stores") if isinstance(b.get("stores"), list) and b.get("stores") else b.get("store")
        ids = auth.filter_store_ids(user, req_stores)
        if not ids:
            raise ValueError("当前账号名下没有可同步的店铺。")
        do_export = bool(b.get("export", False))
        if do_export and any(shared.store(i)["sandbox"] for i in ids):
            raise ValueError("沙盒订单仅同步到本地，采购业务表只接收正式店铺订单。")
        raw_days = b.get("days")
        history_days = (
            max(1, min(89, int(raw_days)))
            if raw_days not in (None, "")
            else (None if do_export else 30)
        )
        since_val = (shared.setting("purchase_since", agent_id=tid) or None) if do_export else None
        p_limit = 15 if (history_days and not do_export) else -1
        return workflow.job(
            "同步 FBS 订单",
            lambda: workflow.sync(
                ids, export=do_export, since_created=since_val, history_days=history_days, photo_limit=p_limit
            ),
            "order-sync",
        )
    if path == "orders/warm":
        auth.require_feature(user, "orders")
        ids = auth.filter_store_ids(user, "")

        def warm():
            result = orders_sync.warm_orders(ids, days=7, enrich=True)
            detail = "已读取 {successful}/{stores} 家正式店，新增 {inserted} 笔订单，核准 {matched} 笔售价。".format(
                **result
            )
            if result["errors"]:
                raise ValueError(detail + "另有 %s 项异常，请查看同步问题。" % result["errors"])
            return detail

        return workflow.job("首次读取近七天订单", warm, "order-sync")
    if path == "orders/recheck-prices":
        auth.require_feature(user, "orders")
        ids = auth.filter_store_ids(user, b.get("store"))
        if any(shared.store(i)["sandbox"] for i in ids):
            raise ValueError("订单流核价需要正式店铺。")

        def check_prices():
            result = orders_sync.recheck_prices(ids)
            detail = "已核查 {stores} 家正式店，补齐 {matched} 笔售价，仍有 {remaining} 笔待核。".format(
                **result
            )
            if result["errors"]:
                raise ValueError(detail + "另有 %s 项接口异常，请查看同步问题。" % result["errors"])
            reasons = "、".join("%s %s 笔" % item for item in result["unmatchedReasons"].items())
            return detail + reasons

        return workflow.job("重查订单卖家售价", check_prices, "price-recheck")
    if path in ("feishu/sync", "feishu/costs"):
        auth.require_feature(user, "orders", "settings")
        ids = auth.filter_store_ids(user, b.get("store"))
        if any(shared.store(i)["sandbox"] for i in ids):
            raise ValueError("沙盒订单不导出至采购业务表。")
        if path == "feishu/costs":
            return workflow.job("回读飞书采购成本", lambda: workflow.poll_costs(ids), "feishu")
        since_val = shared.setting("purchase_since", agent_id=tid) or None
        return workflow.job("同步飞书采购表", lambda: workflow.feishu_sync(ids, since_created=since_val), "feishu")
    if path == "feishu/check":
        auth.require_feature(user, "settings")
        from orders_feishu import SheetClient, book_config

        group = "old" if b.get("group") == "old" else "new"
        cfg = book_config(group, agent_id=tid)
        if not cfg["url"]:
            raise ValueError("请先填写%s的飞书电子表格链接。" % cfg["label"])
        client = SheetClient() if tid is None else SheetClient(agent_id=tid)
        document = client.resolve(cfg["url"])
        result = client.request("/open-apis/sheets/v3/spreadsheets/" + document + "/sheets/query")
        if not isinstance(result.get("data", {}).get("sheets"), list):
            raise ValueError("飞书未返回工作表目录。")
        return {"message": "%s连接成功，已读取 %d 个工作表。" % (cfg["label"], len(result["data"]["sheets"]))}
    if path == "feishu/prepare":
        auth.require_feature(user, "settings")
        from orders_feishu import BusinessSheet, SheetClient, is_monthly_mode

        group = "old" if b.get("group") == "old" else "new"
        month = datetime.now(workflow.CN).strftime("%Y-%m") if is_monthly_mode(agent_id=tid) else None
        with orders_sync.SYNC_LOCK:
            client = SheetClient() if tid is None else SheetClient(agent_id=tid)
            BusinessSheet(client, group=group, month=month, agent_id=tid)
            return {"url": orders_sync.business_sheet_url(group, month, agent_id=tid)}
    if path == "discount/rules":
        auth.require_feature(user, "listings")
        for target_sid in b.get("stores") or []:
            _require_store_access(user, str(target_sid))
        return discount_daily.save_rules(b.get("stores"), b)
    if path == "discount/run-now":
        auth.require_feature(user, "listings")
        for target_sid in b.get("stores") or []:
            _require_store_access(user, str(target_sid))
        return discount_daily.run_now(b.get("stores"))
    if path == "discount/release-all":
        auth.require_feature(user, "listings")
        target_sid = str(b.get("store", "")).strip()
        if target_sid:
            _require_store_access(user, target_sid)
        return discount_daily.release_pending(target_sid, _allowed_store_ids(user))
    if path == "arbitration/recognize":
        auth.require_feature(user, "rights")
        s = _match_arbitration_store(user, b.get("storeId") or b.get("store"), b.get("storeName"))
        case = wb_ops.recognize_case(s, b.get("caseNo", ""), b.get("nmId"), b.get("replyText", ""))
        can_withdraw = (not s["readonly"]) and (s["expires"] > time.time()) and (
            s["sandbox"] or (s["scopes"] & 18 == 18)
        )
        return {"case": case, "store": public_store(s), "canWithdraw": bool(can_withdraw)}
    sid = str(b.get("store", "")).strip()
    _require_store_access(user, sid)
    s = shared.store(sid)
    if path == "discount/rule":
        auth.require_feature(user, "listings")
        return discount_daily.save_rule(s, b)
    if path == "discount/preview":
        auth.require_feature(user, "listings")
        return discount_daily.preview(s, b.get("prefixes"), b.get("cursor"))
    if path == "discount/review-check":
        auth.require_feature(user, "listings")
        return discount_daily.recheck_review(s, b.get("nmId"))
    if path == "discount/release":
        auth.require_feature(user, "listings")
        return discount_daily.release(s, b.get("nmId"))
    if path == "customer/schedule":
        auth.require_feature(user, "messages")
        return customer_schedule.save(s, b)
    if path == "customer/preview":
        auth.require_feature(user, "messages")
        return customer_schedule.preview(s, b["kind"])
    if path == "customer/verify":
        auth.require_feature(user, "messages")
        return customer_schedule.verify(s, b["kind"], b["messageId"])
    if path == "stores/check":
        auth.require_feature(user, "stores")
        actual = shared.check_store(s)
        with closing(shared.db()) as c, c:
            c.execute(
                "UPDATE stores SET checked=? WHERE id=? AND removed_at IS NULL AND connection_version=?",
                (int(time.time()), s["id"], s["connection_version"]),
            )
        return {"message": "连接成功 · " + actual}
    if path == "orders/cost":
        auth.require_feature(user, "orders")
        return orders_sync.set_cost(s["id"], str(b["orderId"]), b.get("cost"))
    if path == "listing/launch":
        auth.require_feature(user, "listings")
        return workflow.launch(s)
    if path == "listing/track":
        auth.require_feature(user, "listings")
        require_write(s, "content", "prices")
        workflow.track(s["id"], str(b.get("vendor", "")))
        return {"ok": True}
    if path == "listing/recheck":
        auth.require_feature(user, "listings")
        with closing(shared.db()) as c:
            r = c.execute("SELECT * FROM listings WHERE id=? AND store_id=?", (b["id"], s["id"])).fetchone()
        if not r:
            raise ValueError("找不到该店的上架记录。")
        if r["stage"] == "提交中":
            raise ValueError("请在插件回传结果后核对商品卡。")
        product = wb_ops.exact_product(s, r["vendor"])
        with closing(shared.db()) as c, c:
            c.execute(
                "UPDATE listings SET nm=?,stage='商品卡已确认',updated=? WHERE id=? AND stage=?",
                (product["nmId"], int(time.time()), r["id"], r["stage"]),
            )
        return {"ok": True, "message": "已在该店核对商品卡，WB 编号 %s。" % product["nmId"]}
    if path == "templates/save":
        auth.require_feature(user, "messages")
        return wb_ops.save_template(s, b["kind"], b["name"], b["text"], b.get("id"))
    if path == "templates/delete":
        auth.require_feature(user, "messages")
        return wb_ops.delete_template(s, int(b["id"]))
    if path == "messages/reply":
        auth.require_feature(user, "messages")
        require_write(s, "feedback")
        d = customer_schedule.manual_reply(s, b["kind"], b["messageId"], b["text"])
        shared.event("回复客户", b["kind"], s["id"])
        return d
    if path == "cases/save":
        auth.require_feature(user, "rights")
        return wb_ops.save_case(s, b["caseNo"], b["nmId"], b.get("text", ""), b.get("id"))
    if path == "cases/submission":
        auth.require_feature(user, "rights")
        if type(b.get("submitted")) is not bool:
            raise ValueError("仲裁提交状态必须为布尔值。")
        return wb_ops.set_case_submitted(s, int(b["id"]), b["submitted"])
    if path == "cases/withdraw":
        auth.require_feature(user, "rights")
        require_write(s, "content", "marketplace")
        if str(b.get("confirm", "")) != str(b["nmId"]):
            raise ValueError("请核对并输入完整的 WB 商品编号。")

        def withdraw():
            result = wb_ops.withdraw_case(s, int(b["id"]), b["nmId"])
            if result.get("status") != "trashed":
                raise ValueError(result.get("detail") or "等待 WB 回查，尚未确认下架完成。")
            return result.get("detail") or "库存已回查，商品已移入回收站。"

        return workflow.job("涉诉商品清零下架", withdraw, "withdraw-%s-%s" % (s["id"], b["nmId"]))
    if path == "catalog/prices":
        auth.require_feature(user, "products")
        require_write(s, "prices")
        items = b.get("items")
        return workflow.job(
            "批量调价",
            lambda: wb_catalog.batch_update_prices(s, items)["detail"],
            "catalog-prices-%s" % s["id"],
        )
    if path == "catalog/stocks":
        auth.require_feature(user, "products")
        require_write(s, "marketplace")
        wh_id = b.get("warehouseId")
        updates = b.get("updates")
        return workflow.job(
            "批量调整仓库库存",
            lambda: wb_catalog.batch_update_stocks(s, wh_id, updates)["detail"],
            "catalog-stocks-%s" % s["id"],
        )
    if path == "catalog/trash":
        auth.require_feature(user, "products")
        zero_stocks = bool(b.get("zeroStocks", True))
        require_write(s, *(["content", "marketplace"] if zero_stocks else ["content"]))
        nm_ids = b.get("nmIds") or []
        if str(b.get("confirm", "")).strip() not in (str(len(nm_ids)), "确认下架"):
            raise ValueError("请先输入确认数量或“确认下架”后再执行批量下架。")
        return workflow.job(
            "批量下架删除商品",
            lambda: wb_catalog.batch_trash(s, nm_ids, zero_stocks=zero_stocks)["detail"],
            "catalog-trash-%s" % s["id"],
        )
    if path == "catalog/store-prices-preview":
        auth.require_feature(user, "products")
        return wb_catalog.batch_update_store_prices(
            s,
            price_mode=b.get("priceMode", "keep"),
            price_val=b.get("priceVal"),
            disc_mode=b.get("discMode", "keep"),
            disc_val=b.get("discVal"),
            search=b.get("search", ""),
            preview_only=True,
        )
    if path == "catalog/store-prices":
        auth.require_feature(user, "products")
        require_write(s, "prices")
        if str(b.get("confirm", "")).strip() != "确认全店调价":
            raise ValueError("请输入“确认全店调价”后再执行全店批量调价。")
        p_mode = b.get("priceMode", "keep")
        p_val = b.get("priceVal")
        d_mode = b.get("discMode", "keep")
        d_val = b.get("discVal")
        term = b.get("search", "")
        return workflow.job(
            "全店批量调价",
            lambda: wb_catalog.batch_update_store_prices(s, p_mode, p_val, d_mode, d_val, term, preview_only=False)["detail"],
            "catalog-store-prices-%s" % s["id"],
        )
    if path == "catalog/recover":
        auth.require_feature(user, "products")
        require_write(s, "content")
        nm_ids = b.get("nmIds") or []
        return workflow.job(
            "批量恢复上架",
            lambda: wb_catalog.batch_recover(s, nm_ids)["detail"],
            "catalog-recover-%s" % s["id"],
        )
    if path == "promotions/join":
        auth.require_feature(user, "promotions")
        require_write(s, "prices")
        pid = int(b.get("promotionId") or 0)
        nm_ids = b.get("nmIds") or []
        join_all = bool(b.get("joinAll", False))
        upload_now = bool(b.get("uploadNow", True))
        if join_all and str(b.get("confirm", "")).strip() != str(pid):
            raise ValueError(f"一键加入全部商品时请输入活动编号 {pid} 以确认。")
        return workflow.job(
            "批量加入促销活动",
            lambda: wb_promotions.join_promotion(s, pid, nm_ids, join_all=join_all, upload_now=upload_now)["message"],
            "promo-join-%s-%s" % (s["id"], pid),
        )
    raise ValueError("未知接口。")


class Handler(BaseHTTPRequestHandler):
    server_version = "WBDesk/1"

    def log_message(self, *args):
        pass

    def _cookies(self):
        out = {}
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _is_loopback(self):
        if _trust_proxy() or self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
            return False
        addr = self.client_address[0] if self.client_address else ""
        return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _session_user(self):
        token = self._cookies().get(COOKIE_NAME, "")
        user = auth.session_user(token) if token else None
        if user:
            return user
        if not auth.is_configured() and self._is_loopback():
            return auth.local_bootstrap_admin()
        return None

    def _bearer_arb_user(self):
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            return None
        return auth.arbitration_user(hdr[7:].strip())

    def output(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _set_cookie_header(self, token, max_age):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https" else ""
        return "{}={}; HttpOnly; SameSite=Lax{}; Path=/; Max-Age={}".format(
            COOKIE_NAME, token, secure, int(max_age)
        )

    def process(self, writing):
        extra_headers = {}
        try:
            host = self.headers.get("Host", "")
            bind_host = self.server.server_address[0]
            allowed_local = ("127.0.0.1:%s" % self.server.server_port, "localhost:%s" % self.server.server_port)
            explicit_hosts = _allowed_hosts()
            if not host or any(ch.isspace() for ch in host):
                raise PermissionError("请求主机无效。")
            if explicit_hosts:
                if host not in explicit_hosts and host not in allowed_local:
                    raise PermissionError("仅接受授权域名或主机访问。")
            elif bind_host == "127.0.0.1" and not _trust_proxy():
                if host not in allowed_local:
                    raise PermissionError("仅接受本机连接。")
            parsed = urlsplit(self.path)
            api = parsed.path.startswith("/api/")
            bridge = parsed.path.startswith("/api/extension/")
            arb_ext = parsed.path in (
                "/api/arbitration/status",
                "/api/arbitration/recognize",
                "/api/arbitration/withdraw",
                "/api/arbitration/job",
                "/api/arbitration/pdf",
            )
            origin = self.headers.get("Origin", "")
            if api and origin:
                origin_host = urlsplit(origin).netloc
                is_ext_origin = (bridge or arb_ext) and bool(re.fullmatch(r"chrome-extension://[a-p]{32}", origin))
                if not is_ext_origin and origin_host != host:
                    raise PermissionError("请求来源不符。")
            if not api:
                if writing:
                    raise ValueError("未知请求。")
                name = parsed.path
                assets = {
                    "/": "index.html",
                    "/app.js": "app.js",
                    "/styles.css": "styles.css",
                    "/icons.js": "icons.js",
                    "/favicon.svg": "favicon.svg",
                    "/purchasing.js": "purchasing.js",
                    "/listings.js": "listings.js",
                    "/products.js": "products.js",
                    "/promotions.js": "promotions.js",
                    "/service.js": "service.js",
                }
                if name not in assets:
                    self.output(404, b"Not found", "text/plain")
                    return
                target = shared.ROOT / "web" / assets[name]
                self.output(
                    200,
                    target.read_bytes(),
                    (mimetypes.guess_type(target.name)[0] or "text/plain") + "; charset=utf-8",
                )
                return
            path = parsed.path[5:]
            if writing:
                if not self.headers.get("Content-Type", "").startswith("application/json"):
                    raise PermissionError("需要 JSON 请求。")
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 160000:
                    raise ValueError("请求长度超限。")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("请求格式不正确。")
                if bridge:
                    hdr = self.headers.get("Authorization", "")
                    if not hdr.startswith("Bearer "):
                        raise PermissionError("需要扩展会话。")
                    result = workflow.bridge(path.split("/")[-1], hdr[7:], body)
                elif arb_ext:
                    arb_user = self._bearer_arb_user()
                    if not arb_user:
                        raise UnauthorizedError("仲裁插件令牌无效或已停用，请在工作台重新生成。")
                    auth.require_feature(arb_user, "rights")
                    if path == "arbitration/recognize":
                        result = post_api("arbitration/recognize", body, user=arb_user)
                    elif path == "arbitration/withdraw":
                        result = post_api("cases/withdraw", body, user=arb_user)
                    else:
                        raise ValueError("未知仲裁插件接口。")
                else:
                    if self.headers.get("X-Workbench") != "1":
                        raise PermissionError("需要工作台请求标识。")
                    if path == "auth/setup":
                        auth.setup_admin(body.get("username"), body.get("password"), body.get("displayName", ""))
                        tok, usr = auth.authenticate(body.get("username"), body.get("password"))
                        extra_headers["Set-Cookie"] = self._set_cookie_header(tok, auth.SESSION_TTL)
                        result = {"user": usr}
                    elif path == "auth/login":
                        tok, usr = auth.authenticate(body.get("username"), body.get("password"))
                        extra_headers["Set-Cookie"] = self._set_cookie_header(tok, auth.SESSION_TTL)
                        result = {"user": usr}
                    elif path == "auth/logout":
                        auth.logout(self._cookies().get(COOKIE_NAME, ""))
                        extra_headers["Set-Cookie"] = self._set_cookie_header("", 0)
                        result = {"ok": True}
                    else:
                        user = self._session_user()
                        if not user:
                            raise UnauthorizedError("请先登录工作台。")
                        result = post_api(path, body, user=user)
            else:
                query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                if path == "health":
                    result = {"app": "wb-desk-local", "ok": True}
                elif path == "auth/session":
                    user = self._session_user()
                    result = {
                        "authenticated": bool(user),
                        "needsSetup": not auth.is_configured(),
                        "user": user,
                        "features": auth.FEATURES,
                        "branding": auth.resolve_branding(user, host=host, brand_slug=query.get("brand", "")),
                    }
                elif arb_ext:
                    arb_user = self._bearer_arb_user() or self._session_user()
                    if not arb_user:
                        raise UnauthorizedError("请先登录工作台或配置有效的仲裁插件令牌。")
                    auth.require_feature(arb_user, "rights")
                    if path == "arbitration/status":
                        stores = [s for s in auth.visible_stores(arb_user, shared.stores()) if not s["sandbox"]]
                        result = {
                            "user": arb_user["displayName"],
                            "stores": [
                                {
                                    "id": s["id"],
                                    "name": s["name"],
                                    "readonly": bool(s["readonly"]),
                                    "canWithdraw": (not s["readonly"])
                                    and (s["expires"] > time.time())
                                    and ((s["scopes"] & 18) == 18),
                                }
                                for s in stores
                            ],
                        }
                    elif path == "arbitration/job":
                        result = get_api("job", query, user=arb_user)
                    elif path == "arbitration/pdf":
                        result = get_api("case-pdf", query, user=arb_user)
                    else:
                        raise ValueError("未知仲裁插件接口。")
                else:
                    user = self._session_user()
                    if not user:
                        raise UnauthorizedError("请先登录工作台。")
                    if path == "order-image":
                        raw, mime = order_thumbnail(query.get("store", ""), query.get("order", ""), user=user)
                        self.output(200, raw, mime)
                        return
                    if path == "product-image":
                        raw, mime = product_thumbnail(query.get("store", ""), query.get("nm", ""), user=user)
                        self.output(200, raw, mime)
                        return
                    if path == "extension/package.zip":
                        auth.require_feature(user, "listings")
                        self.output(
                            200,
                            _extension_zip_bytes("extension"),
                            "application/zip",
                            {"Content-Disposition": 'attachment; filename="wb-desk-listing-extension.zip"'},
                        )
                        return
                    query["_host"] = host
                    result = get_api(path, query, user=user)
            if isinstance(result, bytes):
                self.output(
                    200,
                    result,
                    "application/pdf",
                    {"Content-Disposition": 'attachment; filename="WB-case-reply.pdf"'},
                )
                return
            self.output(
                200,
                json.dumps(result, ensure_ascii=False, default=str).encode(),
                "application/json; charset=utf-8",
                extra_headers,
            )
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            status = 401 if isinstance(exc, UnauthorizedError) else 403 if isinstance(exc, PermissionError) else 400
            msg = shared.short_error(exc)
            self.output(
                status,
                json.dumps({"error": msg}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
                extra_headers,
            )

    def do_GET(self):
        self.process(False)

    def do_POST(self):
        self.process(True)


def initialize():
    shared.init()
    shared.bootstrap()
    auth.init()
    orders_sync.init_db()
    wb_ops.init_ops()
    workflow.init()
    customer_schedule.init()


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


@contextmanager
def workspace_lock():
    """One scheduler per data directory, even if another port is requested."""
    shared.DATA.mkdir(parents=True, exist_ok=True)
    with (shared.DATA / "service.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("此数据目录已有 WB 工作台在运行。") from exc
        yield


def _trust_proxy():
    return os.environ.get("WB_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes")


def _allowed_hosts():
    raw = os.environ.get("WB_ALLOWED_HOSTS", "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("WB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WB_PORT", "18765")))
    parser.add_argument("--trust-proxy", action="store_true")
    args = parser.parse_args()
    if args.trust_proxy:
        os.environ["WB_TRUST_PROXY"] = "1"
    with workspace_lock(), LocalServer((args.host, args.port), Handler) as server:
        run(server)


def run(server):
    initialize()
    port = server.server_port
    (shared.DATA / ("server-%s.pid" % port)).write_text(str(os.getpid()), encoding="ascii")
    stop = threading.Event()
    threading.Thread(target=workflow.tick_loop, args=(stop,), daemon=True, name="schedule").start()
    print("WB Desk http://127.0.0.1:%s/" % port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()


if __name__ == "__main__":
    main()
