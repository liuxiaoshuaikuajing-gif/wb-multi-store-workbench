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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import orders_sync
import order_export
import procurement
import auth
import customer_schedule
import discount_daily
import history
import worklog
import shared
import wb_catalog
import catalog_cache
import catalog_sync
import catalog_queue
import rights_auto
import image_cache
import wb_finance
import order_profit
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
    if user.get("role") == "admin":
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


def _order_date_bounds(params):
    """created_at is stored in Beijing ISO time. Bound the indexed column directly."""
    def bound(key, end=False):
        raw = str(params.get(key) or "").strip()
        if not raw:
            return None
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2})?", raw):
                raise ValueError
            value = datetime.fromisoformat(raw)
            if end:
                value += timedelta(days=1) if len(raw) == 10 else timedelta(minutes=1)
        except (ValueError, OverflowError):
            raise ValueError("下单时间无效，请选择有效的日期和时间。") from None
        # A bare date also includes older rows that only stored the day.
        return value.isoformat(timespec="minutes") if value.hour or value.minute else value.date().isoformat()

    begin, stop = bound("startDate"), bound("endDate", end=True)
    if begin and stop and begin >= stop:
        raise ValueError("下单开始时间不能晚于结束时间。")
    return begin, stop


def _order_subjects(params, user):
    """Return the requested owners. Zero is the main workspace, never a wildcard."""
    if "agentIds" not in params and "agentId" not in params:
        return None
    if user.get("role") != "admin":
        raise PermissionError("仅总账户可按主体筛选 FBS 订单。")
    if "agentIds" in params and "agentId" in params:
        raise ValueError("请仅指定一组订单主体。")
    raw = params.get("agentIds", params.get("agentId"))
    if raw in ("", "all") and "agentId" in params:
        return None
    parts = raw if isinstance(raw, list) else str(raw).split(",")
    owners = set()
    for token in parts:
        token = str(token).strip()
        if token == "main":
            owners.add(0)
        elif re.fullmatch(r"[1-9][0-9]{0,17}", token):
            owners.add(int(token))
        else:
            raise ValueError("订单主体无效，请重新选择。")
    if not owners:
        raise ValueError("请至少选择一个订单主体。")
    return sorted(owners)


def _order_selection(q, user):
    """One set of access, date, keyword and status predicates for list, download and shipping."""
    auth.require_feature(user, "orders")
    sid = q.get("store","")
    if not isinstance(sid, str) or not isinstance(q.get("search",""),str) or not isinstance(q.get("status") or "",str):
        raise ValueError("订单筛选参数无效。")
    term = q.get("search", "").strip()
    where, args = selected(sid, user)
    subjects = _order_subjects(q, user)
    if subjects is not None:
        marks = ",".join("?" for _ in subjects)
        where += (f" AND store_id IN (SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL "
                  f"AND COALESCE(owner_agent_id,0) IN ({marks}))")
        args.extend(subjects)
    store_scope = where, args.copy()
    # Older callers use status=已取消. The current FBS page sends the independent
    # cancellation choice for the list, Excel exports and tracking lookups.
    cancellation = q.get("cancelMode", "all")
    if cancellation not in ("hide", "only", "all"):
        raise ValueError("请选择有效的取消订单筛选项。")
    if cancellation != "all":
        where += " AND fbs_canceled(supplier_status,wb_status,is_canceled)=?"
        args.append(int(cancellation == "only"))
    begin, stop = _order_date_bounds(q)
    if begin:
        where += " AND created_at>=?"
        args.append(begin)
    if stop:
        where += " AND created_at<?"
        args.append(stop)
    status = q.get("status")
    if status == "飞书待核对":
        where += """ AND (store_id,order_id) IN (
                     SELECT v.store_id,v.order_id FROM procurement_sheet_reviews v
                     JOIN stores s ON v.store_id=s.id
                     JOIN procurement_orders p ON p.store_id=v.store_id AND p.order_id=v.order_id
                     WHERE v.owner=? AND v.owner=p.owner AND v.owner=COALESCE(s.owner_agent_id,0)
                       AND s.sandbox=0 AND s.removed_at IS NULL)"""
        args.append(auth.tenant_id(user) or 0)
        status = None
    batch_field = {"可批量采购":"batchReady", "可批量重新支付":"canRetryPayment"}.get(status)
    if batch_field:
        auth.require_feature(user, "purchase_pay")
        if batch_field == "canRetryPayment":
            where += """ AND (store_id,order_id) IN (
                         SELECT p.store_id,p.order_id FROM procurement_orders p JOIN stores s ON s.id=p.store_id
                         WHERE p.owner=? AND p.owner=COALESCE(s.owner_agent_id,0) AND s.sandbox=0
                         AND p.status='closed' AND p.number<>'')"""
        else:
            where += """ AND EXISTS (SELECT 1 FROM procurement_templates t JOIN stores s ON s.id=t.store_id
                         WHERE t.owner=? AND COALESCE(s.owner_agent_id,0)=t.owner AND s.sandbox=0
                         AND t.store_id=wb_orders.store_id AND t.nm_id=wb_orders.nm_id
                         AND t.chrt_id=wb_orders.chrt_id)"""
        args.append(auth.tenant_id(user) or 0)
        status = None
    purchase_states = procurement.FILTERS.get(status)
    purchase_match = """(store_id,order_id) IN (
        SELECT p.store_id,p.order_id FROM procurement_orders p JOIN stores s ON s.id=p.store_id
        WHERE p.owner=COALESCE(s.owner_agent_id,0) AND """
    if status in ("1688 待取快递单号", "1688 已有快递单号"):
        condition = "=" if status == "1688 待取快递单号" else "<>"
        where += " AND " + purchase_match + f"""p.number<>'' AND p.status IN ('paid','shipped','finished')
                                                  AND p.tracking{condition}'[]')"""
        status = None
    if purchase_states:
        where += " AND " + purchase_match + "p.status IN (" + ",".join("?" for _ in purchase_states) + "))"
        args.extend(purchase_states)
        status = None
    if term:
        where += """ AND (instr(order_id,?) OR instr(lower(article),lower(?)) OR instr(nm_id,?)
            OR instr(store_name,?) OR instr(sheet_purchase_number,?) OR instr(warehouse_id,?)
            OR (store_id,warehouse_id) IN (SELECT store_id,warehouse_id FROM wb_warehouses
                                           WHERE instr(lower(name),lower(?)))
            OR """ + purchase_match + """
            (instr(p.number,?) OR instr(lower(p.tracking),lower(?))))
            OR (store_id,order_id) IN (SELECT h.store_id,h.order_id FROM procurement_refunds h
                JOIN stores s ON s.id=h.store_id WHERE h.owner=COALESCE(s.owner_agent_id,0)
                AND h.owner=? AND instr(h.number,?)))"""
        warehouse_term = re.sub(r"(?i)^(合肥|郑州|UNI)仓库$", r"\1", term)
        args.extend([term] * 6 + [warehouse_term, term, term, auth.tenant_id(user) or 0, term])
    return where, args, store_scope, status, batch_field


def _order_page_size(q):
    raw = str(q.get("pageSize", 50))
    if not re.fullmatch(r"[1-9][0-9]{0,2}", raw) or int(raw) > 500:
        raise ValueError("每页显示数量须为 1 至 500 之间的整数。")
    return int(raw)


def _order_results(q, user, *, export=None, tracking=False):
    where, args, store_scope, status, batch_field = _order_selection(q, user)
    page_size = _order_page_size(q)
    limited = not tracking and (export is None or q.get("scope") == "page")
    offset = max(0, int(q.get("offset", 0))) if limited else 0
    if tracking:
        # Match only purchases of this buyer. WB order time and 1688 payment time are independent.
        pay_filter, pay_args = procurement.tracking_filter(q, user)
        where += " AND (store_id,order_id) IN (" + pay_filter + ")"
        args.extend(pay_args)
    with closing(shared.db()) as c:
        c.create_function("fbs_canceled", 3, orders_sync.is_canceled_status, deterministic=True)
        c.execute("BEGIN")
        stores = {r[0]: (r[1], r[2], r[3]) for r in c.execute(
            "SELECT id,store_group,owner_agent_id,sandbox FROM stores WHERE removed_at IS NULL")}
        account = procurement.order_status(c,user)
        if batch_field and (not account["canPay"] or not account["signed"]
                            or (batch_field == "batchReady" and not account["hasDefault"])):
            where += " AND 0"
        paged = limited and not status and not batch_field
        sql = """SELECT wb_orders.*,
              (SELECT d.cost FROM catalog_order_costs d JOIN stores s ON s.id=d.store_id
               WHERE d.store_id=wb_orders.store_id AND d.order_id=wb_orders.order_id
                 AND d.nm_id=wb_orders.nm_id AND d.chrt_id=wb_orders.chrt_id
                 AND d.owner=COALESCE(s.owner_agent_id,0) AND s.sandbox=0 AND s.removed_at IS NULL)
              AS catalog_cost FROM wb_orders WHERE """ + where + " ORDER BY created_at DESC,store_id,order_id"
        total = 0
        if paged:
            if export is None:
                total = c.execute("SELECT count(*) FROM wb_orders WHERE " + where, args).fetchone()[0]
            sql += " LIMIT ? OFFSET ?"
            args.extend([page_size, offset])
        thresholds = {}

        def matches():
            nonlocal total
            for raw in c.execute(sql, args):
                group, owner, sandbox = stores[raw["store_id"]]
                if owner not in thresholds:
                    thresholds[owner] = orders_sync.current_threshold(agent_id=owner)
                d = orders_sync.decorated(raw, thresholds[owner])
                d["store_group"] = group
                d["owner_agent_id"] = owner
                if status == "预填成本":
                    if not d.get("using_catalog_cost"):
                        continue
                elif status and d["warning"] != status:
                    continue
                if batch_field or export is not None:
                    d["purchase"] = procurement._view(c, d, user, -1 if sandbox else (owner or 0))
                    if batch_field and not d["purchase"][batch_field]:
                        continue
                if limited and not paged:
                    total += 1
                    if not offset < total <= offset + page_size:
                        continue
                yield d

        if tracking:
            return procurement.tracking_targets(c, matches(), user, q)
        if export is not None:
            shipment_date = q.get("shipmentDate") or ""
            if shipment_date:
                try:
                    datetime.strptime(shipment_date, "%Y-%m-%d")
                except (TypeError, ValueError):
                    raise ValueError("厂家发货日期无效。") from None
            owners = {r[0]:r[1] for r in c.execute(
                "SELECT id,COALESCE(NULLIF(display_name,''),username) FROM users WHERE role='agent'")}
            names = {(s,w):n for s,w,n in c.execute("SELECT store_id,warehouse_id,name FROM wb_warehouses")}
            def export_rows():
                matched = False
                stream = matches()
                if any(col[0].startswith("profit_") for col in export):
                    stream = order_profit.with_profit(c, stream)
                for d in stream:
                    d["warehouse_name"] = names.get((d["store_id"],d["warehouse_id"]), "")
                    item = order_export.values(d, owners, shipment_date)
                    if item is not None:
                        matched = True
                        yield item
                if shipment_date and not matched:
                    raise ValueError("当前范围内没有该日发货的包裹。请先拉取快递单号并补查已有单号的发货时间。")
            return order_export.workbook(export, export_rows())
        rows = list(order_profit.with_profit(c, matches()))
        names = orders_sync.warehouse_names({d["store_id"] for d in rows})
        for d in rows:
            d["warehouse_name"] = names.get((d["store_id"], d["warehouse_id"]), "")
        if not batch_field:
            procurement.attach(c, rows, user)
        return {"items": rows, "total": total, "pageSize": page_size, "procurement": account,
                "feishuAlerts": _feishu_alerts(c, user, *store_scope)}


def _feishu_alerts(c, user, where, args):
    """Live order-sync health within the same authorised store selection as the page."""
    if not auth.has_feature(user, "orders"):
        return []
    import orders_feishu

    now = datetime.now(workflow.CN)
    recent = (now - timedelta(days=1)).isoformat(timespec="seconds")
    groups = {}
    for sid, aid, group in c.execute(
        """SELECT * FROM (SELECT id AS store_id,owner_agent_id,store_group FROM stores
           WHERE sandbox=0 AND removed_at IS NULL) WHERE """ + where, args
    ):
        groups.setdefault((aid, group), []).append(sid)
    alerts = []
    for (aid, group), ids in groups.items():
        if shared.setting("schedule_enabled", agent_id=aid) != "1":
            continue
        first = shared.setting("purchase_first_due", "0", agent_id=aid)
        if first.isdigit() and int(first) > now.timestamp():
            continue
        # Orders received after the last daily slot are waiting for the next one.
        # Allow the current batch time to finish before reporting missing rows.
        due = workflow.latest_boundary(now - timedelta(minutes=30), shared.setting("daily_time", agent_id=aid))
        overdue = due.isoformat(timespec="milliseconds")
        label = "老店铺" if group == "old" else "新店铺"
        marks = ",".join("?" for _ in ids)
        problem = c.execute(
            f"""SELECT stage,message FROM order_sync_issues WHERE store_id IN ({marks})
                AND created_at>=? AND (stage IN ('飞书订单','缺单状态核验') OR
                (stage IN ('飞书同步','成本回读') AND (item=? OR item LIKE ?)))
                ORDER BY created_at DESC LIMIT 1""",
            [*ids, recent, label, label + " %"],
        ).fetchone()
        try:
            cutoff = orders_feishu._effective_cutoff(group, None, aid) or ""
        except ValueError:
            problem, cutoff = ("飞书同步", "起始时间"), overdue
        count = 0 if first.isdigit() and int(first) > due.timestamp() else c.execute(
            f"""SELECT COUNT(*) FROM wb_orders WHERE store_id IN ({marks}) AND is_canceled=0
                AND sheet_managed=0 AND created_at>=? AND created_at<?""",
            [*ids, cutoff, overdue],
        ).fetchone()[0]
        if not count and not problem:
            continue
        owner = "主账户" if aid is None else "本代理"
        if aid is not None and user["role"] == "admin":
            row = c.execute("SELECT COALESCE(NULLIF(display_name,''),username) FROM users WHERE id=?", (aid,)).fetchone()
            owner = "代理 " + (row[0] if row else str(aid))
        # Never pass vendor responses, sheet data or credentials to the page.
        reason = problem[1] if problem else ""
        if "10014" in reason:
            hint = "飞书鉴权失败（10014），请该账户管理员核对 App ID 和 App Secret。"
        elif "99991672" in reason:
            hint = "请该账户管理员检查飞书应用权限、版本发布和表格编辑授权。"
        elif "表头" in reason or "采购列" in reason:
            hint = "请核对采购表首行表头，保留现有采购数据。"
        elif "起始时间" in reason:
            hint = "请检查采购表同步起始时间。"
        elif problem:
            hint = problem[0] + "未完成，请查看操作日志，系统会按计划重试。"
        else:
            hint = "请查看定时导入记录。下次定时导入会查漏，也可手动全量导入飞书。"
        alerts.append({"scope": owner + " · " + label, "count": count, "hint": hint,
                       "canConfigure": aid == auth.tenant_id(user) and auth.has_feature(user, "settings")})
    return alerts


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


def _overview_cost_summary(c, where, args, begin, end, today_iso, threshold, tenant_id=None):
    by_day = {}
    by_store = {}
    total_cost = 0.0
    total_filled = 0
    total_pending = 0
    total_invalid = 0
    total_warn = 0
    total_orders = 0
    ratio_cost_sum = 0.0
    ratio_sales_sum = 0.0
    for r in c.execute(
        """SELECT substr(created_at,1,10) day, store_id, store_name, cost, cost_invalid, seller_price, order_amount
           FROM wb_orders
           WHERE """
        + where
        + " AND is_canceled=0 AND substr(created_at,1,10)>=? AND substr(created_at,1,10)<=?",
        args + [begin, end],
    ):
        day = r["day"] or ""
        sid = r["store_id"]
        sname = r["store_name"]
        cost_val = None
        invalid = bool(r["cost_invalid"])
        if not invalid and r["cost"] not in (None, ""):
            try:
                cost_val = float(r["cost"])
            except (TypeError, ValueError):
                cost_val = None
        sp_val = None
        if r["seller_price"] not in (None, ""):
            try:
                cand = float(r["seller_price"])
                if cand > 0:
                    sp_val = cand
            except (TypeError, ValueError):
                sp_val = None
        is_warn = int(not invalid and orders_sync.cost_state(r["cost"], r["seller_price"], threshold)["warning"] == "预警")
        d_ent = by_day.setdefault(
            day,
            {"day": day, "orders": 0, "filled": 0, "pending": 0, "invalid": 0, "cost": 0.0, "coveredCost": 0.0, "coveredSales": 0.0, "warnings": 0},
        )
        s_ent = by_store.setdefault(
            sid,
            {"storeId": sid, "storeName": sname, "orders": 0, "filled": 0, "pending": 0, "cost": 0.0, "todayCost": 0.0, "coveredCost": 0.0, "coveredSales": 0.0, "warnings": 0},
        )
        total_orders += 1
        d_ent["orders"] += 1
        s_ent["orders"] += 1
        if cost_val is not None:
            total_filled += 1
            total_cost += cost_val
            d_ent["filled"] += 1
            d_ent["cost"] += cost_val
            s_ent["filled"] += 1
            s_ent["cost"] += cost_val
            if day == today_iso:
                s_ent["todayCost"] += cost_val
            if sp_val is not None:
                ratio_cost_sum += cost_val
                ratio_sales_sum += sp_val
                d_ent["coveredCost"] += cost_val
                d_ent["coveredSales"] += sp_val
                s_ent["coveredCost"] += cost_val
                s_ent["coveredSales"] += sp_val
        elif invalid:
            total_invalid += 1
            d_ent["invalid"] += 1
        else:
            total_pending += 1
            d_ent["pending"] += 1
            s_ent["pending"] += 1
        if is_warn:
            total_warn += 1
            d_ent["warnings"] += 1
            s_ent["warnings"] += 1

    if begin <= today_iso <= end:
        t_row = by_day.get(today_iso) or {}
        today_cost = round(float(t_row.get("cost") or 0.0), 2)
        today_filled = int(t_row.get("filled") or 0)
        today_orders = int(t_row.get("orders") or 0)
    else:
        row_t = c.execute(
            """SELECT COUNT(*) orders,
                      SUM(CASE WHEN cost IS NOT NULL AND cost<>'' AND cost_invalid=0 THEN 1 ELSE 0 END) filled,
                      COALESCE(SUM(CASE WHEN cost IS NOT NULL AND cost<>'' AND cost_invalid=0 THEN CAST(cost AS REAL) ELSE 0 END), 0) cost
               FROM wb_orders
               WHERE """
            + where
            + " AND is_canceled=0 AND substr(created_at,1,10)=?",
            args + [today_iso],
        ).fetchone()
        today_orders = int((row_t and row_t["orders"]) or 0)
        today_filled = int((row_t and row_t["filled"]) or 0)
        today_cost = round(float((row_t and row_t["cost"]) or 0.0), 2)
        for r_s in c.execute(
            """SELECT store_id, store_name,
                      COALESCE(SUM(CASE WHEN cost IS NOT NULL AND cost<>'' AND cost_invalid=0 THEN CAST(cost AS REAL) ELSE 0 END), 0) cost
               FROM wb_orders
               WHERE """
            + where
            + " AND is_canceled=0 AND substr(created_at,1,10)=? GROUP BY store_id",
            args + [today_iso],
        ):
            ent = by_store.get(r_s["store_id"])
            if ent:
                ent["todayCost"] = float(r_s["cost"] or 0.0)

    day_rows = []
    for day_key in sorted(by_day.keys(), reverse=True):
        d_ent = by_day[day_key]
        day_rows.append(
            {
                "day": day_key,
                "orders": d_ent["orders"],
                "filled": d_ent["filled"],
                "pending": d_ent["pending"],
                "invalid": d_ent["invalid"],
                "cost": round(d_ent["cost"], 2),
                "coveredSales": round(d_ent["coveredSales"], 2),
                "costRatio": round(d_ent["coveredCost"] * 100 / d_ent["coveredSales"], 1) if d_ent["coveredSales"] > 0 else None,
                "warnings": d_ent["warnings"],
            }
        )
    store_rows = []
    for s_ent in sorted(by_store.values(), key=lambda x: (-x["cost"], -x["orders"], x["storeName"].lower())):
        store_rows.append(
            {
                "storeId": s_ent["storeId"],
                "storeName": s_ent["storeName"],
                "orders": s_ent["orders"],
                "filled": s_ent["filled"],
                "pending": s_ent["pending"],
                "cost": round(s_ent["cost"], 2),
                "todayCost": round(s_ent["todayCost"], 2),
                "coveredSales": round(s_ent["coveredSales"], 2),
                "costRatio": round(s_ent["coveredCost"] * 100 / s_ent["coveredSales"], 1) if s_ent["coveredSales"] > 0 else None,
                "warnings": s_ent["warnings"],
            }
        )
    sync_ts = int(shared.setting("last_cost_sync_at", "0", agent_id=tenant_id) or 0) or int(
        shared.setting("last_cost_check", "0", agent_id=tenant_id) or 0
    )
    return {
        "totalCost": round(total_cost, 2),
        "todayCost": today_cost,
        "todayFilled": today_filled,
        "todayOrders": today_orders,
        "filledCount": total_filled,
        "pendingCount": total_pending,
        "invalidCount": total_invalid,
        "warningCount": total_warn,
        "orderCount": total_orders,
        "coveredSales": round(ratio_sales_sum, 2),
        "costRatio": round(ratio_cost_sum * 100 / ratio_sales_sum, 1) if ratio_sales_sum > 0 else None,
        "lastCostSync": sync_ts or None,
        "lastCostDetail": shared.setting("last_cost_sync_detail", agent_id=tenant_id),
        "byDay": day_rows,
        "byStore": store_rows,
    }


def _agent_store_ids(agent_id):
    clean = str(agent_id or "").strip()
    if not clean or clean == "all":
        return None
    with closing(shared.db()) as c:
        if clean == "main":
            return [
                r["id"]
                for r in c.execute(
                    "SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL AND owner_agent_id IS NULL"
                )
            ]
        if clean.isdigit():
            return [
                r["id"]
                for r in c.execute(
                    "SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL AND owner_agent_id=?",
                    (int(clean),),
                )
            ]
    raise ValueError("代理筛选参数无效。")


def _overview_agent_summary(c, begin, end, today_iso, all_bal_stores):
    has_users = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    if not has_users:
        return []
    agents = [
        dict(r)
        for r in c.execute("SELECT id, username, display_name, enabled FROM users WHERE role='agent' ORDER BY id ASC")
    ]
    if not agents:
        return []
    store_rows = c.execute(
        "SELECT id, owner_agent_id FROM stores WHERE sandbox=0 AND removed_at IS NULL"
    ).fetchall()
    store_owner = {r["id"]: (0 if r["owner_agent_id"] is None else int(r["owner_agent_id"])) for r in store_rows}
    store_counts = {}
    for owner_key in store_owner.values():
        store_counts[owner_key] = store_counts.get(owner_key, 0) + 1

    ord_stats = {}
    for r in c.execute(
        """SELECT COALESCE(s.owner_agent_id, 0) owner_key,
                  COUNT(*) orders,
                  COUNT(o.seller_price) priced,
                  COALESCE(SUM(CAST(o.seller_price AS REAL)), 0) sales,
                  SUM(CASE WHEN o.cost IS NOT NULL AND o.cost<>'' AND o.cost_invalid=0 THEN 1 ELSE 0 END) cost_filled,
                  COALESCE(SUM(CASE WHEN o.cost IS NOT NULL AND o.cost<>'' AND o.cost_invalid=0 THEN CAST(o.cost AS REAL) ELSE 0 END), 0) cost_sum,
                  SUM(CASE WHEN substr(o.created_at,1,10)=? THEN 1 ELSE 0 END) today_orders
           FROM wb_orders o
           JOIN stores s ON s.id=o.store_id
           WHERE s.sandbox=0 AND s.removed_at IS NULL AND o.is_canceled=0
             AND substr(o.created_at,1,10)>=? AND substr(o.created_at,1,10)<=?
           GROUP BY owner_key""",
        (today_iso, begin, end),
    ):
        ord_stats[int(r["owner_key"])] = dict(r)

    if not (begin <= today_iso <= end):
        for r in c.execute(
            """SELECT COALESCE(s.owner_agent_id, 0) owner_key, COUNT(*) today_orders
               FROM wb_orders o
               JOIN stores s ON s.id=o.store_id
               WHERE s.sandbox=0 AND s.removed_at IS NULL AND o.is_canceled=0
                 AND substr(o.created_at,1,10)=?
               GROUP BY owner_key""",
            (today_iso,),
        ):
            ent = ord_stats.setdefault(int(r["owner_key"]), {})
            ent["today_orders"] = int(r["today_orders"] or 0)

    bal_stats = {}
    for item in all_bal_stores or []:
        ok = store_owner.get(item["storeId"])
        if ok is None:
            continue
        ent = bal_stats.setdefault(
            ok, {"current": 0.0, "withdraw": 0.0, "delta": 0.0, "hasDelta": False}
        )
        if item.get("current") is not None:
            ent["current"] += float(item["current"])
            ent["withdraw"] += float(item.get("forWithdraw") or 0.0)
        if item.get("delta") is not None:
            ent["delta"] += float(item["delta"])
            ent["hasDelta"] = True

    def _build(key, agent_id_str, label, username="", enabled=True):
        o = ord_stats.get(key) or {}
        b = bal_stats.get(key) or {}
        return {
            "agentId": agent_id_str,
            "label": label,
            "username": username,
            "enabled": bool(enabled),
            "storeCount": int(store_counts.get(key, 0)),
            "orders": int(o.get("orders") or 0),
            "todayOrders": int(o.get("today_orders") or 0),
            "priced": int(o.get("priced") or 0),
            "sales": round(float(o.get("sales") or 0.0), 2),
            "costTotal": round(float(o.get("cost_sum") or 0.0), 2),
            "costFilled": int(o.get("cost_filled") or 0),
            "balanceCurrent": round(float(b.get("current") or 0.0), 2),
            "forWithdraw": round(float(b.get("withdraw") or 0.0), 2),
            "balanceDelta": round(float(b["delta"]), 2) if b.get("hasDelta") else None,
        }

    out = [_build(0, "main", "主工作台（自己）")]
    agent_rows = [
        _build(int(a["id"]), str(a["id"]), "代理 · " + (a["display_name"] or a["username"]), a["username"], a["enabled"])
        for a in agents
    ]
    agent_rows.sort(key=lambda x: (-x["orders"], -x["storeCount"], x["label"]))
    out.extend(agent_rows)
    return out


def overview(
    sid,
    days=30,
    user=None,
    start_date="",
    end_date="",
    store_ids=None,
    cost_start_date="",
    cost_end_date="",
    agent_id="",
):
    clean_multi = [str(x).strip() for x in (store_ids or []) if str(x).strip()]
    clean_agent = str(agent_id or "").strip()
    if clean_agent and clean_agent != "all" and user is not None and user.get("role") != "admin":
        raise PermissionError("仅总账户可按主体筛选运营总览数据。")
    agent_store_ids = None
    if clean_agent and clean_agent != "all" and not sid:
        agent_store_ids = _agent_store_ids(clean_agent)

    if agent_store_ids is not None:
        effective_ids = [x for x in clean_multi if x in set(agent_store_ids)] if clean_multi else list(agent_store_ids)
        if not effective_ids:
            where, args, allowed = "0", [], []
        else:
            where, args = selected(sid, user, store_ids=effective_ids)
            allowed = effective_ids
    else:
        effective_ids = None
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
    cost_custom = bool(str(cost_start_date or "").strip() or str(cost_end_date or "").strip())
    if cost_custom:
        c_start_d, c_end_d = _parse_overview_dates(days, cost_start_date, cost_end_date)
        c_begin, c_end = c_start_d.isoformat(), c_end_d.isoformat()
        c_span = (c_end_d - c_start_d).days + 1
    else:
        c_begin, c_end, c_span = begin, end, span_days
    with closing(shared.db()) as c:
        feishu_alerts = _feishu_alerts(c, user, where, args)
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
        tid_ov = auth.tenant_id(user) if user else None
        cost_summary = _overview_cost_summary(
            c, where, args, c_begin, c_end, today.isoformat(), threshold, tenant_id=tid_ov
        )
        cost_summary["dateRange"] = {
            "startDate": c_begin,
            "endDate": c_end,
            "days": c_span,
            "custom": cost_custom,
        }
    trend = []
    for i in range(span_days):
        day = (start_d + timedelta(days=i)).isoformat()
        trend.append(points.get(day, {"day": day, "orders": 0, "sales": 0, "priced": 0}))
    period_orders = sum(p["orders"] for p in trend)
    period_sales = round(sum(float(p["sales"] or 0) for p in trend), 2)
    period_priced = sum(p["priced"] for p in trend)
    bal_scope = [sid] if sid else (effective_ids if effective_ids is not None else (clean_multi or None))
    bal_allowed = effective_ids if effective_ids is not None else (None if user is None else _allowed_store_ids(user))
    balance_summary = wb_finance.summary(bal_scope, allowed_ids=bal_allowed, today_date=today)
    agent_summary = None
    if (user is None or user.get("role") == "admin") and not sid:
        all_bal_stores = (
            balance_summary["stores"]
            if (bal_scope is None and bal_allowed is None)
            else wb_finance.summary(today_date=today)["stores"]
        )
        with closing(shared.db()) as c:
            agent_summary = _overview_agent_summary(c, begin, end, today.isoformat(), all_bal_stores)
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
        "balanceSummary": balance_summary,
        "costSummary": cost_summary,
        "agentSummary": agent_summary,
        "feishuAlerts": feishu_alerts,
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
            "cost_daily_time",
            "cost_schedule_enabled",
        )
    }
    conf.update(workflow.purchase_status(agent_id=tid))
    app_id, _ = shared.feishu_credentials(agent_id=tid) if can_settings else ("", "")
    conf.update(
        {
            "feishuConnected": bool(shared.setting("feishu_auth", agent_id=tid)) if not can_settings else bool(app_id),
            "feishuApp": app_id,
            "extensionPath": str(shared.ROOT / "extension"),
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


def order_thumbnail(store_id, order_id, user=None, size="full"):
    user = _resolve_user(user)
    auth.require_feature(user, "orders", "overview")
    _require_store_access(user, store_id)
    with closing(shared.db()) as conn:
        row = conn.execute(
            """SELECT o.image_url,o.nm_id FROM wb_orders o JOIN stores s ON s.id=o.store_id
               WHERE o.store_id=? AND o.order_id=? AND s.removed_at IS NULL""",
            (store_id, order_id),
        ).fetchone()
    if not row:
        raise ValueError("该订单尚无主图。")
    return image_cache.load(image_cache.card_photo(store_id, row[1]), row[0], size)


def product_thumbnail(store_id, nm_id, user=None, size="full"):
    user = _resolve_user(user)
    auth.require_feature(user, "products", "messages", "rights", "listings", "orders")
    _require_store_access(user, store_id)
    s = shared.store(store_id)
    nm = wb_ops._number(nm_id, "商品编号")
    photo = image_cache.card_photo(store_id, nm)
    url = "" if any(photo.values()) else wb_ops.product_image_url(s, nm)
    return image_cache.load(photo, url, size)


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
    exact = [s for s in visible if s["name"].casefold() == name.casefold()]
    if len(exact)!=1:
        raise ValueError("店铺名称不唯一或未精确匹配，请在下拉框中选择对应的店铺编号。")
    return shared.store(exact[0]["id"])


def get_api(path, q, user=None):
    sid = q.get("store", "")
    if path == "health":
        return {"app": "wb-desk-local", "ok": True}
    user = _resolve_user(user)
    with shared.actor_context(user):
        return _get_api_inner(path, q, sid, user)


def _get_api_inner(path, q, sid, user):
    if path == "procurement/settings":
        return procurement.settings(user)
    if path == "logs/workload":
        return worklog.workload(user, q)
    allowed = _allowed_store_ids(user)
    if path == "rights/manual":
        auth.require_feature(user, "rights")
        _require_store_access(user, sid)
        return rights_auto.get_manual(shared.store(sid), q.get("claimId"))
    if path == "rights/automation":
        auth.require_feature(user, "rights")
        stores = [s for s in auth.visible_stores(user,shared.stores()) if not s["sandbox"] and (not sid or sid==s["id"])]
        if sid:
            _require_store_access(user,sid)
        return rights_auto.dashboard(stores)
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
            cost_start_date=q.get("costStartDate", ""),
            cost_end_date=q.get("costEndDate", ""),
            agent_id=q.get("agentId", ""),
        )
    if path == "settings":
        auth.require_feature(user, "settings")
        return config(user)
    if path == "stores":
        return _enriched_stores(user)
    if path == "orders":
        return _order_results(q, user)
    if path == "orders/export-fields":
        auth.require_feature(user, "orders")
        return order_export.options()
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
            if user.get("role") == "admin":
                jobs_rows = c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 30")
            elif auth.tenant_id(user) is None:
                jobs_rows = c.execute("SELECT * FROM jobs WHERE agent_id IS NULL ORDER BY id DESC LIMIT 30")
            else:
                jobs_rows = c.execute(
                    "SELECT * FROM jobs WHERE agent_id=? ORDER BY id DESC LIMIT 30", (int(auth.tenant_id(user)),)
                )
            return {
                "events": events,
                "jobs": [dict(r) for r in jobs_rows],
                "issues": issues,
            }
    if path == "job":
        with closing(shared.db()) as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (int(q["id"]),)).fetchone()
            if row:
                d = dict(row)
                if user.get("role") != "admin" and d.get("agent_id") != auth.tenant_id(user):
                    raise PermissionError("当前账号无权查看该任务。")
                return d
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
    if path == "listing/status":
        auth.require_feature(user, "listings")
        import direct_listing
        return direct_listing.queue_status(s)
    if path == "catalog/queue":
        auth.require_feature(user, "products")
        return catalog_queue.status(s, user, q)
    if path == "catalog/status":
        auth.require_feature(user, "products")
        return {"sync": wb_catalog.catalog_status(sid), "serverTime": int(time.time()),
                "queue":catalog_queue.status(s,user,{"mode":"rows","ids":q.get("ids","")})}
    if path == "catalog":
        auth.require_feature(user, "products")
        raw_cursor = q.get("cursor", "").strip()
        cursor = json.loads(raw_cursor) if raw_cursor else None
        raw_wh = q.get("warehouseId", "").strip()
        wh_id = int(raw_wh) if raw_wh.isdigit() else None
        data = wb_catalog.catalog_page(
            s,
            search=q.get("search", ""),
            limit=int(q.get("limit", 40)),
            cursor=cursor,
            trash=q.get("trash") == "1",
            warehouse_id=wh_id,
        )
        if not data["trash"]:
            procurement.attach_catalog_sources(s,user,data["items"])
        data["queue"] = catalog_queue.status(s,user,{"mode":"rows","ids":",".join(str(r["nmId"]) for r in data["items"])})
        return data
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
    if path == "orders/export":
        auth.require_feature(user, "orders")
        if b.get("scope") not in ("matches","page"):
            raise ValueError("请选择要导出的订单范围。")
        return _order_results(b, user, export=order_export.columns(b.get("columns")))
    if path in ("orders/tracking-preview", "orders/tracking"):
        auth.require_feature(user, "orders")
        targets, counts = _order_results(b, user, tracking=True)
        if path == "orders/tracking-preview":
            return counts
        if not targets:
            raise ValueError("所选范围没有符合条件的采购单，请检查筛选条件或勾选已有单号的订单。")
        owner = auth.tenant_id(user) or 0
        return workflow.job("拉取采购快递单号", lambda: procurement.pull_tracking(targets, user),
                            "procurement-tracking-" + str(owner))
    if path.startswith("procurement/"):
        return procurement.post(path[12:], b, user)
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
            if k in ("daily_time", "cost_daily_time") and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", sv):
                raise ValueError("时间格式应为 HH:MM。")
            if k == "cost_interval" and (not sv.isdigit() or not 1 <= int(sv) <= 1440):
                raise ValueError("成本检查间隔为 1 至 1440 分钟。")
            if k in ("schedule_enabled", "cost_schedule_enabled", "feishu_monthly") and sv not in ("1", "0"):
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
            from orders_feishu import SheetClient
            pair = (str(b.get("feishuApp", "")).strip(), str(b["feishuSecret"]).strip())
            encoded = shared.encode_feishu(*pair)
            # Test the candidate before committing any change, including URLs and timers.
            SheetClient(agent_id=tid,credentials=pair)
            v["feishu_auth"] = encoded
        elif "feishuApp" in b and str(b["feishuApp"]).strip() != shared.feishu_credentials(agent_id=tid)[0]:
            raise ValueError("更换飞书应用时，请同时填写 App ID 和 App Secret。")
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
    if path == "balances/refresh":
        auth.require_feature(user, "overview")
        req_stores = b.get("stores") if isinstance(b.get("stores"), list) and b.get("stores") else b.get("store")
        ids = auth.filter_store_ids(user, req_stores)
        ids = [i for i in ids if not shared.store(i)["sandbox"]]
        return wb_finance.refresh_balances(ids, force=bool(b.get("force", True)))
    if path == "sync":
        auth.require_feature(user, "orders", "overview")
        req_stores = b.get("stores") if isinstance(b.get("stores"), list) and b.get("stores") else b.get("store")
        subjects = _order_subjects(b, user)
        all_stores = shared.stores()
        ids = auth.filter_store_ids(user, req_stores, all_stores)
        if subjects is not None:
            matching = {s["id"] for s in all_stores if not s["sandbox"] and (s.get("owner_agent_id") or 0) in subjects}
            ids = [sid for sid in ids if sid in matching]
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
        # A multi-owner export applies each workbook's own cutoff in _effective_cutoff.
        since_val = (shared.setting("purchase_since", agent_id=tid) or None) if do_export and subjects is None else None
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
        req_stores = b.get("stores") if isinstance(b.get("stores"), list) and b.get("stores") else b.get("store")
        ids = auth.filter_store_ids(user, req_stores)
        if any(shared.store(i)["sandbox"] for i in ids):
            raise ValueError("沙盒订单不导出至采购业务表。")
        if path == "feishu/costs":
            return workflow.job("回读飞书采购成本", lambda: workflow.poll_costs(ids, agent_id=tid), "feishu")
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
        return workflow.launch(s, direct=True)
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
        import direct_listing
        direct_result = direct_listing.recheck(r["id"],s["id"])
        if direct_result is not None:
            return direct_result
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
    if path == "rights/configure":
        auth.require_feature(user, "rights")
        return rights_auto.configure(s,b.get("enabled"))
    if path == "rights/manual":
        auth.require_feature(user, "rights")
        return rights_auto.enqueue_manual(s, b.get("caseNo"), b.get("nmIds"))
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
    if path == "catalog/queue":
        auth.require_feature(user, "products")
        return catalog_queue.command(s, user, b)
    if path == "catalog/purchase":
        auth.require_feature(user, "products")
        return procurement.save_catalog_sources(s,user,b)
    if path == "catalog/sync":
        auth.require_feature(user, "products")
        status = catalog_cache.queue(sid)
        catalog_sync.start(sid)
        return {"sync": status, "serverTime": int(time.time())}
    if path == "catalog/prices":
        auth.require_feature(user, "products")
        require_write(s, "prices")
        items = b.get("items")
        if not s["sandbox"]:
            return catalog_queue.enqueue(s, user, "price", b)
        return workflow.job(
            "批量调价",
            lambda: wb_catalog.batch_update_prices(s, items),
            "catalog-prices-%s" % s["id"],
        )
    if path == "catalog/stocks":
        auth.require_feature(user, "products")
        require_write(s, "marketplace")
        wh_id = b.get("warehouseId")
        updates = b.get("updates")
        if not s["sandbox"]:
            return catalog_queue.enqueue(s, user, "stock", b)
        return workflow.job(
            "批量调整仓库库存",
            lambda: wb_catalog.batch_update_stocks(s, wh_id, updates),
            "catalog-inventory-%s" % s["id"],
        )
    if path == "catalog/trash":
        auth.require_feature(user, "products")
        zero_stocks = bool(b.get("zeroStocks", True))
        allow_unlisted = b.get("allowUnlisted") is True and zero_stocks
        require_write(s, *(["content", "marketplace"] if zero_stocks else ["content"]))
        nm_ids = b.get("nmIds") or []
        if str(b.get("confirm", "")).strip() not in (str(len(nm_ids)), "确认下架"):
            raise ValueError("请先输入确认数量或“确认下架”后再执行批量下架。")
        return workflow.job(
            "批量下架删除商品",
            lambda: wb_catalog.batch_trash(s, nm_ids, zero_stocks=zero_stocks, allow_unlisted=allow_unlisted),
            "catalog-inventory-%s" % s["id"],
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
            lambda: wb_catalog.batch_update_store_prices(
                s, p_mode, p_val, d_mode, d_val, term, preview_only=False, preview_key=b.get("previewKey")),
            "catalog-prices-%s" % s["id"],
        )
    if path == "catalog/recover":
        auth.require_feature(user, "products")
        require_write(s, "content")
        nm_ids = b.get("nmIds") or []
        return workflow.job(
            "批量恢复上架",
            lambda: wb_catalog.batch_recover(s, nm_ids),
            "catalog-inventory-%s" % s["id"],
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

    def _provider_store_id(self):
        hdr = self.headers.get("Authorization", "")
        return rights_auto.provider_store(hdr[7:]) if hdr.startswith("Bearer ") else None

    def output(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if not extra or "Cache-Control" not in extra:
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
                "/api/arbitration/manual",
                "/api/arbitration/withdraw",
                "/api/arbitration/job",
                "/api/arbitration/pdf",
                "/api/arbitration/observe",
                "/api/arbitration/receipt",
                "/api/arbitration/heartbeat",
                "/api/arbitration/proof",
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
                max_body = 1048576 if path == "extension/publish" and self.headers.get("Authorization","").startswith("Bearer ") else 160000
                if not 0 < size <= max_body:
                    raise ValueError("请求长度超限。")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("请求格式不正确。")
                if bridge:
                    hdr = self.headers.get("Authorization", "")
                    if not hdr.startswith("Bearer "):
                        raise PermissionError("需要扩展会话。")
                    result = workflow.bridge(path.split("/")[-1], hdr[7:], body)
                elif path in ("arbitration/observe","arbitration/receipt","arbitration/heartbeat"):
                    provider = self._provider_store_id()
                    if not provider or body.get("store")!=provider:
                        raise PermissionError("此接口需要该店专属的授权投诉数据源。")
                    callback = {"arbitration/observe":rights_auto.observe,"arbitration/receipt":rights_auto.receipt,
                                "arbitration/heartbeat":rights_auto.heartbeat}[path]
                    result = callback(shared.store(provider),body)
                elif arb_ext:
                    arb_user = self._bearer_arb_user()
                    if not arb_user:
                        raise UnauthorizedError("仲裁插件令牌无效或已停用，请在工作台重新生成。")
                    auth.require_feature(arb_user, "rights")
                    if path == "arbitration/manual":
                        result = post_api("rights/manual", body, user=arb_user)
                    elif path == "arbitration/recognize":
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
                elif path in ("arbitration/status","arbitration/proof") and self._provider_store_id():
                    provider = self._provider_store_id()
                    store = shared.store(provider)
                    if path == "arbitration/status":
                        result = {"stores":rights_auto.watches([store])}
                    elif query.get("store")==provider:
                        result = rights_auto.proof(store,query.get("claimId"),query.get("attemptId"),provider=True)
                    else:
                        raise PermissionError("附件不属于此数据源。")
                elif arb_ext:
                    arb_user = self._bearer_arb_user() or self._session_user()
                    if not arb_user:
                        raise UnauthorizedError("请先登录工作台或配置有效的仲裁插件令牌。")
                    auth.require_feature(arb_user, "rights")
                    if path == "arbitration/status":
                        stores = [s for s in auth.visible_stores(arb_user, shared.stores()) if not s["sandbox"]]
                        result = {
                            "user": arb_user["displayName"],
                            "stores": rights_auto.watches(stores),
                        }
                    elif path == "arbitration/manual":
                        result = get_api("rights/manual", query, user=arb_user)
                    elif path == "arbitration/job":
                        result = get_api("job", query, user=arb_user)
                    elif path == "arbitration/pdf":
                        result = get_api("case-pdf", query, user=arb_user)
                    elif path == "arbitration/proof":
                        _require_store_access(arb_user,query.get("store",""))
                        result = rights_auto.proof(shared.store(query["store"]),query.get("claimId"),query.get("attemptId"))
                    else:
                        raise ValueError("未知仲裁插件接口。")
                else:
                    user = self._session_user()
                    if not user:
                        raise UnauthorizedError("请先登录工作台。")
                    if path in ("order-image", "product-image"):
                        size = query.get("size", "full")
                        if path == "order-image":
                            raw, mime, etag = order_thumbnail(query.get("store", ""), query.get("order", ""), user, size)
                        else:
                            raw, mime, etag = product_thumbnail(query.get("store", ""), query.get("nm", ""), user, size)
                        headers = {"Cache-Control": "private, no-cache", "Vary": "Cookie", "ETag": etag}
                        tags = {tag.strip() for tag in self.headers.get("If-None-Match", "").split(",")}
                        if tags.intersection({etag, "W/" + etag, "*"}):
                            self.output(304, b"", mime, headers)
                        else:
                            self.output(200, raw, mime, headers)
                        return
                    if path == "rights/plugin.zip":
                        auth.require_feature(user,"rights")
                        self.output(200,_extension_zip_bytes("arbitration-extension"),"application/zip",
                                    {"Content-Disposition":'attachment; filename="wb-desk-arbitration.zip"'})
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
            if path == "orders/export" and isinstance(result, bytes):
                name = datetime.now(workflow.CN).strftime("FBS-orders-%Y%m%d-%H%M%S.xlsx")
                self.output(200, result, order_export.MIME, {"Content-Disposition": f'attachment; filename="{name}"'})
                return
            if isinstance(result, bytes):
                disposition = 'attachment; filename="WB-case-reply.pdf"'
                if path == "arbitration/proof":
                    label = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", query.get("claimId", ""))[:80]
                    disposition += "; filename*=UTF-8''" + quote("WB-" + label + "-reply.pdf", safe="")
                self.output(
                    200,
                    result,
                    "application/pdf",
                    {"Content-Disposition": disposition},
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
    wb_finance.init_db()
    wb_ops.init_ops()
    catalog_cache.init()
    image_cache.init()
    workflow.init()
    worklog.repair_history()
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
    parser.add_argument("--port", type=int, default=18765)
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
