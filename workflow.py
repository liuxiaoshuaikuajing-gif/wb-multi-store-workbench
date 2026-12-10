import concurrent.futures
import hashlib
import secrets
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

import shared


CN = timezone(timedelta(hours=8))
LISTING_SESSION_IDLE_SECONDS = 30 * 60
pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="wb-desk")
lock = threading.Lock()
active = set()


def init():
    import discount_daily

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
    with lock:
        if key in active:
            raise ValueError("相同任务正在运行，请查看操作日志。")
        active.add(key)
    with closing(shared.db()) as c, c:
        jid = c.execute(
            "INSERT INTO jobs(kind,state,detail,created,user_id,actor_name,agent_id) VALUES(?,'进行中','',?,?,?,?)",
            (kind, int(time.time()), uid, aname, aid),
        ).lastrowid

    def run():
        with shared.actor_context(actor):
            try:
                detail = str(fn() or "完成")
                state = "完成"
            except Exception as exc:
                detail, state = shared.short_error(exc), "失败"
            try:
                with closing(shared.db()) as cx, cx:
                    cx.execute(
                        "UPDATE jobs SET state=?,detail=?,finished=? WHERE id=?",
                        (state, detail[:1800], int(time.time()), jid),
                    )
                shared.event(kind, detail[:1200], level="info" if state == "完成" else "error")
            finally:
                with lock:
                    active.discard(key)

    pool.submit(run)
    return {"jobId": jid}


def launch(s):
    if s["expires"] <= time.time():
        raise ValueError("店铺令牌已过期。")
    if s["sandbox"]:
        raise ValueError("上品帮插件提交到正式店铺，请选择正式店铺。")
    if s["readonly"] or s["scopes"] & 10 != 10:
        raise ValueError("上架联动需要商品和价格折扣的写权限。")
    token = secrets.token_urlsafe(40)
    with closing(shared.db()) as c, c:
        now = int(time.time())
        c.execute("DELETE FROM extension_sessions WHERE expires<=?", (now,))
        if not c.execute(
            """INSERT INTO extension_sessions SELECT ?,id,? FROM stores
               WHERE id=? AND removed_at IS NULL AND connection_version=?""",
            (
                hashlib.sha256(token.encode()).hexdigest(),
                now + LISTING_SESSION_IDLE_SECONDS,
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
            """SELECT s.id,s.name,s.client_id,s.sandbox,s.readonly,s.expires,s.scopes FROM extension_sessions e JOIN stores s ON e.store_id=s.id
                WHERE e.digest=? AND e.expires>? AND s.removed_at IS NULL""",
            (digest, now),
        ).fetchone()
        if not row or str(body.get("shopId", "")) != row["id"]:
            raise PermissionError("扩展连接已过期或目标店铺不匹配，请从工作台重新打开。")
        writable = (
            not row["sandbox"] and not row["readonly"] and row["expires"] > now and row["scopes"] & 10 == 10
        )
        if action != "result" and not writable:
            raise PermissionError("店铺写权限已变更，请重新验证凭据后打开。")
        if writable:
            # Renew only this live session. An invalid action rolls back the update with the transaction.
            deadline = now + LISTING_SESSION_IDLE_SECONDS
            c.execute(
                "UPDATE extension_sessions SET expires=? WHERE digest=? AND expires<?",
                (deadline, digest, deadline),
            )
        if action == "session":
            return {"shopId": row["id"], "shopName": row["name"], "clientId": row["client_id"]}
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


def feishu_sync(store_ids, since_created=None):
    import orders_sync

    d = orders_sync.sync_feishu(store_ids=store_ids, since_created=since_created)
    if isinstance(d, dict) and d.get("errors"):
        raise ValueError("飞书同步未全部完成：" + "；".join(map(str, d["errors"]))[:1100])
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
        )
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


def poll_costs(store_ids):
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
    if result["errors"]:
        raise ValueError("；".join(result["errors"])[:1100])
    msg = "已从飞书回读 %s 笔采购成本。" % result["costs_read"]
    if matched:
        msg += "并补齐 %s 笔待核售价。" % matched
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


def purchase_status(now=None, agent_id=None):
    now = now or datetime.now(CN)
    since = shared.setting("purchase_since", agent_id=agent_id)
    if shared.setting("schedule_enabled", agent_id=agent_id) != "1":
        return {"purchaseNextRun": "", "purchaseSince": since}
    boundary = latest_boundary(now, shared.setting("daily_time", agent_id=agent_id))
    first_due = int(shared.setting("purchase_first_due", "0", agent_id=agent_id) or 0)
    if shared.setting("last_daily_date", agent_id=agent_id) >= boundary.date().isoformat():
        boundary += timedelta(days=1)
    due = max(int(boundary.timestamp()), first_due)
    return {
        "purchaseNextRun": datetime.fromtimestamp(due, CN).isoformat(timespec="seconds"),
        "purchaseSince": since,
    }


def _purchase_tick_for_scope(ids, agent_id=None):
    if not ids or shared.setting("schedule_enabled", agent_id=agent_id) != "1":
        return
    now = datetime.now(CN)
    epoch = int(now.timestamp())
    boundary = latest_boundary(now, shared.setting("daily_time", agent_id=agent_id))
    day = boundary.date().isoformat()
    key_prefix = "root" if agent_id is None else f"agent-{agent_id}"
    if (
        epoch >= int(shared.setting("purchase_first_due", "0", agent_id=agent_id) or 0)
        and shared.setting("last_daily_date", agent_id=agent_id) < day
        and epoch - int(shared.setting("last_daily_attempt", "0", agent_id=agent_id) or 0) >= 900
    ):

        def daily():
            if shared.setting("schedule_enabled", agent_id=agent_id) != "1":
                return "采购定时同步已关闭。"
            result = sync(ids, since_created=shared.setting("purchase_since", agent_id=agent_id) or None)
            shared.set_setting("last_daily_date", day, agent_id=agent_id)
            return result

        job(
            "定时导入飞书 FBS 订单",
            daily,
            "order-sync" if agent_id is None else f"order-sync-{key_prefix}",
        )
        shared.set_setting("last_daily_attempt", epoch, agent_id=agent_id)
    if epoch - int(shared.setting("last_cost_check", "0", agent_id=agent_id) or 0) >= 60 * int(
        shared.setting("cost_interval", agent_id=agent_id)
    ):
        job(
            "定时回读采购成本",
            lambda: (
                poll_costs(ids)
                if shared.setting("schedule_enabled", agent_id=agent_id) == "1"
                else "采购定时同步已关闭。"
            ),
            "feishu" if agent_id is None else f"feishu-{key_prefix}",
        )
        shared.set_setting("last_cost_check", epoch, agent_id=agent_id)


def purchase_tick():
    buckets = {}
    for s in shared.stores():
        if not s["sandbox"]:
            buckets.setdefault(s.get("owner_agent_id"), []).append(s["id"])
    for aid, ids in buckets.items():
        _purchase_tick_for_scope(ids, agent_id=aid)


def tick_loop(stop):
    import customer_schedule
    import discount_daily

    while not stop.wait(15):
        for name, tick in (
            ("每日前缀折扣", discount_daily.tick),
            ("客服巡视", customer_schedule.tick),
            ("飞书采购同步", purchase_tick),
        ):
            try:
                tick()
            except Exception as exc:
                if "正在运行" not in str(exc):
                    shared.event(name, shared.short_error(exc), level="error")
