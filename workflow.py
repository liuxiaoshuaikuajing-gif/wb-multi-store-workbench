import concurrent.futures
from contextvars import ContextVar
import hashlib
import secrets
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

import shared
import direct_listing


CN = timezone(timedelta(hours=8))
LOCAL_ORDER_REFRESH_SECONDS = 30 * 60
LISTING_SESSION_IDLE_SECONDS = 30 * 60
pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="wb-desk")
# Book imports share the order sync lock. A retry in each tenant can otherwise
# occupy every worker, including those needed by interactive store operations.
purchase_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="wb-purchase")
lock = threading.Lock()
active = set()
_catalog_queues = {}
_job_id = ContextVar("workbench_job_id", default=None)


def current_job_id():
    return _job_id.get()


def init():
    import catalog_queue
    import discount_daily
    import catalog_card_verify
    import catalog_price_sync
    import catalog_stock_verify

    with closing(shared.db()) as c, c:
        c.executescript(
            """
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,kind TEXT,state TEXT,detail TEXT,created INTEGER,finished INTEGER,
            user_id INTEGER, actor_name TEXT NOT NULL DEFAULT '', agent_id INTEGER);
        CREATE TABLE IF NOT EXISTS extension_sessions(digest TEXT PRIMARY KEY,store_id TEXT NOT NULL,expires INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS revoke_listing_sessions_on_reconnect
            AFTER UPDATE OF connection_version ON stores
            WHEN OLD.connection_version <> NEW.connection_version
            BEGIN DELETE FROM extension_sessions WHERE store_id=NEW.id; END;
        CREATE TABLE IF NOT EXISTS listings(id INTEGER PRIMARY KEY,store_id TEXT NOT NULL,vendor TEXT NOT NULL,
            stage TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', nm INTEGER, task INTEGER,
            created INTEGER NOT NULL, updated INTEGER NOT NULL, next_at INTEGER NOT NULL DEFAULT 0,
            attempt TEXT, UNIQUE(store_id,vendor));
        """
        )
        if not any(r[1] == "attempt" for r in c.execute("PRAGMA table_info(listings)")):
            c.execute("ALTER TABLE listings ADD COLUMN attempt TEXT")
        if "direct" not in {r[1] for r in c.execute("PRAGMA table_info(extension_sessions)")}:
            c.execute("ALTER TABLE extension_sessions ADD COLUMN direct INTEGER NOT NULL DEFAULT -1")
        direct_listing.init(c)
        catalog_card_verify.init(c)
        catalog_price_sync.init(c)
        catalog_stock_verify.init(c)
        catalog_queue.init(c)
        jcols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        for col_name, definition in (
            ("user_id", "INTEGER"),
            ("actor_name", "TEXT NOT NULL DEFAULT ''"),
            ("agent_id", "INTEGER"),
        ):
            if col_name not in jcols:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {definition}")
        c.execute("UPDATE jobs SET state='中断',detail='服务已经重启，请重新检查。' WHERE state='进行中'")
        c.execute(
            "UPDATE listings SET stage='待复核',detail='上次提交结果待确认，请回查。' WHERE stage IN ('准备提交折扣','提交中')"
        )
        c.execute("DELETE FROM extension_sessions WHERE expires<=?", (int(time.time()),))
        c.execute("UPDATE listings SET stage='上架已受理' WHERE stage='等待商品卡'")
    discount_daily.init()


class JobBusy(ValueError):
    pass


def _catalog_result(db, jid, kind, result):
    """Recover the durable receipt even when a later cache read failed."""
    import catalog_card_verify
    import catalog_price_sync
    import catalog_stock_verify

    data = result if isinstance(result, dict) else {}
    if kind in ("批量下架删除商品", "批量恢复上架") and (result is None or data.get("cardCheck")):
        return catalog_card_verify.outcome(db, jid) or data
    if kind in ("批量调价", "全店批量调价"):
        ref = data.get("priceRef")
        if result is None:
            row = db.execute("SELECT ref FROM catalog_price_batches WHERE job_id=? LIMIT 1", (jid,)).fetchone()
            ref = row[0] if row else None
        if ref:
            return catalog_price_sync.bind_job(db, ref, jid)
    if kind == "批量调整仓库库存":
        ref = data.get("stockReceipt")
        if result is None:
            row = db.execute("SELECT receipt FROM catalog_stock_checks WHERE job_id=? LIMIT 1", (jid,)).fetchone()
            ref = row[0] if row else None
        if ref:
            return catalog_stock_verify.bind_job(db, ref, jid)
    return data


def job(kind, fn, key=None):
    key = key or kind
    actor = shared.current_actor()
    who = actor or {}
    uid = who.get("id")
    role = str(who.get("role") or "")
    disp = str(who.get("displayName") or who.get("username") or "").strip() if who else ""
    uname = str(who.get("username") or "").strip() if who else ""
    aname = (f"{disp} (@{uname})" if (disp and uname and disp != uname) else (disp or uname))[:100]
    aid = uid if role == "agent" else (who.get("parentId") if who else None)
    serial = ((kind == "批量调价" and key.startswith("catalog-prices-")) or
              (kind == "批量调整仓库库存" and key.startswith("catalog-inventory-")))

    def run():
        with shared.actor_context(actor):
            context = _job_id.set(jid)
            result = None
            try:
                if queued and time.monotonic() - created > 120:
                    raise ValueError("本次操作排队超过两分钟，未发送至 WB，请刷新数据后重新确认。")
                if queued and uid:
                    import auth
                    sid = key.split("-", 2)[2]
                    with closing(shared.db()) as c:
                        user = c.execute("SELECT * FROM users WHERE id=? AND enabled=1", (uid,)).fetchone()
                        current = auth._public_user(user) if user and auth._parent_enabled(c, user) else None
                    if (not current or auth.tenant_id(current) != auth.tenant_id(actor)
                            or current["role"] != role or not auth.has_feature(current, "products")
                            or not auth.can_access_store(current, sid)):
                        raise PermissionError("排队期间账号或店铺权限已变更，本次未提交。")
                result = fn()
                if isinstance(result, dict) and "detail" in result:
                    detail, state = str(result["detail"]), result.get("jobState", "完成")
                else:
                    detail, state = str(result or "完成"), "完成"
            except Exception as exc:
                detail, state = shared.short_error(exc), getattr(exc, "jobState", "失败")
            try:
                with closing(shared.db()) as cx, cx:
                    cx.execute("BEGIN IMMEDIATE")
                    tracking = _catalog_result(cx, jid, kind, result)
                    if "jobState" in tracking:
                        detail, state = tracking["detail"], tracking["jobState"]
                    counts = tracking.get("counts") or {}
                    checking = state == "待核实" or counts.get("pending") or counts.get("quarantine")
                    cx.execute(
                        "UPDATE jobs SET state=?,detail=?,finished=? WHERE id=?",
                        (state, detail[:1800], None if checking else int(time.time()), jid),
                    )
                level = "info" if state == "完成" else "error" if state == "失败" else "warning"
                shared.event(kind, detail[:1200], level=level)
            finally:
                _job_id.reset(context)
                with lock:
                    backlog = _catalog_queues.get(key)
                    following = backlog.pop(0) if backlog else None
                    if not following:
                        active.discard(key)
                        _catalog_queues.pop(key, None)
                if following:
                    pool.submit(following)

    # Each waiting action keeps its own actor and receipt. A queued shop must not
    # consume the shared executor while the preceding WB request is in flight.
    created = time.monotonic()
    with lock:
        queued = key in active
        if queued:
            if not serial or key not in _catalog_queues:
                raise JobBusy("相同任务正在运行，请查看操作日志。")
            if len(_catalog_queues[key]) >= 12:
                raise JobBusy("本店排队任务较多，请稍后重试或勾选商品批量操作。")
        with closing(shared.db()) as c, c:
            jid = c.execute(
                "INSERT INTO jobs(kind,state,detail,created,user_id,actor_name,agent_id) VALUES(?,'进行中',?,?,?,?,?)",
                (kind, "本店前一操作处理中，已排队。" if queued else "", int(time.time()), uid, aname, aid),
            ).lastrowid
        if queued:
            _catalog_queues[key].append(run)
            return {"jobId": jid, "queued": True}
        active.add(key)
        if serial:
            _catalog_queues[key] = []
    is_purchase = key in ("order-sync", "feishu") or str(key).startswith(("order-sync-agent-", "feishu-agent-"))
    executor = purchase_pool if is_purchase else pool
    executor.submit(run)
    return {"jobId": jid}


def launch(s, direct=False):
    if s["expires"] <= time.time():
        raise ValueError("店铺令牌已过期。")
    if s["sandbox"]:
        raise ValueError("上架需要选择正式店铺。")
    scopes = 26 if direct else 10
    if s["readonly"] or s["scopes"] & scopes != scopes:
        raise ValueError("直接上架需要商品、价格折扣和 Marketplace 仓库库存写权限。" if direct
                         else "上架联动需要商品和价格折扣的写权限。")
    token = secrets.token_urlsafe(40)
    with closing(shared.db()) as c, c:
        now = int(time.time())
        c.execute("DELETE FROM extension_sessions WHERE expires<=?", (now,))
        if not c.execute(
            """INSERT INTO extension_sessions(digest,store_id,expires,direct) SELECT ?,id,?,? FROM stores
               WHERE id=? AND removed_at IS NULL AND connection_version=?""",
            (
                hashlib.sha256(token.encode()).hexdigest(),
                now + LISTING_SESSION_IDLE_SECONDS,
                int(direct),
                s["id"],
                s.get("connection_version", 1),
            ),
        ).rowcount:
            raise ValueError("店铺接入信息已变更，请重新打开。")
    return {"launchToken": token, "shopId": s["id"], "shopName": s["name"]}


def bridge(action, token, body):
    digest = hashlib.sha256(token.encode()).hexdigest()
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        row = c.execute(
            """SELECT s.id,s.name,s.client_id,s.sandbox,s.readonly,s.expires,s.scopes,s.connection_version,e.direct FROM extension_sessions e JOIN stores s ON e.store_id=s.id
                WHERE e.digest=? AND e.expires>? AND s.removed_at IS NULL""",
            (digest, now),
        ).fetchone()
        if not row or str(body.get("shopId", "")) != row["id"]:
            raise PermissionError("扩展连接已过期或目标店铺不匹配，请从工作台重新打开。")
        direct = row["direct"] == 1
        required = 26 if direct else 10
        writable = not row["sandbox"] and not row["readonly"] and row["expires"] > now and row["scopes"] & required == required
        if row["direct"] == -1 and action not in ("session", "result"):
            raise ValueError("工作台已升级，请从工作台下载新版直传插件。")
        if action != "result" and not writable:
            raise PermissionError("店铺写权限已变更，请重新验证凭据后打开。")
        if writable and row["direct"] != -1:
            # Renew only this live session. An invalid action rolls back the update with the transaction.
            deadline = now + LISTING_SESSION_IDLE_SECONDS
            c.execute(
                "UPDATE extension_sessions SET expires=? WHERE digest=? AND expires<?",
                (deadline, digest, deadline),
            )
        if action == "session":
            if direct:
                return {"shopId": row["id"], "shopName": row["name"], "route": "wb-direct"}
            return {"shopId": row["id"], "shopName": row["name"], "clientId": row["client_id"]}
        if direct and action != "result":
            if action == "exchange-rate":
                c.commit()
                return direct_listing.exchange_rate()
            if action == "legacyReceipt":
                attempt = body.get("attemptId")
                if not isinstance(attempt, str) or not 12 <= len(attempt) <= 128:
                    return {"matched": False}
                found = c.execute("""SELECT 1 FROM listings l WHERE store_id=? AND vendor=? AND attempt=?
                    AND NOT EXISTS(SELECT 1 FROM direct_listings d WHERE d.id=l.id)""",
                    (row["id"], str(body.get("vendorCode") or ""), attempt)).fetchone()
                return {"matched": bool(found)}
            if action == "publish":
                return direct_listing.enqueue(c, row, body)
            if action == "warehouses":
                c.commit()
                store = shared.store(row["id"])
                if store["connection_version"] != row["connection_version"]:
                    raise PermissionError("店铺接入已更新，请从工作台重新打开。")
                return {"warehouses": direct_listing.warehouses(store)}
            raise ValueError("请使用新版 WB 直传插件。")
        client = str(body.get("clientId") or "").strip()
        if not client or len(client) > 130 or (row["client_id"] and row["client_id"] != client):
            raise ValueError("上品帮店铺不匹配。")
        if action == "bind":
            conflict = c.execute(
                "SELECT 1 FROM stores WHERE client_id=? AND id<>? AND removed_at IS NULL", (client, row["id"])
            ).fetchone()
            if conflict:
                raise ValueError("此上品帮店铺已绑定其他 WB 店铺。")
            c.execute("UPDATE stores SET client_id=? WHERE id=?", (client, row["id"]))
            return {"ok": True}
        if row["client_id"] != client:
            raise ValueError("请先确认上品帮店铺绑定。")
        code = str(body.get("vendorCode") or "").strip()
        if not code or len(code) > 50:
            raise ValueError("货号需为 1 至 50 个字符。")
        old = c.execute(
            "SELECT * FROM listings WHERE store_id=? AND vendor=?", (row["id"], code)
        ).fetchone()
        if action == "reserve":
            if old and old["stage"] != "插件失败":
                return {"action": "review" if old["stage"] in ("待复核", "提交中") else "skip"}
            attempt = secrets.token_urlsafe(18)
            c.execute(
                """INSERT INTO listings(store_id,vendor,stage,created,updated,attempt) VALUES(?,?,'提交中',?,?,?)
                ON CONFLICT(store_id,vendor) DO UPDATE SET stage='提交中',updated=excluded.updated,detail='',attempt=excluded.attempt""",
                (row["id"], code, now, now, attempt),
            )
            return {"action": "submit", "attemptId": attempt}
        if action == "result":
            if old and c.execute("SELECT 1 FROM direct_listings WHERE id=?", (old["id"],)).fetchone():
                return {"ok": True, "superseded": True}
            stage = {"accepted": "上架已受理", "failed": "插件失败", "uncertain": "待复核"}.get(
                body.get("status")
            )
            if not stage or not old:
                raise ValueError("缺少上架预留记录。")
            # Pre-migration reservations have no attempt. Accept their original receipts only
            # until a new reservation replaces them with a distinct attempt identifier.
            if (old["attempt"] or "") != (body.get("attemptId") or ""):
                return {"ok": True, "superseded": True}
            if old["stage"] == "提交中" or (
                old["stage"] == "待复核" and not old["nm"] and body.get("status") == "accepted"
            ):
                c.execute(
                    "UPDATE listings SET stage=?,updated=?,next_at=?,detail=? WHERE id=?",
                    (stage, now, now, shared.short_error(body.get("detail", "")), old["id"]),
                )
            return {"ok": True}
        raise ValueError("未知扩展动作。")


def track(store_id, code):
    code = code.strip()
    if not code or len(code) > 50:
        raise ValueError("请输入真实且唯一的卖家货号（至多 50 个字符）。")
    now = int(time.time())
    with closing(shared.db()) as c, c:
        c.execute(
            """INSERT INTO listings(store_id,vendor,stage,created,updated) VALUES(?,?,'待核对商品卡',?,?)
                 ON CONFLICT(store_id,vendor) DO NOTHING""",
            (store_id, code, now, now),
        )


def _sheet_errors(result):
    # Manual edits remain visible in the order review list. Failed reads or
    # writes, invalid row identities and unknown errors must still fail the job.
    return result.get("sync_errors",result.get("errors")) or []


def _review_notice(result):
    count = result.get("review_count",0)
    paid = result.get("paid_items_updated",0)
    return (("已按 1688 实付记录回填 %d 笔商品资料。" % paid) if paid else "") + (
        ("已保留 %d 笔飞书原值，请在 FBS 订单筛选「飞书待核对」。" % count) if count else "")


def feishu_sync(store_ids, since_created=None):
    import orders_sync

    d = orders_sync.sync_feishu(store_ids=store_ids, since_created=since_created)
    if isinstance(d, dict) and _sheet_errors(d):
        raise ValueError("飞书同步未全部完成：" + "；".join(map(str, _sheet_errors(d)))[:1100])
    if isinstance(d, dict):
        return (
            "、".join(
                "%s %s" % (label, d[key])
                for key, label in (
                    ("inserted", "新增"),
                    ("exported", "核对行数"),
                    ("updated", "更新"),
                    ("costs_read", "成本回读"),
                    ("images", "图片"),
                )
                if key in d
            )
            or "飞书采购表已同步"
        ) + ("。" + _review_notice(d) if _review_notice(d) else "")
    return "飞书采购表已同步"


def sync(store_ids, export=True, since_created=None, history_days=None, photo_limit=-1):
    import orders_sync

    result = []
    failures = []
    for sid in store_ids:
        try:
            s = shared.store(sid)
        except ValueError as exc:
            failures.append(shared.short_error(exc))
            continue
        try:
            d = orders_sync.sync_orders(s, export=False, history_days=history_days, photo_limit=photo_limit)
            faults = d.get("errors") or []
            result.append(
                "%s：读取 %s 笔，新增 %s 笔" % (s["name"], d.get("fetched", 0), d.get("inserted", 0))
            )
            if faults:
                failures.append(s["name"] + "：" + shared.short_error(faults))
        except Exception as exc:
            failures.append(s["name"] + "：" + shared.short_error(exc))
    if export:
        try:
            info = feishu_sync(store_ids, since_created=since_created)
            result.append("飞书：" + str(info)[:350])
            if isinstance(info, dict) and info.get("errors"):
                failures.append("飞书：" + shared.short_error(info["errors"]))
        except Exception as exc:
            failures.append("飞书：" + shared.short_error(exc))
    if failures:
        raise ValueError("；".join(failures + result)[:1800])
    return "；".join(result)


def _collect_for_reconcile(sid, now, since_created, agent_id, daily=False):
    import orders_sync

    store = shared.store(sid)
    if store["sandbox"] or store.get("owner_agent_id") != agent_id:
        raise ValueError("店铺已移出当前同步范围。")
    cutoffs = [since_created]
    if store.get("store_group") == "old":
        cutoffs.append(shared.setting("feishu_old_since", agent_id=agent_id))
    starts = []
    for value in filter(None, cutoffs):
        start = datetime.fromisoformat(value)
        starts.append(int((start if start.tzinfo else start.replace(tzinfo=CN)).timestamp()))
    # _collect tracks both history coverage and a moving watermark for each store.
    days = max(1, (now - max(starts) + orders_sync.DAY - 1) // orders_sync.DAY) if starts else None
    result = orders_sync._result()
    orders_sync._collect(store, now, result, history_days=days)
    orders_sync.sync_statuses(store, now, days=30 if daily else 2)
    if daily or result["inserted"]:
        for enrich in (
            lambda: orders_sync.sync_warehouses(store, now),
            lambda: orders_sync._match_prices(store, now, result, limit=-1 if daily else 150),
            lambda: orders_sync._photos(store, result, limit=4),
        ):
            try:
                enrich()
            except Exception:
                result["errors"].append("订单资料待补齐")
    return result


def _collect_purchase_orders(store_ids, agent_id, since, *, daily):
    """WB -> workbench only. This step must never open or write a Feishu sheet."""
    now = int(time.time())
    ready = []
    wb_errors = 0
    pending_data = 0
    # WB intake writes idempotently by order key. Keep network reads outside the
    # shared Feishu write lock so independent cost polling can continue.
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as intake:
        tasks = {intake.submit(_collect_for_reconcile, sid, now, since, agent_id, daily): sid
                 for sid in dict.fromkeys(store_ids)}
        for task in concurrent.futures.as_completed(tasks):
            try:
                outcome = task.result()
            except Exception:
                wb_errors += 1
                continue
            ready.append(tasks[task])
            if outcome.get("errors"):
                pending_data += 1
    return sorted(ready), wb_errors, pending_data


def _refresh_local_orders(store_ids, agent_id):
    if shared.setting("schedule_enabled", agent_id=agent_id) != "1":
        return "采购定时同步已关闭。"
    since = shared.setting("purchase_since", agent_id=agent_id) or None
    ready, errors, pending = _collect_purchase_orders(store_ids, agent_id, since, daily=False)
    detail = "已刷新工作台 %d 家店铺，%d 家读取失败，%d 家资料待补齐。未导入飞书。" % (len(ready), errors, pending)
    if errors:
        raise ValueError(detail)
    return detail


def reconcile_purchase(store_ids, agent_id=None, *, scheduled_for=None):
    import orders_sync

    if shared.setting("schedule_enabled", agent_id=agent_id) != "1":
        return "采购定时同步已关闭。"
    since = shared.setting("purchase_since", agent_id=agent_id) or None
    ready, wb_errors, pending_data = _collect_purchase_orders(store_ids, agent_id, since, daily=True)
    sheet = {}
    if shared.setting("schedule_enabled", agent_id=agent_id) != "1":
        return "采购定时同步已关闭。"
    if scheduled_for is not None and (
            shared.setting("daily_time", agent_id=agent_id) != scheduled_for.strftime("%H:%M")
            or int(shared.setting("purchase_first_due", "0", agent_id=agent_id) or 0) > scheduled_for.timestamp()):
        return "定时设置已变更，已取消本次飞书导入。"
    if ready:
        try:
            sheet = orders_sync.reconcile_feishu(ready, since_created=since, agent_id=agent_id)
        except Exception as exc:
            sheet = {"errors": [str(exc)]}
    errors = _sheet_errors(sheet)
    failed = wb_errors or errors or pending_data
    summary = ["有异常" if failed else "已核对", "补单 %d 笔" % sheet.get("inserted", 0),
               "排序移动 %d 行（已确认 %d 次移动）" % (sheet.get("moved", 0), sheet.get("operations", 0))]
    if sheet.get("blocked"):
        summary.append("%d 处时间倒序由手工行或无法核验的行隔开，已保留原位置" % sheet["blocked"])
    if sheet.get("remaining"):
        summary.append("排序待续，下次导入时继续")
    if wb_errors:
        summary.append("WB 订单或状态读取失败 %d 家，下次导入时重试" % wb_errors)
    if pending_data:
        summary.append("%d 家店铺的售价、图片或仓库资料待补齐" % pending_data)
    if errors:
        summary.append("飞书核对失败 %d 项" % len(errors))
        if any("10014" in str(err) for err in errors):
            summary.append("飞书鉴权失败（10014），请更新与 App ID 配对的 App Secret")
        elif any("99991672" in str(err) for err in errors):
            summary.append("请在飞书开放平台开通并发布所需权限")
    detail = "，".join(summary) + "。" + _review_notice(sheet)
    # A sub-account can read shared configuration. Publish counts and fixed
    # messages only, and commit the result and its timestamp together.
    status = {"last_reconcile_at": int(time.time()), "last_reconcile_detail": detail}
    if scheduled_for is not None and not failed:
        status["last_daily_date"] = scheduled_for.date().isoformat()
    save_settings(status, agent_id=agent_id)
    if failed:
        raise ValueError(detail)
    return detail


def poll_costs(store_ids, agent_id=None):
    import orders_sync

    matched = 0
    ids = list(map(str, store_ids or []))
    if ids:
        with closing(shared.db()) as c:
            pending_sids = [
                r[0]
                for r in c.execute(
                    """SELECT DISTINCT o.store_id FROM wb_orders o JOIN stores s ON s.id=o.store_id
                       WHERE s.sandbox=0 AND s.removed_at IS NULL
                         AND o.sheet_managed=1 AND o.seller_price IS NULL
                         AND o.store_id IN ("""
                    + ",".join("?" for _ in ids)
                    + ")",
                    ids,
                )
            ]
        if pending_sids:
            now_ts = int(time.time())
            last_recheck = int(shared.setting("last_price_recheck", "0") or 0)
            if now_ts - last_recheck >= 900:
                shared.set_setting("last_price_recheck", now_ts)
                try:
                    rechecked = orders_sync.recheck_prices(pending_sids)
                    matched = int(rechecked.get("matched") or 0)
                except Exception:
                    pass
    result = orders_sync.poll_costs(store_ids)
    if _sheet_errors(result):
        raise ValueError("；".join(_sheet_errors(result))[:1100])
    msg = "已从飞书回读 %s 笔采购成本。" % result["costs_read"] + _review_notice(result)
    if matched:
        msg += "并补齐 %s 笔待核售价。" % matched
    shared.set_setting("last_cost_sync_at", int(time.time()), agent_id=agent_id)
    shared.set_setting("last_cost_sync_detail", msg, agent_id=agent_id)
    return msg


def latest_boundary(now, hhmm):
    hour, minute = map(int, hhmm.split(":"))
    boundary = now.astimezone(CN).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return boundary if boundary <= now else boundary - timedelta(days=1)


def save_settings(values, now=None, agent_id=None):
    """Arm the next scheduled run and retain the first export window for late WB orders."""
    now = now or datetime.now(CN)
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        if agent_id is not None:
            previous = dict(
                c.execute("SELECT key,value FROM agent_settings WHERE agent_id=?", (int(agent_id),))
            )
        else:
            previous = dict(c.execute("SELECT key,value FROM settings"))
        changes = dict(values)
        enabled = changes.get("schedule_enabled", previous.get("schedule_enabled", "0")) == "1"
        clock_time = changes.get(
            "daily_time", previous.get("daily_time", shared.DEFAULT_CONFIG["daily_time"])
        )
        if enabled and (
            previous.get("schedule_enabled", "0") != "1"
            or clock_time != previous.get("daily_time", shared.DEFAULT_CONFIG["daily_time"])
        ):
            boundary = latest_boundary(now, clock_time)
            changes["purchase_first_due"] = int((boundary + timedelta(days=1)).timestamp())
            if not previous.get("purchase_since"):
                changes["purchase_since"] = boundary.isoformat(timespec="milliseconds")
        cost_enabled = changes.get("cost_schedule_enabled", previous.get("cost_schedule_enabled", "0")) == "1"
        cost_clock = changes.get(
            "cost_daily_time", previous.get("cost_daily_time", shared.DEFAULT_CONFIG["cost_daily_time"])
        )
        if cost_enabled and (
            previous.get("cost_schedule_enabled", "0") != "1"
            or cost_clock != previous.get("cost_daily_time", shared.DEFAULT_CONFIG["cost_daily_time"])
        ):
            c_boundary = latest_boundary(now, cost_clock)
            changes["cost_first_due"] = int((c_boundary + timedelta(days=1)).timestamp())
        if agent_id is not None:
            c.executemany(
                "INSERT OR REPLACE INTO agent_settings(agent_id,key,value) VALUES(?,?,?)",
                [(int(agent_id), key, str(value)) for key, value in changes.items()],
            )
        else:
            c.executemany(
                "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                [(key, str(value)) for key, value in changes.items()],
            )


def _next_order_import(now, agent_id):
    """One automatic start per Beijing day, only in the configured minute."""
    now = now.astimezone(CN)
    hour, minute = map(int, shared.setting("daily_time", agent_id=agent_id).split(":"))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    first = int(shared.setting("purchase_first_due", "0", agent_id=agent_id) or 0)
    attempted = int(shared.setting("last_daily_attempt", "0", agent_id=agent_id) or 0)
    if (now >= slot + timedelta(minutes=1)
            or attempted >= now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            or shared.setting("last_daily_date", agent_id=agent_id) >= slot.date().isoformat()):
        slot += timedelta(days=1)
    return max(slot, datetime.fromtimestamp(first, CN))


def _daily_import(ids, agent_id, slot):
    # The per-tenant job key excludes concurrent runs. Persist the attempt
    # before contacting WB or Feishu so partial writes and restarts cannot replay it.
    if (shared.setting("schedule_enabled", agent_id=agent_id) != "1"
            or _next_order_import(slot, agent_id) != slot):
        return "定时设置已变更或本日已执行，已跳过本次导入。"
    shared.set_setting("last_daily_attempt", int(slot.timestamp()), agent_id=agent_id)
    return reconcile_purchase(ids, agent_id, scheduled_for=slot)


def purchase_status(now=None, agent_id=None):
    now = now or datetime.now(CN)
    since = shared.setting("purchase_since", agent_id=agent_id)
    purchase_next = ""
    if shared.setting("schedule_enabled", agent_id=agent_id) == "1":
        purchase_next = _next_order_import(now, agent_id).isoformat(timespec="seconds")
    cost_next = ""
    if shared.setting("cost_schedule_enabled", agent_id=agent_id) == "1":
        c_boundary = latest_boundary(now, shared.setting("cost_daily_time", agent_id=agent_id) or "22:00")
        c_first_due = int(shared.setting("cost_first_due", "0", agent_id=agent_id) or 0)
        if shared.setting("last_cost_daily_date", agent_id=agent_id) >= c_boundary.date().isoformat():
            c_boundary += timedelta(days=1)
        c_due = max(int(c_boundary.timestamp()), c_first_due)
        cost_next = datetime.fromtimestamp(c_due, CN).isoformat(timespec="seconds")
    return {
        "purchaseNextRun": purchase_next,
        "purchaseSince": since,
        "purchaseReconcileLastAt": int(shared.setting("last_reconcile_at", "0", agent_id=agent_id) or 0),
        "purchaseReconcileDetail": shared.setting("last_reconcile_detail", agent_id=agent_id),
        "costNextRun": cost_next,
        "costLastSync": int(shared.setting("last_cost_sync_at", "0", agent_id=agent_id) or 0),
        "costLastDetail": shared.setting("last_cost_sync_detail", agent_id=agent_id),
    }


def _schedule_job(kind, fn, key):
    try:
        job(kind, fn, key)
    except JobBusy:
        return False
    return True


def _purchase_tick_for_scope(ids, agent_id=None):
    if not ids:
        return
    order_on = shared.setting("schedule_enabled", agent_id=agent_id) == "1"
    cost_daily_on = shared.setting("cost_schedule_enabled", agent_id=agent_id) == "1"
    if not order_on and not cost_daily_on:
        return
    now = datetime.now(CN)
    epoch = int(now.timestamp())
    key_prefix = "root" if agent_id is None else f"agent-{agent_id}"
    feishu_job_key = "feishu" if agent_id is None else f"feishu-{key_prefix}"

    if order_on:
        order_job_key = "order-sync" if agent_id is None else f"order-sync-{key_prefix}"
        slot = _next_order_import(now, agent_id)
        if now >= slot:
            # A busy key can be tried again in this minute. A started job cannot.
            _schedule_job("定时导入飞书 FBS 订单", lambda: _daily_import(ids, agent_id, slot), order_job_key)
        else:
            # Keep the FBS list fresh without opening Feishu. Do not occupy
            # the daily import worker immediately before the scheduled time.
            first = int(shared.setting("purchase_first_due", "0", agent_id=agent_id) or 0)
            last = int(shared.setting("last_local_order_refresh", agent_id=agent_id)
                       or shared.setting("last_reconcile_attempt", agent_id=agent_id) or 0)
            daily = int(shared.setting("last_daily_attempt", "0", agent_id=agent_id) or 0)
            if (epoch >= first and epoch - max(last, daily) >= LOCAL_ORDER_REFRESH_SECONDS
                    and slot - now > timedelta(minutes=5)):
                if _schedule_job("刷新工作台 FBS 订单（仅本地）",
                                 lambda: _refresh_local_orders(ids, agent_id), order_job_key):
                    shared.set_setting("last_local_order_refresh", epoch, agent_id=agent_id)

    cost_daily_ran = False
    if cost_daily_on:
        c_boundary = latest_boundary(now, shared.setting("cost_daily_time", agent_id=agent_id) or "22:00")
        c_day = c_boundary.date().isoformat()
        if (
            epoch >= int(shared.setting("cost_first_due", "0", agent_id=agent_id) or 0)
            and shared.setting("last_cost_daily_date", agent_id=agent_id) < c_day
            and epoch - int(shared.setting("last_cost_daily_attempt", "0", agent_id=agent_id) or 0) >= 900
        ):

            def daily_cost():
                if shared.setting("cost_schedule_enabled", agent_id=agent_id) != "1":
                    return "每日采购成本定时拉取已关闭。"
                res = poll_costs(ids) if agent_id is None else poll_costs(ids, agent_id=agent_id)
                shared.set_setting("last_cost_daily_date", c_day, agent_id=agent_id)
                return res

            cost_daily_ran = _schedule_job("定时拉取每日采购成本", daily_cost, feishu_job_key)
            if cost_daily_ran:
                shared.set_setting("last_cost_daily_attempt", epoch, agent_id=agent_id)
                shared.set_setting("last_cost_check", epoch, agent_id=agent_id)

    if order_on and not cost_daily_ran and epoch - int(shared.setting("last_cost_check", "0", agent_id=agent_id) or 0) >= 60 * int(
        shared.setting("cost_interval", agent_id=agent_id)
    ):
        queued = _schedule_job(
            "定时回读采购成本",
            lambda: (
                (poll_costs(ids) if agent_id is None else poll_costs(ids, agent_id=agent_id))
                if shared.setting("schedule_enabled", agent_id=agent_id) == "1"
                else "采购定时同步已关闭。"
            ),
            feishu_job_key,
        )
        if queued:
            shared.set_setting("last_cost_check", epoch, agent_id=agent_id)


def purchase_tick():
    buckets = {}
    for s in shared.stores():
        if not s["sandbox"]:
            buckets.setdefault(s.get("owner_agent_id"), []).append(s["id"])
    for aid, ids in buckets.items():
        with shared.actor_context({"role": "system", "parentId": aid, "displayName": "采购定时任务"}):
            _purchase_tick_for_scope(ids, agent_id=aid)


def tick_loop(stop):
    import order_profit
    import catalog_queue
    import procurement
    import catalog_sync
    import customer_schedule
    import discount_daily
    import wb_finance
    import rights_auto

    # Only poll due product receipts and listing work on the short cadence.
    # Heavy full-catalog scans and other scheduled jobs retain their cadence.
    next_regular = time.monotonic() + 15
    while not stop.wait(3):
        try:
            catalog_queue.tick()
        except Exception as exc:
            shared.event("商品批量同步", shared.short_error(exc), level="error")
        if time.monotonic() < next_regular:
            try:
                catalog_sync.receipt_tick()
                direct_listing.tick()
            except Exception as exc:
                shared.event("商品回执", shared.short_error(exc), level="error")
            continue
        next_regular = time.monotonic() + 15
        for name, tick in (
            ("线上商品缓存", catalog_sync.tick),
            ("WB 直接上架", direct_listing.tick),
            ("登记投诉案件", rights_auto.manual_tick),
            ("每日前缀折扣", discount_daily.tick),
            ("客服巡视", customer_schedule.tick),
            ("飞书采购同步", purchase_tick),
            ("1688 付款及物流回查", procurement.tick),
            ("店铺余额快照", wb_finance.tick),
            ("FBS 利润账单", order_profit.tick),
        ):
            try:
                tick()
            except Exception as exc:
                if "正在运行" not in str(exc):
                    shared.event(name, shared.short_error(exc), level="error")
