"""Daily per-shop seller discounts, with literal vendor-code matching and durable WB receipts."""

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone

import shared
import history
import wb_ops
import price_review


CN = timezone(timedelta(hours=8))
DEFAULT_TIME = "10:00"
PAGE_SIZE = 100
BATCH_SIZE = 500
_workers = ThreadPoolExecutor(max_workers=24, thread_name_prefix="wb-daily-discount")
_active = set()
_guard = threading.Lock()


@contextmanager
def database():
    with closing(shared.db()) as conn, conn:
        yield conn


def init():
    with database() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS discount_rules(
               store_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, prefixes TEXT NOT NULL,
               run_time TEXT NOT NULL, first_day TEXT NOT NULL, lease TEXT NOT NULL DEFAULT '',
               lease_until INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS discount_runs(
               store_id TEXT NOT NULL, day TEXT NOT NULL, phase TEXT NOT NULL DEFAULT '扫描中',
               cursor TEXT, prefixes TEXT NOT NULL, scanned INTEGER NOT NULL DEFAULT 0,
               detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(store_id,day));
            CREATE TABLE IF NOT EXISTS discount_items(
               store_id TEXT NOT NULL, nm INTEGER NOT NULL, vendor TEXT NOT NULL, day TEXT NOT NULL,
               state TEXT NOT NULL, task INTEGER, detail TEXT NOT NULL DEFAULT '',
               updated INTEGER NOT NULL, next_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(store_id,nm));
            CREATE INDEX IF NOT EXISTS discount_items_due ON discount_items(store_id,state,next_at);
        """
        )
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='listings'").fetchone():
            c.execute(
                """INSERT OR IGNORE INTO discount_rules(store_id,enabled,prefixes,run_time,first_day)
                         SELECT DISTINCT store_id,0,'[]','10:00','' FROM listings WHERE nm IS NOT NULL
                         AND (stage='等待折扣回查' AND task IS NOT NULL OR stage IN ('准备提交折扣','待复核'))"""
            )
            c.execute(
                """INSERT OR IGNORE INTO discount_items(store_id,nm,vendor,day,state,task,detail,updated)
                         SELECT store_id,nm,vendor,'',CASE WHEN task IS NULL THEN '待人工核对' ELSE '已受理' END,
                         task,'升级前已登记的折扣任务，等待 WB 回查',updated FROM listings WHERE nm IS NOT NULL
                         AND (stage='等待折扣回查' AND task IS NOT NULL OR stage IN ('准备提交折扣','待复核'))"""
            )
        rule_cols = {r[1] for r in c.execute("PRAGMA table_info(discount_rules)")}
        if "manual_day" not in rule_cols:
            c.execute("ALTER TABLE discount_rules ADD COLUMN manual_day TEXT NOT NULL DEFAULT ''")
        run_cols = {r[1] for r in c.execute("PRAGMA table_info(discount_runs)")}
        if "matched" not in run_cols:
            c.execute("ALTER TABLE discount_runs ADD COLUMN matched INTEGER NOT NULL DEFAULT 0")
        if "submitted" not in run_cols:
            c.execute("ALTER TABLE discount_runs ADD COLUMN submitted INTEGER NOT NULL DEFAULT 0")
        price_review.migrate(c)


def prefixes(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError("请填写货号前缀，最多 200 个。")
    result = []
    for entry in value:
        if not isinstance(entry, str):
            raise ValueError("货号前缀必须为文本。")
        for part in re.split(r"[\r\n,，、;；]+", entry):
            part = part.strip()
            if not part:
                continue
            if len(part) > 100 or any(ord(ch) < 32 for ch in part):
                raise ValueError("每个前缀最多 100 个字符，不能含控制字符。")
            if part not in result:
                result.append(part)
    if len(result) > 200:
        raise ValueError("货号前缀最多 200 个。")
    return result


def _writable(s):
    if s["expires"] <= time.time() or s["readonly"] or (not s["sandbox"] and s["scopes"] & 10 != 10):
        raise ValueError("启用折扣需要此店有效的商品和价格折扣读写权限。")


def _next_run_label(row, last, now=None):
    if not row or not row["enabled"]:
        return "未启用"
    now = now or datetime.now(CN)
    today = now.date().isoformat()
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    hhmm = now.strftime("%H:%M")
    run_time = row["run_time"] or DEFAULT_TIME
    first_day = row["first_day"] or today
    manual_day = row["manual_day"] or ""
    if last and last["day"] == today:
        if last["phase"] in ("扫描中", "核价中"):
            return "今日执行中"
        if last["phase"] == "完成":
            return f"今日已完成 · 明日 {run_time}"
    if manual_day == today:
        return "今日立即执行"
    if first_day > today:
        return f"{'明日' if first_day == tomorrow else first_day} {run_time}"
    if hhmm >= run_time:
        return f"今日待执行（{run_time}）"
    return f"今日 {run_time}"


def _rule(c, sid):
    row = c.execute(
        "SELECT enabled,prefixes,run_time,first_day,manual_day FROM discount_rules WHERE store_id=?", (sid,)
    ).fetchone()
    last = c.execute(
        "SELECT day,phase,scanned,matched,submitted,detail FROM discount_runs WHERE store_id=? ORDER BY day DESC LIMIT 1",
        (sid,),
    ).fetchone()
    pending_review = c.execute(
        "SELECT COUNT(*) FROM discount_items WHERE store_id=? AND state='待人工核对' AND task IS NULL",
        (sid,),
    ).fetchone()[0]
    return {
        "enabled": bool(row and row["enabled"]),
        "prefixes": json.loads(row["prefixes"]) if row else [],
        "time": row["run_time"] if row else DEFAULT_TIME,
        "firstDay": row["first_day"] if row else "",
        "nextRun": _next_run_label(row, last),
        "pendingReview": pending_review,
        "last": dict(last) if last else None,
    }


def rule(s):
    with database() as c:
        return _rule(c, s["id"])


def all_rules(allowed_stores=None):
    with database() as c:
        rows = [
            dict(store, rule=_rule(c, store["id"]))
            for store in c.execute(
                "SELECT id,name,readonly,scopes,expires,store_group FROM stores WHERE sandbox=0 AND removed_at IS NULL ORDER BY store_group,name COLLATE NOCASE,id"
            )
        ]
        if allowed_stores is not None:
            allowed = set(map(str, allowed_stores))
            rows = [r for r in rows if r["id"] in allowed]
        return rows


def _save_rules(ids, body, formal, now=None):
    if (
        not isinstance(ids, list)
        or not ids
        or len(ids) > 500
        or any(not isinstance(i, str) or not i or len(i) > 200 for i in ids)
    ):
        raise ValueError("请至少勾选一家有效的目标店铺。")
    ids = list(dict.fromkeys(ids))
    enabled = body.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("请选择是否启用每日折扣。")
    values = prefixes(body.get("prefixes"))
    clock = body.get("time", "")
    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
        raise ValueError("请填写有效的北京时间 HH:MM。")
    if enabled and not values:
        raise ValueError("启用每日折扣前，请至少填写一个货号前缀。")
    now = now or datetime.now(CN)
    today = now.date().isoformat()
    hhmm = now.strftime("%H:%M")
    encoded = json.dumps(values, ensure_ascii=False)
    rescheduled = 0
    with database() as c:
        c.execute("BEGIN IMMEDIATE")
        for sid in ids:
            s = c.execute(
                "SELECT id,name,sandbox,readonly,scopes,expires FROM stores WHERE id=? AND removed_at IS NULL", (sid,)
            ).fetchone()
            if not s or (formal and s["sandbox"]):
                raise ValueError("批量规则包含无效店铺或沙盒，整批设置未保存。")
            if enabled or formal:
                _writable(s)
            old = c.execute(
                "SELECT enabled,first_day,prefixes,run_time FROM discount_rules WHERE store_id=?", (sid,)
            ).fetchone()
            if hhmm <= clock:
                first = (
                    min(old["first_day"], today)
                    if old and old["enabled"] and old["first_day"]
                    else today
                )
            elif old and old["enabled"] and old["first_day"]:
                first = old["first_day"]
            else:
                first = (now.date() + timedelta(days=1)).isoformat()
            c.execute(
                """INSERT INTO discount_rules(store_id,enabled,prefixes,run_time,first_day,manual_day) VALUES(?,?,?,?,?,'')
                ON CONFLICT(store_id) DO UPDATE SET enabled=excluded.enabled,prefixes=excluded.prefixes,
                run_time=excluded.run_time,first_day=excluded.first_day,retry_at=0,
                manual_day=CASE WHEN excluded.enabled=0 THEN '' ELSE discount_rules.manual_day END""",
                (sid, int(enabled), encoded, clock, first),
            )
            if enabled:
                today_run = c.execute(
                    "SELECT phase,prefixes FROM discount_runs WHERE store_id=? AND day=?", (sid, today)
                ).fetchone()
                if today_run and today_run["phase"] == "完成":
                    ran_prefixes = json.loads(today_run["prefixes"])
                    time_moved_forward = bool(old and clock != old["run_time"] and hhmm <= clock)
                    if values != ran_prefixes or time_moved_forward:
                        c.execute(
                            "DELETE FROM discount_runs WHERE store_id=? AND day=? AND phase='完成'",
                            (sid, today),
                        )
                        c.execute(
                            "UPDATE discount_rules SET first_day=CASE WHEN first_day>? THEN ? ELSE first_day END WHERE store_id=?",
                            (today, today, sid),
                        )
                        rescheduled += 1
    return {"count": len(ids), "rescheduled": rescheduled} if rescheduled else {"count": len(ids)}


def run_now(ids, now=None):
    """Trigger today's batch immediately for selected enabled stores without double-discounting done items."""
    if (
        not isinstance(ids, list)
        or not ids
        or len(ids) > 500
        or any(not isinstance(i, str) or not i or len(i) > 200 for i in ids)
    ):
        raise ValueError("请先勾选要立即执行折扣的店铺。")
    ids = list(dict.fromkeys(ids))
    now = now or datetime.now(CN)
    today = now.date().isoformat()
    started = []
    with database() as c:
        c.execute("BEGIN IMMEDIATE")
        for sid in ids:
            s = c.execute(
                "SELECT id,name,sandbox,readonly,scopes,expires FROM stores WHERE id=? AND removed_at IS NULL", (sid,)
            ).fetchone()
            if not s or s["sandbox"]:
                raise ValueError("包含无效店铺或沙盒，未触发执行。")
            _writable(s)
            conf = c.execute(
                "SELECT enabled,prefixes,first_day FROM discount_rules WHERE store_id=?", (sid,)
            ).fetchone()
            if not conf or not conf["enabled"] or not json.loads(conf["prefixes"]):
                raise ValueError("「%s」尚未启用每日折扣或未填写货号前缀，请先保存规则。" % s["name"])
            c.execute(
                "DELETE FROM discount_runs WHERE store_id=? AND day=? AND phase='完成'",
                (sid, today),
            )
            c.execute(
                """UPDATE discount_rules SET manual_day=?, retry_at=0,
                   first_day=CASE WHEN first_day='' OR first_day>? THEN ? ELSE first_day END
                   WHERE store_id=?""",
                (today, today, today, sid),
            )
            started.append(s["name"])
    shared.event("手动立即执行每日折扣", "、".join(started[:10]) + (" 等 %d 家" % len(started) if len(started) > 10 else ""))
    tick()
    return {"count": len(started)}


def release_pending(sid="", allowed_stores=None):
    """Batch-release stuck '待人工核对' records without WB task IDs so the next run re-reads live WB discounts."""
    now = int(time.time())
    with database() as c:
        c.execute("BEGIN IMMEDIATE")
        writable_ids = [
            r[0]
            for r in c.execute(
                """SELECT id FROM stores WHERE removed_at IS NULL AND sandbox=0
                   AND readonly=0 AND expires>? AND (scopes & 10)=10"""
                + (" AND id=?" if sid else ""),
                (now, sid) if sid else (now,),
            )
        ]
        if allowed_stores is not None:
            allowed = set(map(str, allowed_stores))
            writable_ids = [i for i in writable_ids if i in allowed]
        if not writable_ids:
            return {"released": 0}
        placeholders = ",".join("?" for _ in writable_ids)
        changed = c.execute(
            f"""UPDATE discount_items SET state='已人工核对',detail='已批量放行，下个批次重新读取 WB 折扣',
                updated=?,next_at=0
                WHERE store_id IN ({placeholders}) AND state='待人工核对' AND task IS NULL""",
            (now, *writable_ids),
        ).rowcount
    if changed:
        shared.event("批量放行待核对折扣", "已放行 %d 条无回执记录，下个批次将重新核价" % changed, sid or None)
    return {"released": changed}


def save_rules(ids, body):
    return _save_rules(ids, body, True)


def save_rule(s, body):
    _save_rules([s["id"]], body, False)
    return rule(s)


def _matches(vendor, values):
    return isinstance(vendor, str) and bool(values) and vendor.startswith(tuple(values))


def _plan_step(price, vendor, held):
    """Choose at most one discount for this Beijing day's run using the current seller price."""
    if not price:
        return "待下次核价", "WB 价格接口暂未返回该商品", None
    if price.get("vendorCode") != vendor:
        return "已跳过", "WB 价格目录与商品卡的卖家货号不一致", None
    if held:
        return "已跳过", "商品已有 WB 价格审查，本批次跳过。", None
    current = price.get("discount")
    problem = price_review.current_price_problem(price, current)
    if problem:
        return "待下次核价", problem, None
    if current == 49:
        return "已生效", "当前人民币售价及 49% 卖家折扣已核对", None
    target = 25 if current < 25 else 49
    return "提交中", f"本批次卖家折扣从 {current}% 调整到 {target}%", target


def _page(s, cursor):
    if cursor is not None:
        if (
            not isinstance(cursor, dict)
            or set(cursor) != {"updatedAt", "nmID"}
            or not isinstance(cursor["updatedAt"], str)
            or len(cursor["updatedAt"]) > 80
            or type(cursor["nmID"]) is not int
            or cursor["nmID"] <= 0
        ):
            raise ValueError("商品游标无效，请从头预览。")
    page = wb_ops.products(s, limit=PAGE_SIZE, cursor=cursor)
    if page["cursor"] and page["cursor"] == cursor:
        raise ValueError("WB 商品游标没有前进，请稍后再试。")
    return page["items"], page["cursor"]


def preview(s, values, cursor=None):
    values = prefixes(values)
    if not values:
        return {"items": [], "scanned": 0, "cursor": None, "matched": 0}
    found, scanned = {}, 0
    for _ in range(3):
        items, cursor = _page(s, cursor)
        scanned += len(items)
        found.update(
            {
                r["nmId"]: {"nmId": r["nmId"], "vendor": r["vendorCode"]}
                for r in items
                if _matches(r["vendorCode"], values)
            }
        )
        if not cursor:
            break
    sample = list(found.values())[:20]
    if sample:
        ids = [item["nmId"] for item in sample]
        try:
            prices = _prices(s, ids)
            held = price_review.quarantine(s, ids)
        except (ValueError, OSError) as exc:
            for item in sample:
                item.update(
                    currentDiscount=None,
                    nextDiscount=None,
                    stepNote="价格预览暂不可用：" + shared.short_error(exc),
                )
        else:
            with database() as c:
                saved = {
                    r["nm"]: r
                    for r in c.execute(
                        "SELECT nm,state,day FROM discount_items WHERE store_id=? AND nm IN ("
                        + ",".join("?" for _ in ids)
                        + ")",
                        (s["id"], *ids),
                    )
                }
            today = datetime.now(CN).date().isoformat()
            for item in sample:
                nm = item["nmId"]
                price = prices.get(nm) or {}
                _, note, target = _plan_step(price, item["vendor"], nm in held)
                old = saved.get(nm)
                if old and (
                    old["state"]
                    in ("提交中", "已受理", "待人工核对", "价格审查中", "审查需核对", "审查已结束")
                    or (old["day"] == today and old["state"] == "阶段折扣已生效")
                ):
                    note, target = "已有折扣记录：" + old["state"], None
                item.update(
                    currentDiscount=(
                        price.get("discount") if price.get("vendorCode") == item["vendor"] else None
                    ),
                    nextDiscount=target,
                    stepNote=note,
                )
    return {
        "items": sample,
        "scanned": scanned,
        "matched": len(found),
        "cursor": cursor,
    }


def _shop_filter(sid, allowed_stores=None):
    if sid:
        return ("store_id IN (SELECT id FROM stores WHERE id=? AND removed_at IS NULL)", (sid,))
    if allowed_stores is not None:
        ids = list(map(str, allowed_stores))
        if not ids:
            return ("0", ())
        ph = ",".join("?" for _ in ids)
        return (f"store_id IN (SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL AND id IN ({ph}))", tuple(ids))
    return ("store_id IN (SELECT id FROM stores WHERE sandbox=0 AND removed_at IS NULL)", ())


def _public(row):
    item = dict(row)
    item.pop("baseline", None)
    item["review_info"] = json.loads(item["review_info"] or "{}")
    return item


def results(sid="", paging=None, allowed_stores=None):
    where, args = _shop_filter(sid, allowed_stores)
    with database() as c:
        if paging is not None:
            page = history.query_page(
                c,
                paging,
                columns="d.*",
                source="discount_items d JOIN stores s ON s.id=d.store_id",
                where=where,
                args=args,
                order="d.updated DESC,d.nm DESC,d.store_id",
                searchable=(
                    "s.name",
                    "d.store_id",
                    "d.vendor",
                    "d.nm",
                    "d.task",
                    "d.state",
                    "d.detail",
                    "coalesce(nullif(d.day,''),'升级前')",
                    """CASE WHEN d.task IS NULL AND d.state IN ('待核价','待下次核价','已跳过') THEN '—'
                                    WHEN d.target_discount=25 THEN '25%（阶段）'
                                    WHEN d.target_discount=49 THEN '49%（最终）' ELSE '—' END""",
                ),
            )
            page["items"] = [_public(row) for row in page["items"]]
            return page
        rows = c.execute(
            "SELECT * FROM discount_items WHERE " + where + " ORDER BY updated DESC,nm DESC LIMIT 150",
            args,
        )
        return [_public(r) for r in rows]


def review_results(sid="", allowed_stores=None):
    where, args = _shop_filter(sid, allowed_stores)
    with database() as c:
        return [
            _public(r)
            for r in c.execute(
                "SELECT * FROM discount_items WHERE "
                + where
                + " AND (review_evidence=1 OR review_info IS NOT NULL) ORDER BY (state IN ('已生效','阶段折扣已生效')),updated DESC,nm",
                args,
            )
        ]


def pending_count(sid="", allowed_stores=None):
    where, args = _shop_filter(sid, allowed_stores)
    with database() as c:
        return c.execute(
            "SELECT COUNT(*) FROM discount_items WHERE "
            + where
            + " AND state IN ('待核价','已受理','待人工核对','提交中','价格审查中','审查需核对','审查已结束')",
            args,
        ).fetchone()[0]


def release(s, nm):
    _writable(s)
    with database() as c:
        previous = c.execute(
            "SELECT state FROM discount_items WHERE store_id=? AND nm=?", (s["id"], int(nm))
        ).fetchone()
    state = previous["state"] if previous else None
    if state == "审查已结束":
        latest = recheck_review(s, nm)
        if latest["state"] != state or latest["review_info"].get("active") is not False:
            raise ValueError("WB 当前仍有审查或现行折扣已变动，请查看最新回查结果。")
    elif state != "待人工核对":
        raise ValueError("仅可解除本店待人工核对或已结束且未生效的审查记录。")
    with database() as c:
        changed = c.execute(
            """UPDATE discount_items SET state='已人工核对',detail='下个每日批次重新读取 WB 折扣',
                 updated=? WHERE store_id=? AND nm=? AND state=?""",
            (int(time.time()), s["id"], int(nm), state),
        )
        if not changed.rowcount:
            raise ValueError("仅可解除本店等待人工核对的记录。")
    shared.event("人工核对折扣回执", str(nm), s["id"])
    return {"ok": True}


def _rows(response, key):
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise ValueError("WB 返回的折扣数据缺少 " + key)
    return data[key]


def _prices(s, ids):
    result = wb_ops.wb(s, "prices", "/api/v2/list/goods/filter", "POST", {"nmList": ids})
    return {r["nmID"]: r for r in _rows(result, "listGoods") if r.get("nmID") in ids}


def _mark(c, sid, ids, state, note, now, task=None, delay=0, receipt_only=False):
    condition = " AND state IN ('待人工核对','已受理')" if receipt_only else ""
    c.executemany(
        """UPDATE discount_items SET state=?,detail=?,task=?,updated=?,next_at=?
                     WHERE store_id=? AND nm=?"""
        + condition,
        [(state, note, task, now, now + delay, sid, nm) for nm in ids],
    )


def _history_errors(s, task, expected):
    if not task:
        return {}, set()
    try:
        response = wb_ops.wb(s, "prices", "/api/v2/history/tasks?uploadID=" + str(task))
    except shared.WBError as exc:
        if exc.status != 404:
            raise
        return {}, set()
    meta = response.get("data") or {}
    if meta.get("uploadID") not in (None, task):
        raise ValueError("WB 回传的折扣任务编号不匹配。")
    if meta.get("status") == 4:
        return {nm: "WB 已取消该折扣任务" for nm in expected}, set()
    if meta.get("status") not in (3, 5, 6):
        return {}, set()
    details = wb_ops.wb(s, "prices", "/api/v2/history/goods/task?limit=1000&offset=0&uploadID=" + str(task))
    errors, verified = {}, set()
    for item in _rows(details, "historyGoods"):
        nm = item.get("nmID")
        if nm not in expected:
            continue
        vendor, target = expected[nm]
        message = shared.short_error(item.get("errorText") or "WB 未应用折扣")
        if item.get("errorText") or item.get("status") == 3 or meta.get("status") == 6:
            errors[nm] = message
        if (
            meta.get("uploadID") == task
            and item.get("discount") == target
            and item.get("vendorCode") == vendor
            and item.get("currencyIsoCode4217") == "CNY"
            and "price" in item
            and item["price"] is None
            and price_review.is_quarantine(message)
        ):
            verified.add(nm)
    return errors, verified


_review_locks = {}


def _reconcile(s, now, only_nm=None):
    # Manual checks run beside scheduled checks; serialize observations per store.
    with _guard:
        lock = _review_locks.setdefault(s["id"], threading.Lock())
    with lock:
        return _read_receipts(s, now, only_nm)


def _read_receipts(s, now, only_nm):
    sid = s["id"]
    with database() as c:
        if only_nm is not None:
            rows = c.execute(
                "SELECT * FROM discount_items WHERE store_id=? AND nm=?", (sid, only_nm)
            ).fetchall()
            if not rows or not (
                rows[0]["review_evidence"]
                or rows[0]["review_info"]
                or rows[0]["state"] in ("已受理", "待人工核对")
            ):
                raise ValueError("未找到该店可回查的折扣审查记录。")
        else:
            c.execute(
                """UPDATE discount_items SET state='待人工核对',detail='上次提交中断，先读取 WB 实际折扣'
                         WHERE store_id=? AND state='提交中'""",
                (sid,),
            )
            rows = c.execute(
                """SELECT * FROM discount_items WHERE store_id=? AND next_at<=?
                             AND state IN ('待人工核对','已受理','价格审查中','审查需核对','审查已结束')
                             ORDER BY next_at,nm LIMIT ?""",
                (sid, now, BATCH_SIZE),
            ).fetchall()
        if not rows:
            return
        c.executemany(
            "UPDATE discount_items SET next_at=? WHERE store_id=? AND nm=?",
            [(now + 300, sid, row["nm"]) for row in rows],
        )

    ids = [row["nm"] for row in rows]
    current = _prices(s, ids)
    pending = price_review.quarantine(s, ids)
    tasks = {}
    for row in sorted(rows, key=lambda r: r["history_checked"]):
        nm = row["nm"]
        price = current.get(nm, {})
        if (
            row["review_evidence"]
            and row["history_checked"]
            and only_nm is None
            and now - row["history_checked"] < 3600
        ):
            continue
        if (
            row["task"]
            and not row["review_receipt"]
            and (
                nm in pending
                or (
                    not row["review_evidence"]
                    and (
                        price.get("vendorCode") != row["vendor"]
                        or price.get("discount") != row["target_discount"]
                    )
                )
            )
        ):
            tasks.setdefault(row["task"], {})[nm] = (row["vendor"], row["target_discount"])
    errors = {}
    receipts = set()
    attempted = set()
    retry_delay = 0
    for task, expected in list(tasks.items())[:4]:
        attempted.update(expected)
        try:
            task_errors, verified = _history_errors(s, task, expected)
        except (ValueError, shared.WBError) as exc:
            shared.event("WB 历史折扣回执等待重试", shared.short_error(exc), sid, level="warning")
            if getattr(exc, "status", 0) == 429:
                retry_delay = max(300, getattr(exc, "retry_after", 0))
                break
            continue
        errors.update(task_errors)
        receipts.update(verified)
    with database() as c:
        for row in rows:
            nm = row["nm"]
            price = current.get(nm, {})
            error = errors.get(nm)
            proof = bool(row["review_evidence"] or price_review.is_quarantine(error))
            verified = bool(row["review_receipt"] or nm in receipts)
            snapshot = row["review_info"]
            checked = row["review_checked"]
            history_checked = now if nm in attempted else row["history_checked"]
            interval = 300
            if proof or snapshot or nm in pending:
                state, note, record = price_review.classify(row, price, pending.get(nm), verified)
                snapshot, checked = json.dumps(record, ensure_ascii=False), now
                if state in ("已生效", "阶段折扣已生效"):
                    interval = 0
                elif state == "审查已结束":
                    interval = 1800
                elif nm in pending and row["task"] in tasks and nm not in attempted:
                    interval = 30
            elif (
                price.get("vendorCode") == row["vendor"] and price.get("discount") == row["target_discount"]
            ):
                state, note = price_review.observed(row, price)
                if state not in ("已生效", "阶段折扣已生效"):
                    snapshot, checked = json.dumps({"active": False, "matchesIntent": False}), now
            elif error:
                state, note = "折扣失败", error
            elif not row["task"]:
                state, note, interval = (
                    "待人工核对",
                    "尚未核实 WB 受理结果，继续回查现行价格与审查清单",
                    3600,
                )
            else:
                state, note = "已受理", "等待 WB 回传该商品的实际折扣"
            c.execute(
                """UPDATE discount_items SET state=?,detail=?,updated=?,next_at=?,review_evidence=?,
                         review_info=?,review_checked=?,review_receipt=?,history_checked=? WHERE store_id=? AND nm=? AND state=? AND task IS ?
                         AND day=? AND vendor=?""",
                (
                    state,
                    note,
                    now,
                    now + max(interval, retry_delay),
                    int(proof),
                    snapshot,
                    checked,
                    int(verified),
                    history_checked,
                    sid,
                    nm,
                    row["state"],
                    row["task"],
                    row["day"],
                    row["vendor"],
                ),
            )
        if retry_delay:
            c.execute(
                "UPDATE discount_rules SET retry_at=MAX(retry_at,?) WHERE store_id=?",
                (now + retry_delay, sid),
            )
        if only_nm is not None:
            return _public(
                c.execute(
                    "SELECT * FROM discount_items WHERE store_id=? AND nm=?", (sid, only_nm)
                ).fetchone()
            )


def recheck_review(store, nm_id):
    if isinstance(nm_id, bool) or not str(nm_id).isdigit() or not 0 < int(nm_id) < 2**63:
        raise ValueError("商品编号无效。")
    return _reconcile(store, int(time.time()), int(nm_id))


def _scan_page(s, run, now):
    cursor = json.loads(run["cursor"]) if run["cursor"] else None
    items, following = _page(s, cursor)
    values = json.loads(run["prefixes"])
    found = [
        (s["id"], r["nmId"], r["vendorCode"], run["day"], now)
        for r in items
        if _matches(r["vendorCode"], values)
    ]
    with database() as c:
        c.executemany(
            """INSERT INTO discount_items(store_id,nm,vendor,day,state,updated) VALUES(?,?,?,?,'待核价',?)
                    ON CONFLICT(store_id,nm) DO UPDATE SET vendor=excluded.vendor,day=excluded.day,state='待核价',
                    task=NULL,detail='',updated=excluded.updated,next_at=0,baseline=NULL,target_discount=49,review_evidence=0,review_receipt=0,history_checked=0,review_info=NULL,review_checked=0
                    WHERE discount_items.day<>excluded.day AND discount_items.state NOT IN ('提交中','已受理','待人工核对','价格审查中','审查需核对','审查已结束')""",
            found,
        )
        c.execute(
            """UPDATE discount_runs SET scanned=scanned+?,matched=matched+?,cursor=?,phase=?,detail='' WHERE store_id=? AND day=?""",
            (
                len(items),
                len(found),
                json.dumps(following) if following else None,
                "扫描中" if following else "核价中",
                s["id"],
                run["day"],
            ),
        )


def _send_batch(s, day, clock, lease):
    sid = s["id"]
    with database() as c:
        batch = c.execute(
            """SELECT nm,vendor FROM discount_items WHERE store_id=? AND day=? AND state='待核价'
                           ORDER BY nm LIMIT ?""",
            (sid, day, BATCH_SIZE),
        ).fetchall()
    if not batch:
        return False
    ids = [r["nm"] for r in batch]
    current = _prices(s, ids)
    pending = price_review.quarantine(s, ids)
    targets = {}
    with database() as c:
        c.execute("BEGIN IMMEDIATE")
        now = int(clock())
        if datetime.fromtimestamp(now, CN).date().isoformat() != day:
            return True  # The next loop opens the new Beijing day, without posting yesterday's step.
        rule_row = c.execute(
            "SELECT enabled,prefixes,lease FROM discount_rules WHERE store_id=?", (sid,)
        ).fetchone()
        if rule_row["lease"] != lease:
            return True
        if not rule_row["enabled"]:
            return False
        c.execute(
            "UPDATE discount_rules SET lease_until=? WHERE store_id=? AND lease=?", (now + 180, sid, lease)
        )
        values = json.loads(rule_row["prefixes"])
        manual = {r[0] for r in c.execute("""SELECT nm FROM catalog_queue WHERE store_id=? AND kind='price'
            AND version=? AND state IN ('waiting','dispatch','checking')""",(sid,s.get("connection_version",1)))} if c.execute(
            "SELECT 1 FROM sqlite_master WHERE name='catalog_queue'").fetchone() else set()
        for row in batch:
            nm, vendor = row["nm"], row["vendor"]
            price = current.get(nm)
            if nm in manual:
                state,note = "已跳过","已有人工调价待同步，本轮不覆盖"
            elif not _matches(vendor, values):
                state, note = "已跳过", "当前规则不再匹配该货号"
            else:
                state, note, target = _plan_step(price, vendor, nm in pending)
                if target is not None:
                    targets[nm] = target
                    c.execute(
                        "UPDATE discount_items SET baseline=?,target_discount=? WHERE store_id=? AND nm=?",
                        (price_review.baseline(price), target, sid, nm),
                    )
            _mark(c, sid, [nm], state, note, now)
    if not targets:
        return True
    try:
        response = wb_ops.wb(
            s,
            "prices",
            "/api/v2/upload/task",
            "POST",
            {"data": [{"nmID": nm, "discount": target} for nm, target in targets.items()]},
        )
        task = (response.get("data") or {}).get("id")
        if type(task) is not int or task <= 0:
            raise ValueError("WB 未提供有效的折扣任务编号")
    except Exception as exc:
        code = getattr(exc, "status", 0)
        state = "待人工核对"
        if code == 429:
            state = "待核价"  # The server explicitly rejected the rate-limited request.
        elif code in (400, 401, 403, 404, 422):
            state = "折扣失败"
        with database() as c:
            _mark(c, sid, targets, state, shared.short_error(exc), now, delay=120)
        if code == 429:
            raise
        return True
    with database() as c:
        _mark(c, sid, targets, "已受理", "WB 已接收本次折扣，等待价格回查", now, task, 120)
        c.execute(
            "UPDATE discount_runs SET submitted=submitted+? WHERE store_id=? AND day=?",
            (len(targets), sid, day),
        )
    return True


def process_store(sid, clock=time.time):
    """Acquire a renewable SQLite lease before any network activity for this shop."""
    token = uuid.uuid4().hex
    now = int(clock())
    with database() as c:
        if not c.execute(
            """UPDATE discount_rules SET lease=?,lease_until=? WHERE store_id=?
                          AND lease_until<=? AND retry_at<=?
                          AND store_id IN (SELECT id FROM stores WHERE removed_at IS NULL)""",
            (token, now + 180, sid, now, now),
        ).rowcount:
            return
    try:
        s = shared.store(sid)
        try:
            _reconcile(s, now)
        except Exception as exc:
            shared.event("每日折扣回查等待重试", shared.short_error(exc), sid, level="warning")
        seen_cursors = set()
        while True:
            now = int(clock())
            current = datetime.fromtimestamp(now, CN)
            day = current.date().isoformat()
            with database() as c:
                if not c.execute(
                    "UPDATE discount_rules SET lease_until=? WHERE store_id=? AND lease=?",
                    (now + 180, sid, token),
                ).rowcount:
                    return
                conf = c.execute("SELECT * FROM discount_rules WHERE store_id=?", (sid,)).fetchone()
                manual = (conf["manual_day"] or "") == day
                if not conf["enabled"] or (
                    not manual and (conf["first_day"] > day or current.strftime("%H:%M") < conf["run_time"])
                ):
                    return
                _writable(s)
                created = c.execute(
                    "INSERT OR IGNORE INTO discount_runs(store_id,day,prefixes) VALUES(?,?,?)",
                    (sid, day, conf["prefixes"]),
                ).rowcount
                if created:
                    c.execute(
                        """UPDATE discount_runs SET phase='已结束',detail='跨日后由新的每日批次重新扫描'
                                 WHERE store_id=? AND day<? AND phase IN ('扫描中','核价中')""",
                        (sid, day),
                    )
                    c.execute(
                        """UPDATE discount_items SET state='已跳过',detail='上个批次未提交，按当日规则重新扫描'
                                 WHERE store_id=? AND day<? AND state='待核价'""",
                        (sid, day),
                    )
                run = c.execute(
                    "SELECT * FROM discount_runs WHERE store_id=? AND day=?", (sid, day)
                ).fetchone()
            if run["phase"] == "完成":
                return
            if run["phase"] == "扫描中":
                if run["cursor"] in seen_cursors:
                    raise ValueError("WB 在本次扫描返回重复游标，已暂停此批次。")
                seen_cursors.add(run["cursor"])
                _scan_page(s, run, now)
            else:
                s = shared.store(sid)
                _writable(s)
                if _send_batch(s, day, clock, token):
                    continue
                with database() as c:
                    if not c.execute(
                        "SELECT enabled FROM discount_rules WHERE store_id=?", (sid,)
                    ).fetchone()[0]:
                        return
                    c.execute(
                        "UPDATE discount_runs SET phase='完成',detail='' WHERE store_id=? AND day=?",
                        (sid, day),
                    )
                    c.execute(
                        "UPDATE discount_rules SET manual_day='' WHERE store_id=? AND manual_day=?",
                        (sid, day),
                    )
                    final = c.execute(
                        "SELECT scanned,matched,submitted FROM discount_runs WHERE store_id=? AND day=?",
                        (sid, day),
                    ).fetchone()
                shared.event(
                    "完成每日 49% 前缀折扣",
                    "已扫描 %s 张在售商品卡，匹配 %s 张，提交调价 %s 张"
                    % (final["scanned"], final["matched"], final["submitted"]),
                    sid,
                )
                return
    except Exception as exc:
        note = shared.short_error(exc)
        with database() as c:
            c.execute(
                "UPDATE discount_rules SET retry_at=? WHERE store_id=? AND lease=?",
                (int(clock()) + max(300, getattr(exc, "retry_after", 0) or 0), sid, token),
            )
            c.execute(
                "UPDATE discount_runs SET detail=? WHERE store_id=? AND day=?",
                (note, sid, datetime.fromtimestamp(clock(), CN).date().isoformat()),
            )
        shared.event("每日折扣等待重试", note, sid, level="warning")
    finally:
        with database() as c:
            c.execute(
                "UPDATE discount_rules SET lease='',lease_until=0 WHERE store_id=? AND lease=?",
                (sid, token),
            )


def tick():
    now = int(time.time())
    local = datetime.fromtimestamp(now, CN)
    day = local.date().isoformat()
    with database() as c:
        ids = [
            r[0]
            for r in c.execute(
                """SELECT r.store_id FROM discount_rules r JOIN stores s ON s.id=r.store_id
              WHERE s.removed_at IS NULL AND r.lease_until<=? AND r.retry_at<=?
              AND ((r.enabled=1 AND ((r.first_day<=? AND r.run_time<=?) OR r.manual_day=?) AND NOT EXISTS
                (SELECT 1 FROM discount_runs d WHERE d.store_id=r.store_id AND d.day=? AND d.phase='完成'))
                OR EXISTS (SELECT 1 FROM discount_items i WHERE i.store_id=r.store_id
                AND i.state IN ('已受理','待人工核对','提交中','价格审查中','审查需核对','审查已结束') AND i.next_at<=?))""",
                (now, now, day, local.strftime("%H:%M"), day, day, now),
            )
        ]

    def work(sid):
        try:
            process_store(sid)
        finally:
            with _guard:
                _active.discard(sid)

    with _guard:
        for sid in ids:
            if sid not in _active:
                _active.add(sid)
                _workers.submit(work, sid)
