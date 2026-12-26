"""Reconcile seller price uploads against WB receipts and observed live prices."""

from contextlib import closing
from threading import Lock, Thread
import time
import uuid

import catalog_cache as cache
import price_review
import shared
import wb_ops


GUIDE = "请到 WB 卖家后台「价格与折扣 → 价格隔离」（Цены и скидки → Карантин），按 WB 商品编号核对并选择应用新价或保留原价。"
OPEN = ("sending", "pending", "visible", "quarantine")
_worker = Lock()


class ExistingPrice(ValueError):
    def __init__(self, ref, nm, jid):
        self.ref = ref
        self.nm = nm
        self.jid = jid


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_price_batches(
            ref TEXT NOT NULL, part INTEGER NOT NULL, store_id TEXT NOT NULL, owner INTEGER, job_id INTEGER,
            version INTEGER NOT NULL,
            created INTEGER NOT NULL, skipped INTEGER NOT NULL, task INTEGER, due INTEGER NOT NULL,
            PRIMARY KEY(ref,part));
        CREATE INDEX IF NOT EXISTS catalog_price_due ON catalog_price_batches(due,store_id);
        CREATE TABLE IF NOT EXISTS catalog_price_links(job_id INTEGER PRIMARY KEY,ref TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS catalog_price_duplicates(ref TEXT NOT NULL,part INTEGER NOT NULL,
            PRIMARY KEY(ref,part), FOREIGN KEY(ref,part) REFERENCES catalog_price_batches(ref,part) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS catalog_price_targets(
            ref TEXT NOT NULL, part INTEGER NOT NULL, store_id TEXT NOT NULL, nm INTEGER NOT NULL,
            price INTEGER, discount INTEGER, currency TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(ref,nm), FOREIGN KEY(ref,part) REFERENCES catalog_price_batches(ref,part) ON DELETE CASCADE);
        CREATE INDEX IF NOT EXISTS catalog_price_product ON catalog_price_targets(store_id,nm);
    """)
    if "version" not in {r[1] for r in db.execute("PRAGMA table_info(catalog_price_batches)")}:
        db.execute("ALTER TABLE catalog_price_batches ADD COLUMN version INTEGER NOT NULL DEFAULT 0")


def begin(store, payload, currencies, skipped, job_id):
    import catalog_queue
    ref = uuid.uuid4().hex
    now = int(time.time())
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            """SELECT 1 FROM stores WHERE id=? AND owner_agent_id IS ? AND
                        connection_version=? AND removed_at IS NULL""",
            (store["id"], store.get("owner_agent_id"), store["connection_version"]),
        ).fetchone()
        if not changed:
            raise ValueError("店铺接入已变更，请重新选择店铺。")
        requested = {r["nmID"]: r for r in payload}
        duplicates = {}
        for offset in range(0, len(payload), 500):
            subset = payload[offset : offset + 500]
            marks = ",".join("?" for _ in subset)
            existing = db.execute(
                f"""SELECT t.nm,t.price,t.discount,t.state,b.ref,b.job_id,b.created FROM catalog_price_targets t JOIN catalog_price_batches b USING(ref,part)
                WHERE t.store_id=? AND b.version=? AND b.owner IS ? AND t.nm IN ({marks})
                AND t.state IN ('queued','sending','pending','visible','quarantine') ORDER BY b.rowid DESC""",
                (
                    store["id"],
                    store["connection_version"],
                    store.get("owner_agent_id"),
                    *(r["nmID"] for r in subset),
                ),
            )
            for old in existing:
                target = requested[old["nm"]]
                if (old["price"], old["discount"]) == (target.get("price"), target.get("discount")):
                    duplicates.setdefault(old["nm"], old)
                elif old["state"] != "quarantine" and now - old["created"] < 900:
                    raise ValueError(f"WB {old['nm']} 的前一调价仍在处理，请稍后核对现价再修改。")
        if duplicates:
            prior = next(iter(duplicates.values()))
            if len(duplicates) != len(payload):
                raise ValueError(f"本次未重复提交，WB {prior['nm']} 等商品已有相同目标，请只勾选其余商品。")
            same = len({r["ref"] for r in duplicates.values()}) == 1
            count = db.execute(
                "SELECT COUNT(*) FROM catalog_price_targets WHERE ref=?", (prior["ref"],)
            ).fetchone()[0]
            raise ExistingPrice(
                prior["ref"] if same and count == len(payload) else None, prior["nm"], prior["job_id"]
            )
        for offset in range(0, len(payload), 500):
            part = offset // 500
            subset = payload[offset : offset + 500]
            db.execute(
                """INSERT INTO catalog_price_batches(ref,part,store_id,owner,job_id,version,created,skipped,due)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    ref,
                    part,
                    store["id"],
                    store.get("owner_agent_id"),
                    job_id,
                    store["connection_version"],
                    now,
                    skipped,
                    now + 300,
                ),
            )
            db.executemany(
                """INSERT INTO catalog_price_targets VALUES(?,?,?,?,?,?,?,'queued','尚未提交')""",
                [
                    (
                        ref,
                        part,
                        store["id"],
                        r["nmID"],
                        r.get("price"),
                        r.get("discount"),
                        currencies.get(r["nmID"], ""),
                    )
                    for r in subset
                ],
            )
        catalog_queue.attach(db, ref, requested)
    return ref


def result(db, ref):
    counts = dict.fromkeys(("applied", "pending", "quarantine", "failed", "unverified"), 0)
    for row in db.execute(
        "SELECT state,COUNT(*) FROM catalog_price_targets WHERE ref=? GROUP BY state", (ref,)
    ):
        key = row[0] if row[0] in counts else "pending"
        counts[key] += row[1]
    batches = db.execute(
        "SELECT skipped,task FROM catalog_price_batches WHERE ref=? ORDER BY part", (ref,)
    ).fetchall()
    if not batches:
        raise ValueError("未找到调价核实记录。")
    total = sum(counts.values())
    applied, quarantine, failed = (counts[k] for k in ("applied", "quarantine", "failed"))
    if applied == total:
        state = "完成"
    elif failed == total:
        state = "失败"
    elif applied:
        state = "部分完成"
    elif quarantine:
        state = "价格隔离"
    elif counts["unverified"] and not counts["pending"]:
        state = "待复核"
    else:
        state = "待核实"
    detail = "调价 {} 件：已核实生效 {} 件，待同步 {} 件，价格隔离 {} 件，失败 {} 件，未核实 {} 件。".format(
        total, applied, counts["pending"], quarantine, failed, counts["unverified"]
    )
    samples = db.execute(
        """SELECT nm,reason FROM catalog_price_targets WHERE ref=? AND state<>'applied'
                       AND reason<>'' ORDER BY (state='quarantine') DESC,nm LIMIT 3""",
        (ref,),
    ).fetchall()
    if samples:
        detail += " " + "；".join(f"WB {r['nm']} {r['reason']}" for r in samples)
    if quarantine:
        detail += " " + GUIDE
    accepted = db.execute(
        """SELECT count(*) FROM catalog_price_targets t JOIN catalog_price_batches b USING(ref,part)
                          WHERE t.ref=? AND b.task IS NOT NULL""",
        (ref,),
    ).fetchone()[0]
    return {
        "jobState": state,
        "detail": detail,
        "priceRef": ref,
        "counts": counts,
        "submitted": accepted,
        "skipped": batches[0]["skipped"],
        "tasks": [r["task"] for r in batches if r["task"]],
    }


def bind_job(db, ref, jid):
    # A store-wide action may find an existing manual upload. Do not transfer
    # the per-item ownership of a coalesced upload to that later job.
    if db.execute("SELECT 1 FROM catalog_queue WHERE ref=? LIMIT 1",(ref,)).fetchone():
        return {"jobState":"已跳过","detail":"相同目标已有合批任务，已跳过重复提交。"}
    db.execute(
        "UPDATE catalog_price_batches SET job_id=? WHERE ref=? AND (job_id IS NULL OR job_id=?)",
        (jid, ref, jid),
    )
    db.execute("INSERT OR IGNORE INTO catalog_price_links(job_id,ref) VALUES(?,?)", (jid, ref))
    return result(db, ref)


def _update_job(db, ref):
    row = db.execute("SELECT job_id FROM catalog_price_batches WHERE ref=? LIMIT 1", (ref,)).fetchone()
    if row and row[0]:
        status = result(db, ref)
        ongoing = status["counts"]["pending"] or status["counts"]["quarantine"]
        db.execute(
            """UPDATE jobs SET state=?,detail=?,finished=? WHERE (id=? OR id IN
                (SELECT job_id FROM catalog_price_links WHERE ref=?)) AND state<>'进行中'""",
            (status["jobState"], status["detail"], None if ongoing else int(time.time()), row[0], ref),
        )


def change(ref, part, old, state, reason, due):
    with closing(shared.db()) as db, db:
        db.execute(
            "UPDATE catalog_price_targets SET state=?,reason=? WHERE ref=? AND part=? AND state=?",
            (state, reason[:220], ref, part, old),
        )
        db.execute("UPDATE catalog_price_batches SET due=? WHERE ref=? AND part=?", (due, ref, part))


def accepted(ref, part, task, actor, expected, new_upload):
    now = int(time.time())
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        batch = db.execute(
            "SELECT * FROM catalog_price_batches WHERE ref=? AND part=?", (ref, part)
        ).fetchone()
        older = db.execute(
            """SELECT DISTINCT t.ref FROM catalog_price_targets t JOIN catalog_price_batches b USING(ref,part)
                 WHERE t.store_id=? AND b.owner IS ? AND b.version=? AND t.ref<>?
                   AND (t.state='quarantine' OR (b.created<=? AND t.state IN ('sending','pending','visible')))
                   AND t.nm IN (SELECT nm FROM catalog_price_targets WHERE ref=? AND part=?)""",
            (batch["store_id"], batch["owner"], batch["version"], ref, now - 900, ref, part),
        ).fetchall()
        for (old,) in older:
            db.execute(
                """UPDATE catalog_price_targets SET state='unverified',reason='已提交新的价格目标，原变更未核实'
                    WHERE ref=? AND state IN ('quarantine','sending','pending','visible')
                      AND nm IN (SELECT nm FROM catalog_price_targets WHERE ref=? AND part=?)""",
                (old, ref, part),
            )
            _update_job(db, old)
        db.execute(
            "UPDATE catalog_price_batches SET task=?,due=? WHERE ref=? AND part=?",
            (task, now + 90, ref, part),
        )
        db.execute(
            """UPDATE catalog_price_targets SET state='pending',reason='WB 已接收，等待处理回执'
                      WHERE ref=? AND part=? AND state='sending'""",
            (ref, part),
        )
        if new_upload:
            db.execute("UPDATE catalog_queue SET credit=1 WHERE ref=? AND kind='price'", (ref,))
        else:
            db.execute("INSERT OR IGNORE INTO catalog_price_duplicates VALUES(?,?)",(ref,part))
        if actor and new_upload:
            db.execute(
                """INSERT OR IGNORE INTO catalog_work_price_tasks
                       (at,agent_id,user_id,actor_name,store_id,store_name,task_id,expected,due)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                (*actor, task, expected, now + 90),
            )


def _goods_errors(store, task, wanted):
    found, seen = {}, set()
    offset = 0
    while True:
        reply = wb_ops._ok(
            wb_ops.wb(
                store,
                "prices",
                wb_ops._query("/api/v2/history/goods/task", uploadID=task, limit=1000, offset=offset),
                retry_rate=False,
            )
        )
        data = reply.get("data") if isinstance(reply,dict) else None
        if not isinstance(data,dict) or data.get("uploadID") != task:
            raise ValueError("WB 商品回执尚未对应本批任务。")
        rows = wb_ops._rows(data, "historyGoods")
        page = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("WB 商品价格回执格式异常。")
            nm = row.get("nmID")
            page.append((nm, row.get("sizeID")))
            if nm not in wanted:
                continue
            error = str(row.get("errorText") or "").strip()
            if price_review.is_quarantine(error):
                outcome = ("quarantine", "WB 商品回执确认价格隔离，当前仍按原价销售")
            elif error or row.get("status") == 3:
                outcome = ("failed", shared.short_error(error or "WB 拒绝此商品的调价")[:160])
            elif row.get("status") == 2:
                outcome = ("visible", "WB 已处理，等待现行售价与目标一致")
            else:
                continue
            if nm in found and found[nm] != outcome:
                outcome = ("pending", "同一商品的规格回执不同，等待完整核实")
            found[nm] = outcome
        if len(rows) < 1000:
            return found
        marker = tuple(page)
        if marker in seen:
            raise ValueError("WB 商品回执分页重复。")
        seen.add(marker)
        offset += len(rows)


def _save_states(ref, part, updates):
    import worklog
    with closing(shared.db()) as db, db:
        db.executemany(
            """UPDATE catalog_price_targets SET state=?,reason=? WHERE ref=? AND part=? AND nm=?
                        AND state IN ('sending','pending','visible','quarantine')
                        AND EXISTS(SELECT 1 FROM catalog_price_batches b JOIN stores s ON s.id=b.store_id
                                   AND s.owner_agent_id IS b.owner AND s.connection_version=b.version
                                   WHERE b.ref=catalog_price_targets.ref AND b.part=catalog_price_targets.part
                                   AND s.removed_at IS NULL)""",
            [(state, reason, ref, part, nm) for nm, (state, reason) in updates.items()],
        )
        if any(state=="applied" for state,_ in updates.values()) and db.execute(
                "SELECT job_id FROM catalog_price_batches WHERE ref=? AND part=? AND job_id IS NOT NULL",
                (ref,part)).fetchone():
            worklog.sync_price_work(db,ref)
        _update_job(db, ref)


def _receipt(store, batch, rows):
    import wb_catalog

    task = batch["task"]
    state, meta = wb_catalog._check_upload_task(store, task)
    if meta.get("uploadID") != task or state not in (3, 4, 5, 6):
        return
    wb_catalog._settle_price_work(store, task, meta)
    wanted = {r["nm"] for r in rows if r["state"] == "pending"}
    if state == 4:
        updates = dict.fromkeys(wanted, ("failed", "WB 已取消此调价任务"))
    elif state == 3 and meta.get("overAllGoodsNumber") == meta.get("successGoodsNumber") == len(rows):
        updates = dict.fromkeys(wanted, ("visible", "WB 已处理，等待现行售价与目标一致"))
    elif state in (5, 6) or type(meta.get("overAllGoodsNumber")) is int:
        updates = _goods_errors(store, task, wanted)
        if state == 6:
            updates = {nm: s for nm, s in updates.items() if s[0] in ("failed", "quarantine")}
            if wanted - updates.keys():
                # A WB all-errors receipt is terminal. Check quarantine before classifying
                # items for which the per-item detail is temporarily unavailable.
                missing = wanted - updates.keys()
                quarantined = price_review.quarantine(store, missing)
                for row in rows:
                    nm = row["nm"]
                    if nm in missing:
                        if _same_quarantine(row, quarantined.get(nm), {}):
                            updates[nm] = ("quarantine", "WB 已拒绝此批，目标价格在隔离清单内")
                        else:
                            updates[nm] = ("failed", "WB 确认全批调价失败")
    else:
        return
    _save_states(batch["ref"], batch["part"], updates)


def _matches(row, reading):
    return (
        reading
        and reading.get("allPricesRead")
        and reading.get("netConsistent")
        and reading.get("currency")
        and (not row["currency"] or reading["currency"] == row["currency"])
        and (row["price"] is None or reading["price"] == reading["maxPrice"] == row["price"])
        and (row["discount"] is None or reading["discount"] == row["discount"])
    )


def _same_quarantine(row, entry, reading):
    currency = row["currency"] or reading.get("currency")
    return (
        entry
        and not entry.get("ambiguous")
        and currency
        and entry.get("currencyIsoCode4217") == currency
        and (row["price"] is None or entry.get("newPrice") == row["price"])
        and (row["discount"] is None or entry.get("newDiscount") == row["discount"])
    )


def _observe(store, batch, rows):
    import wb_catalog

    checking = [r for r in rows if r["state"] in ("visible", "quarantine", "sending")]
    if not checking:
        return
    live = wb_catalog._price_map(store, [r["nm"] for r in checking])
    isolated = [r["nm"] for r in checking if r["state"] == "quarantine"]
    # A processed upload may be visible in quarantine before its per-item error history settles.
    probe = set(isolated)
    probe.update(r["nm"] for r in checking if r["state"] == "visible" and not _matches(r, live.get(r["nm"])))
    quarantine = price_review.quarantine(store, probe) if probe else {}
    updates = {}
    for row in checking:
        nm = row["nm"]
        entry = quarantine.get(nm)
        if _same_quarantine(row, entry, live.get(nm) or {}):
            updates[nm] = ("quarantine", "本次目标在 WB 价格隔离清单内，继续按原价销售")
            continue
        if _matches(row, live.get(nm)):
            updates[nm] = ("applied", "WB 现行售价已与本次目标一致")
        elif row["state"] == "quarantine" and entry:
            updates[nm] = ("visible", "WB 隔离清单的目标与本次不同，等待原目标的现价回读")
        elif row["state"] == "quarantine" and int(time.time()) - batch["created"] >= 300:
            updates[nm] = ("visible", "隔离清单已无此商品，现行售价尚未达到目标")
    _save_states(batch["ref"], batch["part"], updates)


def _targets(db, ref, part):
    return db.execute(
        "SELECT * FROM catalog_price_targets WHERE ref=? AND part=? ORDER BY nm", (ref, part)
    ).fetchall()


def _check_batch(store, ref, part):
    now = int(time.time())
    with closing(shared.db()) as db:
        batch = db.execute(
            "SELECT * FROM catalog_price_batches WHERE ref=? AND part=?", (ref, part)
        ).fetchone()
        if (
            not batch
            or store["id"] != batch["store_id"]
            or store.get("owner_agent_id") != batch["owner"]
            or store["connection_version"] != batch["version"]
        ):
            return
        rows = _targets(db, ref, part)
    if any(r["state"] == "queued" for r in rows):
        change(ref, part, "queued", "failed", "服务中断，此批尚未发送", 0)
        with closing(shared.db()) as db, db:
            _update_job(db, ref)
        return
    age = max(0, now - batch["created"])
    delay = 6 if age < 30 else 20 if age < 120 else 90
    try:
        if batch["task"] and any(r["state"] == "pending" for r in rows):
            _receipt(store, batch, rows)
        with closing(shared.db()) as db:
            rows = _targets(db, ref, part)
        _observe(store, batch, rows)
        if all(r["state"] not in OPEN or r["state"] == "quarantine" for r in rows):
            delay = 900
    except (ValueError, OSError) as exc:
        delay = max(15, int(getattr(exc, "retry_after", 0) or 0)) if age < 120 else 120
        if getattr(exc, "status", 0) == 429:
            delay = max(1, int(exc.retry_after or delay))
            cache.limited(store["id"], delay)
    with closing(shared.db()) as db, db:
        rows = _targets(db, ref, part)
        if now - batch["created"] > 32 * 86400:
            db.execute(
                """UPDATE catalog_price_targets SET state='unverified',reason='核验期已结束，未确认生效'
                          WHERE ref=? AND part=? AND state IN ('sending','pending','visible','quarantine')""",
                (ref, part),
            )
            rows = _targets(db, ref, part)
        due = int(time.time()) + delay if any(r["state"] in OPEN for r in rows) else 0
        db.execute("UPDATE catalog_price_batches SET due=? WHERE ref=? AND part=?", (due, ref, part))
        _update_job(db, ref)


def check_previous(store, requested):
    """A second, different manual price may arrive before our next scheduled read.
    Look up the preceding upload now, without skipping the normal conflict guard.
    """
    now = int(time.time())
    claims = set()
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        ids = list(requested)
        for start in range(0,len(ids),500):
            chunk = ids[start:start+500]
            candidates = db.execute("""SELECT t.nm,t.price,t.discount,b.ref,b.part FROM catalog_price_targets t
                JOIN catalog_price_batches b USING(ref,part) WHERE t.store_id=? AND b.owner IS ? AND b.version=?
                AND t.state IN ('pending','visible') AND b.task IS NOT NULL AND b.due BETWEEN 1 AND ?
                AND t.nm IN (""" + ",".join("?" for _ in chunk) + ")",
                (store["id"],store.get("owner_agent_id"),store["connection_version"],now+90,*chunk))
            for row in candidates:
                target = requested[row["nm"]]
                if (row["price"],row["discount"]) != (target.get("price"),target.get("discount")):
                    claims.add((row["ref"],row["part"]))
                if len(claims) > 2:
                    return
        db.executemany("UPDATE catalog_price_batches SET due=? WHERE ref=? AND part=?",
                       [(now+300,ref,part) for ref,part in claims])
    for ref,part in claims:
        _check_batch(store,ref,part)


def recheck(store, ref):
    with closing(shared.db()) as db:
        parts = db.execute(
            "SELECT part FROM catalog_price_batches WHERE ref=? AND store_id=? AND due>0", (ref, store["id"])
        ).fetchall()
    for (part,) in parts:
        _check_batch(store, ref, part)


def recent(store, ids):
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    with closing(shared.db()) as db:
        rows = db.execute(
            f"""SELECT t.nm,t.state,t.reason FROM catalog_price_targets t
                            JOIN catalog_price_batches b USING(ref,part)
                            WHERE t.store_id=? AND b.owner IS ? AND b.version=? AND t.nm IN ({marks})
                            ORDER BY b.created DESC,b.rowid DESC""",
            (store["id"], store.get("owner_agent_id"), store.get("connection_version", 1), *ids),
        )
        labels = {"applied": "已生效", "quarantine": "价格隔离", "failed": "失败", "unverified": "未核实"}
        latest = {}
        for r in rows:
            latest.setdefault(r["nm"], (labels.get(r["state"], "待核实"), r["reason"]))
        return latest


def active_targets(store):
    with closing(shared.db()) as db:
        rows = db.execute(
            """SELECT t.nm,t.price,t.discount,t.state FROM catalog_price_targets t
                        JOIN catalog_price_batches b USING(ref,part)
                        WHERE t.store_id=? AND b.owner IS ? AND b.version=?
                        AND t.state IN ('sending','pending','visible','quarantine','queued')
                        ORDER BY b.rowid""",
            (store["id"], store.get("owner_agent_id"), store["connection_version"]),
        )
        return {r["nm"]: r for r in rows}


def replaces(old, target):
    return old is not None and any(
        old[k] is not None and old[k] != target[k] for k in ("price", "discount") if k in target
    )


def cleanup():
    cutoff = int(time.time()) - cache.RETENTION
    with closing(shared.db()) as db, db:
        db.execute(
            """DELETE FROM catalog_price_batches WHERE ref IN
                   (SELECT ref FROM catalog_price_batches GROUP BY ref HAVING MAX(created)<=? AND MAX(due)=0)""",
            (cutoff,),
        )
        db.execute(
            "DELETE FROM catalog_price_links WHERE NOT EXISTS(SELECT 1 FROM catalog_price_batches b WHERE b.ref=catalog_price_links.ref)"
        )


def tick():
    if not _worker.acquire(False):
        return
    now = int(time.time())
    try:
        with closing(shared.db()) as db, db:
            if not db.execute("SELECT 1 FROM catalog_price_batches WHERE due>0 LIMIT 1").fetchone():
                _worker.release()
                return
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""SELECT DISTINCT b.ref FROM catalog_price_batches b WHERE b.due>0
                      AND NOT EXISTS(SELECT 1 FROM stores s WHERE s.id=b.store_id AND s.removed_at IS NULL
                                     AND s.owner_agent_id IS b.owner AND s.connection_version=b.version)
                      LIMIT 50""").fetchall()
            for (ref,) in changed:
                db.execute(
                    """UPDATE catalog_price_targets SET state='unverified',reason='店铺接入已变更，原操作未核实'
                           WHERE ref=? AND state IN ('queued','sending','pending','visible','quarantine')""",
                    (ref,),
                )
                db.execute("UPDATE catalog_price_batches SET due=0 WHERE ref=?", (ref,))
                _update_job(db, ref)
            batch = db.execute(
                """SELECT b.ref,b.part,b.store_id FROM catalog_price_batches b JOIN stores s
                         ON s.id=b.store_id AND s.owner_agent_id IS b.owner AND s.connection_version=b.version
                         LEFT JOIN catalog_sync c ON c.store_id=s.id
                         WHERE b.due>0 AND b.due<=? AND s.removed_at IS NULL AND s.expires>?
                         AND COALESCE(c.retry_at,0)<=? AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.id=b.job_id AND j.state='进行中')
                         AND NOT EXISTS(SELECT 1 FROM direct_listing_backoff d WHERE d.store_id=s.id AND d.bucket='prices' AND d.retry_at>?)
                         ORDER BY b.due,b.created,b.part LIMIT 1""",
                (now, now, now, now),
            ).fetchone()
            if batch:
                db.execute(
                    "UPDATE catalog_price_batches SET due=? WHERE ref=? AND part=?",
                    (now + 300, batch["ref"], batch["part"]),
                )
        if not batch:
            _worker.release()
            return

        def work():
            try:
                _check_batch(shared.store(batch["store_id"]), batch["ref"], batch["part"])
            finally:
                _worker.release()

        Thread(target=work, daemon=True, name="catalog-live-prices").start()
    except Exception:
        _worker.release()
        raise
