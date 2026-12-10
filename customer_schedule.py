"""Per-store template rules and a durable receipt for each outbound WB reply."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime

import shared
import wb_ops


KINDS = ("question", "feedback")
LABELS = {"question": "买家提问", "feedback": "商品评价"}
PAGE = 100
_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="wb-customer")
_lock = threading.Lock()
_active = set()

# A blank keyword list is a deliberate catch-all only for the stars selected on that rule.
STARTERS = {
    "question": [
        (
            "配送时间",
            "Здравствуйте! Расчётный срок доставки для вашего адреса указан при оформлении заказа на Wildberries.",
            ["достав", "когда прид", "когда получ"],
            [],
        ),
        (
            "颜色与尺码",
            "Здравствуйте! Доступные цвета и размеры можно посмотреть в карточке товара. Уточните, пожалуйста, какой вариант вас интересует.",
            ["размер", "цвет"],
            [],
        ),
        (
            "型号确认",
            "Здравствуйте! Подскажите, пожалуйста, точную модель устройства, для которого вы подбираете товар.",
            ["совместим", "модель устройства"],
            [],
        ),
    ],
    "feedback": [
        ("五星感谢", "Спасибо за высокую оценку! Нам приятно, что вы выбрали наш товар.", [], [5]),
        (
            "四星感谢",
            "Спасибо за отзыв! Если у вас есть пожелания к товару, будем рады о них узнать.",
            [],
            [4],
        ),
        (
            "一至三星反馈",
            "Спасибо за обратную связь. Нам жаль, что покупка не полностью оправдала ваши ожидания. Ваши замечания важны для нас.",
            [],
            [1, 2, 3],
        ),
    ],
}


def init():
    with closing(shared.db()) as c, c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS customer_settings (
                store_id TEXT REFERENCES stores(id) ON DELETE CASCADE, kind TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0, minutes INTEGER NOT NULL DEFAULT 30,
                revision INTEGER NOT NULL DEFAULT 1, next_at INTEGER NOT NULL DEFAULT 0,
                last_at INTEGER, last_result TEXT DEFAULT '', include_existing INTEGER NOT NULL DEFAULT 0,
                since REAL NOT NULL DEFAULT 0, PRIMARY KEY(store_id,kind));
            CREATE TABLE IF NOT EXISTS customer_rules (
                store_id TEXT NOT NULL, kind TEXT NOT NULL, position INTEGER NOT NULL,
                template_id INTEGER REFERENCES reply_templates(id) ON DELETE SET NULL,
                keywords TEXT NOT NULL, stars TEXT NOT NULL, PRIMARY KEY(store_id,kind,position),
                FOREIGN KEY(store_id,kind) REFERENCES customer_settings(store_id,kind) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS customer_receipts (
                store_id TEXT REFERENCES stores(id) ON DELETE CASCADE, kind TEXT NOT NULL, message_id TEXT NOT NULL,
                sent_text TEXT NOT NULL, source TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
                updated INTEGER NOT NULL, PRIMARY KEY(store_id,kind,message_id));
            CREATE INDEX IF NOT EXISTS customer_receipts_updated ON customer_receipts(store_id,kind,updated);
        """
        )
        c.execute(
            """UPDATE customer_receipts SET state='review',detail='发送过程中服务重启，请核对 WB 回复'
                     WHERE state='sending'"""
        )
        columns = {r["name"] for r in c.execute("PRAGMA table_info(customer_settings)")}
        if "include_existing" not in columns:
            c.execute("ALTER TABLE customer_settings ADD include_existing INTEGER NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE customer_settings ADD since REAL NOT NULL DEFAULT 0")
            c.execute("UPDATE customer_settings SET since=? WHERE enabled=1", (time.time(),))
    for store in shared.stores():
        seed(store["id"])


def seed(sid):
    """Each store gets editable starters once. Later edits and deletions survive restarts."""
    with closing(shared.db()) as c, c:
        if c.execute("SELECT 1 FROM customer_settings WHERE store_id=? LIMIT 1", (sid,)).fetchone():
            return
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL", (sid,)).fetchone():
            return
        for kind, examples in STARTERS.items():
            if not c.execute(
                "INSERT OR IGNORE INTO customer_settings(store_id,kind) VALUES(?,?)", (sid, kind)
            ).rowcount:
                continue
            for order, (name, body, keywords, stars) in enumerate(examples):
                c.execute(
                    "INSERT OR IGNORE INTO reply_templates(store_id,kind,name,text) VALUES(?,?,?,?)",
                    (sid, kind, name, body),
                )
                template = c.execute(
                    "SELECT id FROM reply_templates WHERE store_id=? AND kind=? AND name=?",
                    (sid, kind, name),
                ).fetchone()
                c.execute(
                    "INSERT INTO customer_rules VALUES(?,?,?,?,?,?)",
                    (sid, kind, order, template[0], json.dumps(keywords), json.dumps(stars)),
                )


def _kind(kind):
    if kind not in KINDS:
        raise ValueError("请选择评价或提问。")
    return kind


def _can_send(store):
    return (
        not store["readonly"]
        and store["expires"] > time.time()
        and (store["sandbox"] or store["scopes"] & (1 << shared.CATEGORIES["feedback"]))
    )


def _rules(c, sid, kind):
    rows = c.execute(
        """SELECT r.template_id,r.keywords,r.stars,t.name,t.text
                        FROM customer_rules r LEFT JOIN reply_templates t
                        ON t.id=r.template_id AND t.store_id=r.store_id AND t.kind=r.kind
                        WHERE r.store_id=? AND r.kind=? ORDER BY r.position""",
        (sid, kind),
    )
    return [
        {
            "templateId": row["template_id"],
            "name": row["name"],
            "text": row["text"],
            "keywords": json.loads(row["keywords"]),
            "stars": json.loads(row["stars"]),
        }
        for row in rows
    ]


def config(store):
    sid = store["id"]
    seed(sid)
    result = {"canSend": bool(_can_send(store)), "types": {}}
    with closing(shared.db()) as c:
        for row in c.execute("SELECT * FROM customer_settings WHERE store_id=?", (sid,)):
            kind = row["kind"]
            receipts = c.execute(
                """SELECT message_id,state,detail,source,updated FROM customer_receipts
                                    WHERE store_id=? AND kind=? ORDER BY updated DESC,rowid DESC LIMIT 30""",
                (sid, kind),
            )
            unresolved = c.execute(
                """SELECT message_id,state,detail,source,updated FROM customer_receipts
                                       WHERE store_id=? AND kind=? AND state IN ('pending','review','sending')
                                       ORDER BY updated DESC,rowid DESC""",
                (sid, kind),
            )
            data = dict(row)
            data.update(
                rules=_rules(c, sid, kind),
                receipts=[dict(r) for r in receipts],
                unresolved=[dict(r) for r in unresolved],
            )
            result["types"][kind] = data
    return result


def _integer(value, label, low, high):
    if isinstance(value, bool) or not str(value).isdigit() or not low <= int(value) <= high:
        raise ValueError("{}须在 {} 到 {} 之间。".format(label, low, high))
    return int(value)


def save(store, values):
    sid, kind = store["id"], _kind(values["kind"])
    revision = _integer(values.get("revision"), "设置版本", 1, 2**31 - 1)
    if values.get("pauseOnly") is True:
        with closing(shared.db()) as c, c:
            paused = c.execute(
                """UPDATE customer_settings SET enabled=0,revision=revision+1
                                  WHERE store_id=? AND kind=? AND revision=? AND store_id IN
                                  (SELECT id FROM stores WHERE removed_at IS NULL AND connection_version=?)""",
                (sid, kind, revision, store.get("connection_version", 1)),
            )
            if not paused.rowcount:
                raise ValueError("设置已更新，请刷新后重试。")
        shared.event("暂停客服巡视", LABELS[kind], sid)
        return config(store)
    minutes = _integer(values.get("minutes"), "巡视间隔（分钟）", 1, 1440)
    enabled, rules = values.get("enabled"), values.get("rules")
    include_existing = values.get("includeExisting", False)
    if (
        type(enabled) is not bool
        or type(include_existing) is not bool
        or not isinstance(rules, list)
        or len(rules) > 100
    ):
        raise ValueError("请检查巡视开关和规则列表，每类最多 100 条。")
    if enabled and (not _can_send(store) or not rules):
        raise ValueError("启用巡视需要有效的客户沟通写权限和至少一条规则。")
    seed(sid)
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        updated = c.execute(
            """UPDATE customer_settings SET since=CASE
                            WHEN ? THEN 0 WHEN ? AND (enabled=0 OR include_existing=1) THEN ? ELSE since END,
                            enabled=?,minutes=?,revision=revision+1,next_at=?,include_existing=?
                            WHERE store_id=? AND kind=? AND revision=? AND store_id IN
                            (SELECT id FROM stores WHERE removed_at IS NULL AND connection_version=?)""",
            (
                include_existing,
                enabled,
                time.time(),
                enabled,
                minutes,
                int(time.time()),
                include_existing,
                sid,
                kind,
                revision,
                store.get("connection_version", 1),
            ),
        )
        if not updated.rowcount:
            raise ValueError("设置已更新，请刷新页面再保存。")
        c.execute("DELETE FROM customer_rules WHERE store_id=? AND kind=?", (sid, kind))
        for order, rule in enumerate(rules):
            tid = _integer(rule.get("templateId"), "模板编号", 1, 2**63 - 1)
            if not c.execute(
                "SELECT 1 FROM reply_templates WHERE store_id=? AND kind=? AND id=?", (sid, kind, tid)
            ).fetchone():
                raise ValueError("规则须使用本店同类型的有效模板。")
            words, stars = rule.get("keywords", []), rule.get("stars", [])
            if (
                not isinstance(words, list)
                or len(words) > 50
                or any(not isinstance(w, str) or not 1 <= len(w.strip()) <= 80 for w in words)
            ):
                raise ValueError("每条规则最多填写 50 个关键词，每个 1 至 80 字。")
            if not isinstance(stars, list) or (kind == "question" and stars):
                raise ValueError("提问规则只适用关键词。")
            stars = sorted({_integer(n, "评价星级", 1, 5) for n in stars})
            if kind == "feedback" and not stars:
                raise ValueError("请选择至少一个评价星级。")
            if kind == "question" and not words and order != len(rules) - 1:
                raise ValueError("不限制关键词的提问规则须排在最后。")
            c.execute(
                "INSERT INTO customer_rules VALUES(?,?,?,?,?,?)",
                (sid, kind, order, tid, json.dumps([w.strip() for w in words]), json.dumps(stars)),
            )
    shared.event(
        "保存客服巡视",
        "{} · {} · 每 {} 分钟".format(LABELS[kind], "启用" if enabled else "暂停", minutes),
        sid,
    )
    return config(store)


def match(item, rules):
    text = "\n".join(str(item.get(k) or "") for k in ("text", "pros", "cons")).casefold()
    for rule in rules:
        if rule["stars"] and item.get("rating") not in rule["stars"]:
            continue
        if not rule["keywords"] or any(w.casefold() in text for w in rule["keywords"]):
            return rule
    return None


def _still_enabled(sid, kind, revision):
    with closing(shared.db()) as c:
        return bool(
            c.execute(
                """SELECT 1 FROM customer_settings q JOIN stores s ON s.id=q.store_id
                                 WHERE q.store_id=? AND q.kind=? AND q.enabled=1 AND q.revision=?
                                 AND s.removed_at IS NULL AND s.readonly=0 AND s.expires>? AND (s.sandbox=1 OR s.scopes & ?)""",
                (sid, kind, revision, int(time.time()), 1 << shared.CATEGORIES["feedback"]),
            ).fetchone()
        )


def _snapshot(store, kind, rules, since, revision):
    # Read a frozen upper time bound and finish collecting IDs before replies shrink the WB list.
    cutoff = int(time.time())
    seen, matched = set(), []
    skip, window_seen = 0, set()
    while True:
        if not _still_enabled(store["id"], kind, revision):
            return len(seen), []
        rows = wb_ops.messages(store, kind, False, PAGE, skip, date_to=cutoff, date_from=since or None)[
            "items"
        ]
        new_window_ids = {str(r["id"]) for r in rows} - window_seen
        if rows and not new_window_ids:
            raise ValueError("WB 分页未前进，本轮保留已读消息供下次核对。")
        window_seen.update(new_window_ids)
        for row in rows:
            mid = str(row["id"])
            if mid in seen:
                continue
            seen.add(mid)
            if since and (
                not row["date"]
                or datetime.fromisoformat(row["date"].replace("Z", "+00:00")).timestamp() < since
            ):
                continue
            rule = match(row, rules)
            if not row["answer"] and rule and rule["text"]:
                matched.append((mid, rule))
        if len(rows) < PAGE:
            return len(seen), matched
        skip += len(rows)
        if skip >= 10000:
            # Questions limit skip + take to 10k. Reopen at the inclusive last second.
            stamp = int(datetime.fromisoformat(rows[-1]["date"].replace("Z", "+00:00")).timestamp())
            if stamp >= cutoff:
                raise ValueError("WB 在同一秒返回过多消息，无法继续按时间分页。")
            cutoff, skip, window_seen = stamp, 0, set()


def preview(store, kind):
    kind = _kind(kind)
    seed(store["id"])
    with closing(shared.db()) as c:
        rules = _rules(c, store["id"], kind)
    rows = wb_ops.messages(store, kind, False, PAGE)["items"]
    matches = []
    for row in rows:
        rule = match(row, rules)
        if not row["answer"] and rule and rule["text"]:
            matches.append(
                {
                    "id": row["id"],
                    "text": row["text"] or row["pros"] or row["cons"],
                    "rating": row["rating"],
                    "template": rule["name"],
                    "reply": rule["text"],
                }
            )
    return {"inspected": len(rows), "matches": matches}


class Held(ValueError):
    """The message already has a receipt or its configuration has changed."""


def _finish(key, status, detail, body, source, only_if_new=False):
    with closing(shared.db()) as c, c:
        conflict = (
            "NOTHING"
            if only_if_new
            else "UPDATE SET state=excluded.state,detail=excluded.detail,updated=excluded.updated"
        )
        c.execute(
            """INSERT INTO customer_receipts(store_id,kind,message_id,sent_text,source,state,detail,updated)
                     VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(store_id,kind,message_id) DO """
            + conflict,
            (*key, body, source, status, shared.short_error(detail), int(time.time())),
        )


def _deliver(store, kind, mid, text, source, revision=None, tid=None):
    key = (store["id"], kind, str(mid))
    claimed = accepted = False

    def accepted_by_wb():
        nonlocal accepted
        accepted = True

    def claim():
        nonlocal claimed
        with closing(shared.db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute(
                "SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL AND readonly=0 AND expires>? AND (sandbox=1 OR scopes & ?)",
                (key[0], int(time.time()), 1 << shared.CATEGORIES["feedback"]),
            ).fetchone():
                raise Held("店铺权限已变更，请重新核对。")
            if revision is not None:
                ready = c.execute(
                    """SELECT 1 FROM customer_settings s JOIN reply_templates t
                                     ON t.store_id=s.store_id AND t.kind=s.kind
                                     WHERE s.store_id=? AND s.kind=? AND s.enabled=1 AND s.revision=?
                                     AND t.id=? AND t.text=?""",
                    (*key[:2], revision, tid, text),
                ).fetchone()
                if not ready:
                    raise Held("巡视配置、店铺权限或模板已变更。")
            reserved = c.execute(
                "INSERT OR IGNORE INTO customer_receipts VALUES(?,?,?,?,?,?,?,?)",
                (*key, text, source, "sending", "正在提交 WB", int(time.time())),
            )
            if not reserved.rowcount:
                raise Held("这条消息已有发送记录，请先核对 WB 回复。")
        claimed = True

    with closing(shared.db()) as c:
        existing = c.execute(
            "SELECT state,detail,sent_text FROM customer_receipts WHERE store_id=? AND kind=? AND message_id=?",
            key,
        ).fetchone()
    if existing:
        if revision is None and existing["state"] == "applied" and existing["sent_text"] == text:
            return {"status": "applied", "detail": "已核对相同的回复"}
        raise Held("这条消息已有发送记录：" + existing["detail"])
    try:
        result = wb_ops.reply(store, kind, mid, text, before_send=claim, on_accepted=accepted_by_wb)
    except wb_ops.AlreadyAnswered as exc:
        _finish(key, "other", str(exc), text, source, only_if_new=True)
        raise Held(str(exc)) from None
    except Exception as exc:
        if (
            claimed
            and not accepted
            and isinstance(exc, shared.WBError)
            and exc.status in (400, 401, 403, 404, 429)
        ):
            with closing(shared.db()) as c, c:
                c.execute(
                    "DELETE FROM customer_receipts WHERE store_id=? AND kind=? AND message_id=? AND state='sending'",
                    key,
                )
        elif claimed:
            _finish(key, "review", "提交结果待核对：" + shared.short_error(exc), text, source)
        raise
    state = "applied" if result["status"] == "applied" else "pending"
    _finish(key, state, result["detail"], text, source, only_if_new=not claimed)
    return result


def manual_reply(store, kind, mid, text):
    if not _can_send(store):
        raise ValueError("店铺缺少有效的客户沟通写权限。")
    return _deliver(store, _kind(kind), mid, text.strip(), "手动回复")


def verify(store, kind, mid):
    key = (store["id"], _kind(kind), str(mid))
    with closing(shared.db()) as c:
        r = c.execute(
            "SELECT * FROM customer_receipts WHERE store_id=? AND kind=? AND message_id=?", key
        ).fetchone()
    if not r or r["state"] == "sending":
        raise ValueError("没有可核对的发送记录，或这条回复仍在提交中。")
    answer = wb_ops.message_answer(store, kind, mid)
    if not answer:
        with closing(shared.db()) as c, c:
            c.execute(
                "UPDATE customer_receipts SET updated=? WHERE store_id=? AND kind=? AND message_id=?",
                (int(time.time()), *key),
            )
        return {"detail": "WB 尚未读到回复。请在卖家后台核对审核状态，工作台会保留发送记录。"}
    state, detail = (
        ("applied", "已核对相同的 WB 回复")
        if answer == r["sent_text"]
        else ("other", "已在 WB 读到其他回复")
    )
    _finish(key, state, detail, r["sent_text"], r["source"])
    return {"detail": detail}


def scan(store, kind, revision):
    sid = store["id"]
    if not _can_send(store):
        raise ValueError("店铺令牌已过期、只读或缺少客户沟通权限。")
    with closing(shared.db()) as c:
        setting = c.execute(
            "SELECT enabled,revision,since FROM customer_settings WHERE store_id=? AND kind=?", (sid, kind)
        ).fetchone()
        if not setting or not setting["enabled"] or setting["revision"] != revision:
            return "巡视设置已变更"
        rules = _rules(c, sid, kind)
        pending = [
            r[0]
            for r in c.execute(
                """SELECT message_id FROM customer_receipts WHERE store_id=? AND kind=?
                                            AND state='pending' ORDER BY updated,rowid LIMIT 10""",
                (sid, kind),
            )
        ]
    for mid in pending:
        if not _still_enabled(sid, kind, revision):
            return "巡视设置已变更"
        try:
            verify(store, kind, mid)
        except ValueError as exc:
            if isinstance(exc, shared.WBError) and exc.status != 404:
                raise
            with closing(shared.db()) as c, c:
                c.execute(
                    """UPDATE customer_receipts SET state='review',detail=?,updated=?
                             WHERE store_id=? AND kind=? AND message_id=? AND state='pending'""",
                    ("WB 回查待人工核对：" + shared.short_error(exc), int(time.time()), sid, kind, mid),
                )
    read, targets = _snapshot(store, kind, rules, setting["since"], revision)
    sent, held, errors = 0, 0, 0
    for mid, rule in targets:
        if not _still_enabled(sid, kind, revision):
            break
        try:
            _deliver(store, kind, mid, rule["text"], rule["name"], revision, rule["templateId"])
            sent += 1
        except Held:
            held += 1
        except Exception as exc:
            errors += 1
            shared.event(
                "客服回复待核查",
                "{} · {} · {}".format(LABELS[kind], mid, shared.short_error(exc)),
                sid,
                "warning",
            )
            if isinstance(exc, shared.WBError):
                raise
    return "读取 {} 条，匹配 {} 条，已处理 {} 条，已记录或设置变更 {} 条，异常 {} 条".format(
        read, len(targets), sent, held, errors
    )


def _scheduled(sid, kind, revision):
    try:
        try:
            detail = scan(shared.store(sid), kind, revision)
            level = "info"
        except Exception as exc:
            detail, level = shared.short_error(exc), "error"
            if isinstance(exc, shared.WBError) and exc.retry_after:
                with closing(shared.db()) as c, c:
                    c.execute(
                        "UPDATE customer_settings SET next_at=MAX(next_at,?) WHERE store_id=? AND kind=?",
                        (int(time.time()) + exc.retry_after, sid, kind),
                    )
        with closing(shared.db()) as c, c:
            c.execute(
                "UPDATE customer_settings SET last_at=?,last_result=? WHERE store_id=? AND kind=?",
                (int(time.time()), detail, sid, kind),
            )
        shared.event("定时巡视" + LABELS[kind], detail, sid, level)
    finally:
        with _lock:
            _active.discard((sid, kind))


def tick():
    now = int(time.time())
    with _lock, closing(shared.db()) as c, c:
        due = list(
            c.execute(
                """SELECT q.* FROM customer_settings q JOIN stores s ON s.id=q.store_id
                   WHERE s.removed_at IS NULL AND q.enabled=1 AND q.next_at<=? ORDER BY q.next_at""", (now,)
            )
        )
        for row in due:
            key = (row["store_id"], row["kind"])
            if key in _active:
                continue
            changed = c.execute(
                """UPDATE customer_settings SET next_at=? WHERE store_id=? AND kind=?
                                  AND revision=? AND enabled=1 AND next_at<=?""",
                (now + 60 * row["minutes"], *key, row["revision"], now),
            )
            if changed.rowcount:
                _active.add(key)
                _workers.submit(_scheduled, *key, row["revision"])
