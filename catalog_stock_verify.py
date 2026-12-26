"""Read-only follow-up of one inventory submission. A receipt never replays a PUT."""

from threading import Lock, Thread
import secrets
import time

import catalog_cache
import shared
import wb_ops


_running = Lock()
_next_cleanup = 0
WINDOW = 20 * 60


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_stock_checks (
          receipt TEXT PRIMARY KEY,store_id TEXT NOT NULL,warehouse INTEGER NOT NULL,warehouse_name TEXT NOT NULL,
          owner INTEGER,version INTEGER NOT NULL,created INTEGER NOT NULL,due INTEGER NOT NULL,job_id INTEGER,
          store_name TEXT NOT NULL,user_id INTEGER,actor_name TEXT NOT NULL,skipped INTEGER NOT NULL,
          accepted INTEGER NOT NULL DEFAULT 0,note TEXT NOT NULL DEFAULT '',read_note TEXT NOT NULL DEFAULT '',
          finished INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS catalog_stock_due ON catalog_stock_checks(finished,due);
        CREATE INDEX IF NOT EXISTS catalog_stock_scope ON catalog_stock_checks(store_id,warehouse,version,finished);
        CREATE TABLE IF NOT EXISTS catalog_stock_targets (
          receipt TEXT NOT NULL REFERENCES catalog_stock_checks(receipt) ON DELETE CASCADE,
          cid INTEGER NOT NULL,target INTEGER NOT NULL,previous INTEGER,observed INTEGER,
          state TEXT NOT NULL DEFAULT 'pending',sent INTEGER NOT NULL,PRIMARY KEY(receipt,cid));
    """)
    if "read_note" not in {r[1] for r in db.execute("PRAGMA table_info(catalog_stock_checks)")}:
        db.execute("ALTER TABLE catalog_stock_checks ADD COLUMN read_note TEXT NOT NULL DEFAULT ''")


def _scope(db, row):
    store = db.execute("SELECT owner_agent_id,connection_version FROM stores WHERE id=? AND removed_at IS NULL",
                       (row["store_id"],)).fetchone()
    return store is not None and tuple(store)==(row["owner"],row["version"])


def _result(db, receipt):
    check = db.execute("SELECT * FROM catalog_stock_checks WHERE receipt=?",(receipt,)).fetchone()
    rows = db.execute("SELECT * FROM catalog_stock_targets WHERE receipt=? ORDER BY cid",(receipt,)).fetchall()
    waiting = [r for r in rows if r["state"]=="pending"]
    held = [r for r in rows if r["state"]=="review"]
    rejected = [r for r in rows if r["state"]=="refused"]
    ok = sum(r["state"]=="ok" for r in rows)
    sent = sum(r["sent"] for r in rows)
    if waiting:
        state = "待核实"
    elif ok and (held or rejected):
        state = "部分完成"
    elif held:
        state = "待复核"
    elif rejected:
        state = "待复核" if ok else "失败"
    else:
        state = "完成"
    detail = "仓库「{}」已核实 {} 个规格，跳过已相同 {} 个".format(check["warehouse_name"],ok,check["skipped"])
    if waiting:
        detail += "，{} 个待 WB 库存回读，后台将继续查询".format(len(waiting))
    if held:
        detail += "，{} 个需复核".format(len(held))
    if rejected:
        detail += "，WB 拒绝 {} 个".format(len(rejected))
    detail += "。"
    sample = (waiting+held+rejected)[:3]
    if sample:
        detail += wb_ops._stock_difference({r["cid"]:r["target"] for r in sample},
                                           {r["cid"]:r["observed"] for r in sample})+"。"
    if check["note"]:
        detail += check["note"]
    if check["read_note"] and (waiting or held):
        detail += " 最近回查："+check["read_note"]
    return {"warehouseId":check["warehouse"],"warehouseName":check["warehouse_name"],
            "jobState":state,"detail":detail,"stockReceipt":receipt,"updatedCount":sent,
            "confirmedCount":ok,"skippedCount":check["skipped"],"pendingCount":len(waiting),
            "failedCount":len(rejected),"reviewCount":len(held)}


def _publish(db, receipt):
    result = _result(db,receipt)
    finished = result["jobState"]!="待核实"
    db.execute("UPDATE catalog_stock_checks SET finished=? WHERE receipt=?",(int(finished),receipt))
    db.execute("""UPDATE jobs SET state=?,detail=?,finished=? WHERE id=(SELECT job_id FROM catalog_stock_checks
               WHERE receipt=?) AND state IN ('进行中','待核实','中断')""",
               (result["jobState"],result["detail"][:1800],int(time.time()) if finished else None,receipt))
    return result


def bind_job(db,receipt,jid):
    db.execute("UPDATE catalog_stock_checks SET job_id=? WHERE receipt=? AND (job_id IS NULL OR job_id=?)",
               (jid,receipt,jid))
    return _result(db,receipt)


def begin(store,wid,name,changed,current,skipped):
    import catalog_queue
    import workflow
    actor = shared.catalog_staff(store)
    receipt = secrets.token_hex(16)
    now = int(time.time())
    owner = store.get("owner_agent_id")
    version = store.get("connection_version",1)
    jid = getattr(workflow,"current_job_id",lambda:None)()
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not _scope(db,{"store_id":store["id"],"owner":owner,"version":version}):
            raise ValueError("店铺接入或归属已变化，请重新核对。")
        pending = db.execute("""SELECT i.* FROM catalog_stock_targets i JOIN catalog_stock_checks c USING(receipt)
            WHERE c.store_id=? AND c.warehouse=? AND c.version=? AND c.owner IS ? AND c.finished=0
              AND i.state='pending'""",(store["id"],wid,version,owner))
        following = set()
        for row in pending:
            cid = row["cid"]
            if cid not in changed:
                continue
            if row["target"]==changed[cid]:
                following.add(cid)
        db.execute("""INSERT INTO catalog_stock_checks
            (receipt,store_id,warehouse,warehouse_name,owner,version,created,due,job_id,store_name,user_id,actor_name,skipped)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(receipt,store["id"],wid,name,owner,version,now,now+120,
                jid,store["name"],actor[2] if actor else None,actor[3] if actor else "",skipped))
        db.executemany("INSERT INTO catalog_stock_targets(receipt,cid,target,previous,sent) VALUES(?,?,?,?,?)",
                       [(receipt,cid,qty,current.get(cid),int(cid not in following)) for cid,qty in changed.items()])
        catalog_queue.attach(db,receipt,changed)
    return receipt,{cid:qty for cid,qty in changed.items() if cid not in following}


def submitted(receipt,accepted,refused,note):
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE catalog_stock_checks SET accepted=?,note=? WHERE receipt=?",
                   (int(accepted),shared.short_error(note),receipt))
        db.executemany("UPDATE catalog_stock_targets SET state='refused' WHERE receipt=? AND cid=? AND state='pending'",
                       [(receipt,cid) for cid in refused])
        db.execute("""INSERT INTO catalog_readings (store_id,kind,item,payload,observed)
            SELECT c.store_id,'pending-zero-stock:'||c.warehouse,i.cid,'true',c.created
              FROM catalog_stock_targets i JOIN catalog_stock_checks c USING(receipt)
             WHERE i.receipt=? AND i.state='pending' AND i.sent=1 AND i.target=0 AND i.previous>0
            ON CONFLICT(store_id,kind,item) DO UPDATE SET observed=max(observed,excluded.observed)""",(receipt,))
        # A later rejected request does not invalidate a previous submission to the same warehouse.
        superseded = db.execute("""SELECT prior.receipt,prior.cid FROM catalog_stock_targets recent
            JOIN catalog_stock_checks current ON current.receipt=recent.receipt
            JOIN catalog_stock_checks old ON old.store_id=current.store_id AND old.owner IS current.owner
               AND old.version=current.version AND old.warehouse=current.warehouse AND old.finished=0
               AND old.rowid<current.rowid
            JOIN catalog_stock_targets prior ON prior.receipt=old.receipt AND prior.cid=recent.cid
            WHERE recent.receipt=? AND recent.sent=1 AND recent.state='pending' AND prior.state='pending'
              AND prior.target<>recent.target""",(receipt,)).fetchall()
        db.executemany("UPDATE catalog_stock_targets SET state='review' WHERE receipt=? AND cid=?",superseded)
        for old in {r[0] for r in superseded}:
            db.execute("UPDATE catalog_stock_checks SET note='已有更新的目标库存，已停止核对旧目标。' WHERE receipt=?",(old,))
            _publish(db,old)


def stock_cooldown(db,sid):
    row = db.execute("SELECT retry_at FROM direct_listing_backoff WHERE store_id=? AND bucket='stocks'",(sid,)).fetchone()
    return row[0] if row else 0


def limited(sid,error):
    if getattr(error,"status",0)==429:
        import direct_listing
        direct_listing._cooldown(sid,"stocks",max(1,error.retry_after or 60))


def observe(receipt, observed,error=None, *, now=None):
    now = int(time.time()) if now is None else now
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        check = db.execute("SELECT * FROM catalog_stock_checks WHERE receipt=?",(receipt,)).fetchone()
        if not _scope(db,check):
            db.execute("UPDATE catalog_stock_targets SET state='review' WHERE receipt=? AND state='pending'",(receipt,))
            db.execute("UPDATE catalog_stock_checks SET note='店铺已断开或变更接入，停止核对原任务。' WHERE receipt=?",(receipt,))
            return _publish(db,receipt)
        pending = db.execute("SELECT * FROM catalog_stock_targets WHERE receipt=? AND state='pending'",(receipt,)).fetchall()
        actor = (check["created"],check["owner"],check["user_id"],check["actor_name"],check["store_id"],check["store_name"])
        readings = {}
        for row in pending:
            cid = row["cid"]
            if cid not in observed:
                continue
            amount = observed[cid]
            confirmed = amount==row["target"]
            db.execute("UPDATE catalog_stock_targets SET observed=?,state=? WHERE receipt=? AND cid=?",
                       (amount,"ok" if confirmed else "pending",receipt,cid))
            readings[cid] = amount
            if confirmed and check["accepted"] and row["sent"] and actor[2]:
                shared.record_catalog_work(db,actor,"stock",receipt+":"+str(cid),1)
        catalog_cache.put_stock(db,check["store_id"],"stock:"+str(check["warehouse"]),readings,now)
        if now-check["created"]>=WINDOW:
            db.execute("UPDATE catalog_stock_targets SET state='review' WHERE receipt=? AND state='pending'",(receipt,))
            db.execute("UPDATE catalog_stock_checks SET note=note||' 核对窗口结束，请以 WB 实际库存为准。' WHERE receipt=?",(receipt,))
        retry = max(6,int(getattr(error,"retry_after",0) or 0),min(180,(now-check["created"])//3))
        if getattr(error,"status",0)==429:
            until = now+max(1,error.retry_after or 60)
            db.execute("""INSERT INTO direct_listing_backoff(store_id,bucket,retry_at) VALUES(?,'stocks',?)
                ON CONFLICT(store_id,bucket) DO UPDATE SET retry_at=max(retry_at,excluded.retry_at)""",(check["store_id"],until))
        due = max(now+retry, stock_cooldown(db,check["store_id"]))
        hint = shared.short_error(error) if error else ""
        if getattr(error,"status",0)==429:
            hint += "，{} 秒后回查。".format(due-now)
        db.execute("UPDATE catalog_stock_checks SET due=?,read_note=? WHERE receipt=?",(due,hint,receipt))
        return _publish(db,receipt)


_DUE = """FROM catalog_stock_checks c WHERE finished=0 AND due<=? AND NOT EXISTS(
            SELECT 1 FROM direct_listing_backoff b WHERE b.store_id=c.store_id AND b.bucket='stocks' AND b.retry_at>?)"""


def poll(now=None):
    now = int(time.time()) if now is None else now
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        checks = db.execute("SELECT * "+_DUE+" ORDER BY due LIMIT 4",(now,now)).fetchall()
        db.executemany("UPDATE catalog_stock_checks SET due=? WHERE receipt=?",[(now+120,r["receipt"]) for r in checks])
    groups = {}
    for check in checks:
        receipt = check["receipt"]
        with wb_ops._connection() as db:
            active = _scope(db,check)
            if active and stock_cooldown(db,check["store_id"])>now:
                continue
            targets = dict(db.execute("SELECT cid,target FROM catalog_stock_targets WHERE receipt=? AND state='pending'",(receipt,)))
        if not active or not targets:
            observe(receipt, {}, now=now)
            continue
        key = (check["store_id"], check["owner"], check["version"], check["warehouse"])
        groups.setdefault(key, []).append((receipt, targets))

    # Reconcile several receipts with one read, retaining the original targets
    # and attribution for each receipt. This code never resends a stock update.
    for (sid, owner, version, warehouse), group in groups.items():
        observed, error = {}, None
        ids = list(dict.fromkeys(cid for _, targets in group for cid in targets))
        try:
            with wb_ops._connection() as db:
                until = stock_cooldown(db, sid)
            if until > now:
                raise shared.WBError("WB 库存读取限流", 429, until-now)
            store = shared.store(sid)
            if (store.get("owner_agent_id"), store["connection_version"]) == (owner, version):
                for start in range(0,len(ids),1000):
                    chunk = ids[start:start+1000]
                    values = wb_ops._stock(store,warehouse,chunk,retry_rate=False)
                    observed.update({cid:values.get(cid) for cid in chunk})
        except (ValueError,OSError) as exc:
            error = exc
        for receipt, targets in group:
            observe(receipt,{cid:observed[cid] for cid in targets if cid in observed},error,now=now)


def tick():
    global _next_cleanup
    now = int(time.time())
    with wb_ops._connection() as db:
        due = db.execute("SELECT 1 "+_DUE+" LIMIT 1",(now,now)).fetchone()
        if now>=_next_cleanup:
            db.execute("DELETE FROM catalog_stock_checks WHERE finished=1 AND created<?",(now-60*86400,))
            _next_cleanup = now+3600
    if due and _running.acquire(False):
        def work():
            try:
                poll()
            finally:
                _running.release()
        Thread(target=work,name="catalog-stock-readback",daemon=True).start()
