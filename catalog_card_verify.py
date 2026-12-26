"""Confirm catalog membership from WB reads after a trash or restore request."""

import time

import catalog_cache
import wb_ops
import shared


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_card_checks(
            job_id INTEGER NOT NULL, store_id TEXT NOT NULL, version INTEGER NOT NULL,
            agent_id INTEGER, nm INTEGER NOT NULL, trash INTEGER NOT NULL, submitted REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', note TEXT NOT NULL DEFAULT '', PRIMARY KEY(job_id,nm));
        CREATE INDEX IF NOT EXISTS catalog_card_check_item ON catalog_card_checks(store_id,nm,state);
        CREATE INDEX IF NOT EXISTS catalog_card_check_age ON catalog_card_checks(submitted);
    """)


def outcome(db, jid):
    row = db.execute("""SELECT trash,COUNT(*),SUM(state='confirmed'),SUM(state='pending'),max(note)
                        FROM catalog_card_checks WHERE job_id=? GROUP BY trash""", (jid,)).fetchone()
    if not row:
        return None
    trash, total, seen, pending, note = row
    target = "回收站" if trash else "在售列表"
    detail = f"已在 WB {target}核实 {seen}/{total} 件。"
    if pending:
        detail += f"余下 {pending} 件等待后台回读。"
    unresolved = total - seen - pending
    if unresolved:
        detail += f"{unresolved} 件在核验期内未取得结果，或已有后续操作，请核对 WB 后台。"
    if pending:
        state = "待核实"
    elif unresolved:
        state = "部分完成" if seen else "待复核"
    else:
        state = "完成"
    return {"jobState": state, "detail": detail + note}


def _update_jobs(db, jobs):
    for jid in jobs:
        # Full catalog scans and targeted reads must also settle the initiating employee's receipt.
        for r in db.execute("""SELECT p.* FROM catalog_work_trash_pending p JOIN catalog_card_checks c
            ON c.store_id=p.store_id AND c.version=p.version AND c.agent_id IS p.agent_id AND c.nm=p.nm
            WHERE c.job_id=? AND p.operation=? AND c.trash=1 AND c.state='confirmed'
            AND p.basis IN ('live','absent') AND NOT EXISTS(SELECT 1 FROM catalog_work_trash_pending o
            WHERE o.store_id=p.store_id AND o.nm=p.nm AND o.operation<>p.operation)""",(jid,"job:"+str(jid))).fetchall():
            actor = tuple(r[k] for k in ("at","agent_id","user_id","actor_name","store_id","store_name"))
            shared.record_catalog_work(db,actor,"trash","move:{}:{}".format(jid,r["nm"]),1)
            db.execute("DELETE FROM catalog_work_trash_pending WHERE store_id=? AND nm=? AND operation=?",
                       (r["store_id"],r["nm"],r["operation"]))
        result = outcome(db, jid)
        db.execute("""UPDATE jobs SET state=?,detail=?,finished=? WHERE id=?
                      AND state IN ('待核实','中断')""",
                   (result["jobState"], result["detail"],
                    None if result["jobState"] == "待核实" else int(time.time()), jid))


def outstanding(store, ids, trash):
    with wb_ops._connection() as db:
        placeholders = ",".join("?" for _ in ids)
        row = db.execute(f"""SELECT job_id FROM catalog_card_checks WHERE store_id=? AND version=?
            AND agent_id IS ? AND state='pending' AND trash=? AND submitted>? AND nm IN ({placeholders})
            ORDER BY job_id DESC LIMIT 1""",
            (store["id"],store["connection_version"],store.get("owner_agent_id"),int(trash),time.time()-86400,*ids)
        ).fetchone()
    if row:
        return {"jobState":"待复核","detail":f"所选商品已有同方向操作等待 WB 回读，请查看任务 #{row[0]}。本批次尚未提交。"}


def reserve(store, ids, trash, note=""):
    import workflow
    jid = workflow.current_job_id()
    if jid is None:
        return
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.executemany("""INSERT INTO catalog_card_checks(job_id,store_id,version,agent_id,nm,trash,submitted,note)
                          VALUES(?,?,?,?,?,?,?,?)""",
                       ((jid,store["id"],store["connection_version"],store.get("owner_agent_id"),nm,int(trash),now,note)
                        for nm in ids))
    return jid


def submitted(jid, *, refused=False, note="", acknowledged=True):
    if jid is None:
        return
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if refused:
            db.execute("DELETE FROM catalog_card_checks WHERE job_id=?", (jid,))
            return
        db.execute("UPDATE catalog_card_checks SET submitted=?,note=note||? WHERE job_id=?", (time.time(),note,jid))
        if acknowledged:
            where = """state='pending' AND EXISTS(SELECT 1 FROM catalog_card_checks n WHERE n.job_id=?
                   AND n.store_id=catalog_card_checks.store_id AND n.version=catalog_card_checks.version
                   AND n.agent_id IS catalog_card_checks.agent_id AND n.nm=catalog_card_checks.nm
                   AND n.trash<>catalog_card_checks.trash AND n.job_id>catalog_card_checks.job_id)"""
            earlier = [r[0] for r in db.execute("SELECT DISTINCT job_id FROM catalog_card_checks WHERE "+where,(jid,))]
            db.execute("UPDATE catalog_card_checks SET state='superseded' WHERE "+where,(jid,))
            _update_jobs(db, earlier)


def observe(store, cards, trash, started=None):
    if not cards:
        return
    started = time.time() if started is None else started
    ids = [int(c["nmID"]) for c in cards]
    sid, version, agent = store["id"], store["connection_version"], store.get("owner_agent_id")
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM stores WHERE id=? AND connection_version=?
                             AND owner_agent_id IS ? AND removed_at IS NULL""",(sid,version,agent)).fetchone():
            return
        db.executemany("""INSERT INTO catalog_cards VALUES(?,?,?,?,?,?)
            ON CONFLICT(store_id,nm) DO UPDATE SET trash=excluded.trash,search=excluded.search,
            payload=excluded.payload,observed=excluded.observed WHERE excluded.observed>=catalog_cards.observed""",
            catalog_cache.card_rows(sid, cards, trash, started))
        where = ("store_id=? AND version=? AND agent_id IS ? AND trash=? AND state='pending' AND submitted<=? "
                 + "AND nm IN (" + ",".join("?" for _ in ids) + ")")
        args = (sid,version,agent,int(trash),started,*ids)
        jobs = [r[0] for r in db.execute("SELECT DISTINCT job_id FROM catalog_card_checks WHERE "+where,args)]
        db.execute("UPDATE catalog_card_checks SET state='confirmed' WHERE "+where,args)
        _update_jobs(db, jobs)


def publish_snapshot(db, store, started):
    where = """store_id=? AND version=? AND agent_id IS ? AND submitted<=? AND state='pending'
               AND EXISTS(SELECT 1 FROM catalog_cards c WHERE c.store_id=catalog_card_checks.store_id
                   AND c.nm=catalog_card_checks.nm AND c.trash=catalog_card_checks.trash)"""
    args = (store["id"],store["connection_version"],store.get("owner_agent_id"),started)
    jobs = [r[0] for r in db.execute("SELECT DISTINCT job_id FROM catalog_card_checks WHERE "+where,args)]
    db.execute("UPDATE catalog_card_checks SET state='confirmed' WHERE "+where,args)
    _update_jobs(db, jobs)


def cleanup():
    now = time.time()
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        where = """state='pending' AND (submitted<? OR NOT EXISTS(SELECT 1 FROM stores s
            WHERE s.id=catalog_card_checks.store_id AND s.connection_version=catalog_card_checks.version
            AND s.owner_agent_id IS catalog_card_checks.agent_id AND s.removed_at IS NULL))"""
        jobs = [r[0] for r in db.execute("SELECT DISTINCT job_id FROM catalog_card_checks WHERE "+where,(now-86400,))]
        db.execute("UPDATE catalog_card_checks SET state='unverified' WHERE "+where,(now-86400,))
        _update_jobs(db,jobs)
        db.execute("DELETE FROM catalog_card_checks WHERE submitted<? AND state<>'pending'",(now-7*86400,))
