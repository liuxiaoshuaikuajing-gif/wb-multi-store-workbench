"""Durable per-item changes. A WB upload can contain work from several people."""
from collections import Counter
from contextvars import ContextVar
from contextlib import closing
import json
import secrets
import threading
import time

import auth
import shared
import wb_ops

DEFAULTS = {"price":120, "stock":30, "create":30, "initial":15}
LABEL = {"stock":"批量调整仓库库存", "price":"批量调价"}
OPEN = "('waiting','dispatch','checking')"
VISIBLE = "('waiting','dispatch','checking','review')"
_batch = ContextVar("catalog_group", default="")
_lock = threading.Lock()
_busy = set()
_last_cleanup = 0


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_queue(
          id INTEGER PRIMARY KEY,job_id INTEGER NOT NULL,at INTEGER NOT NULL,agent_id INTEGER,user_id INTEGER NOT NULL,
          actor_name TEXT NOT NULL,actor_role TEXT NOT NULL,store_id TEXT NOT NULL,store_name TEXT NOT NULL,
          version INTEGER NOT NULL,kind TEXT NOT NULL,warehouse INTEGER NOT NULL,item INTEGER NOT NULL,nm INTEGER,
          payload TEXT NOT NULL,due INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'waiting',note TEXT NOT NULL DEFAULT '',
          batch TEXT NOT NULL DEFAULT '',ref TEXT NOT NULL DEFAULT '',credit INTEGER NOT NULL DEFAULT 0,
          priority INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS queue_due ON catalog_queue(state,priority,due);
        CREATE INDEX IF NOT EXISTS queue_key ON catalog_queue(store_id,kind,warehouse,item,state);
        CREATE INDEX IF NOT EXISTS queue_job ON catalog_queue(job_id);
        CREATE INDEX IF NOT EXISTS queue_batch ON catalog_queue(batch,item);
        CREATE INDEX IF NOT EXISTS queue_ref ON catalog_queue(ref);
        CREATE INDEX IF NOT EXISTS queue_scope ON catalog_queue(agent_id,at);
        CREATE INDEX IF NOT EXISTS queue_cards ON catalog_queue(store_id,nm,state);
        CREATE INDEX IF NOT EXISTS catalog_upload_number ON catalog_price_batches(store_id,task);
    """)
    # Linking a receipt and leaving dispatch happen in the very same transaction.
    # Rows still in dispatch at boot have never reached the network write.
    db.execute("UPDATE catalog_queue SET state='waiting',batch='' WHERE state='dispatch'")


def settings(owner):
    return {**DEFAULTS, **json.loads(shared.setting("sync_intervals","{}",agent_id=owner))}


def _publish(db, ids):
    for jid in set(ids):
        rows = db.execute("SELECT state,note FROM catalog_queue WHERE job_id=? ORDER BY id",(jid,)).fetchall()
        counts = Counter(r["state"] for r in rows)
        if not rows:
            continue
        done = counts["ok"]
        pending = counts["dispatch"] + counts["checking"]
        state = ("待同步" if counts["waiting"] else "待核实" if pending else
                 ("部分完成" if done else "待复核") if counts["review"] else
                 "完成" if done else "已撤销" if counts["cancel"] else "已跳过")
        detail = "合计 {} 项，待同步 {}，同步中 {}，WB 已核实 {}，已跳过 {}，撤销或被替换 {}，待复核 {}。".format(
            len(rows),counts["waiting"],pending,done,counts["skip"],counts["cancel"],counts["review"])
        hints = dict.fromkeys(r["note"] for r in rows if r["note"] and r["state"] not in ("ok","checking"))
        detail += " ".join(list(hints)[:3])[:500]
        db.execute("UPDATE jobs SET state=?,detail=?,finished=? WHERE id=?",
                   (state,detail,None if pending or counts["waiting"] else int(time.time()),jid))


def _inputs(kind, body):
    import wb_catalog
    if kind=="price":
        entries = body.get("items")
        clean,_ = wb_catalog.price_inputs(entries)
        if len(clean)!=len(entries):
            raise ValueError("同一商品在调价明细中重复。")
        for item in entries:
            nm = int(item["nmId"])
            data = {"nmId":nm, **{k:v for k,v in clean[nm].items() if k!="nmID"}}
            for k in ("expectedPrice","expectedMaxPrice","expectedDiscount","currency"):
                if k in item and item[k] is not None:
                    v = item[k]
                    if (k=="currency" and (not isinstance(v,str) or len(v)!=3)) or (k!="currency" and type(v) not in (float,int)):
                        raise ValueError("预览币种或价格无效。")
                    data[k] = v
            yield nm,nm,data
    else:
        targets, expected = wb_catalog.stock_inputs(body.get("updates"))
        products = body.get("products") or {}
        for cid,amount in targets.items():
            nm = products.get(str(cid)) if isinstance(products,dict) else None
            data = {"chrtId":cid,"amount":amount}
            if cid in expected:
                data["expectedAmount"] = expected[cid]
            elif amount and isinstance(body.get("baseline"),dict):
                old = body["baseline"].get(str(cid))
                if type(old) is int and old>=0:
                    data["baseline"] = old
            yield cid,wb_ops._number(nm,"商品编号") if nm else None,data


def enqueue(store, user, kind, body):
    sid,owner,version = store["id"],store.get("owner_agent_id"),store["connection_version"]
    wid = wb_ops._number(body.get("warehouseId"),"仓库编号") if kind=="stock" else 0
    items = list(_inputs(kind,body))
    now = int(time.time())
    delay = settings(owner)[kind]
    name = (user.get("displayName") or user["username"])[:100]
    immediate = False
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM stores WHERE id=? AND owner_agent_id IS ? AND connection_version=?
                            AND removed_at IS NULL""",(sid,owner,version)).fetchone():
            raise ValueError("店铺接入已变更，请刷新。")
        jid = db.execute("""INSERT INTO jobs(kind,state,detail,created,user_id,actor_name,agent_id)
            VALUES(?,'待同步','',?,?,?,?)""",(LABEL[kind],now,user["id"],name,owner)).lastrowid
        jobs = {jid}
        for item,nm,data in items:
            urgent = data.get("amount")==0
            immediate |= urgent
            prior = db.execute("""SELECT * FROM catalog_queue WHERE store_id=? AND version=? AND kind=?
                AND warehouse=? AND item=? AND state IN ('waiting','dispatch','checking') ORDER BY id DESC LIMIT 1""",
                (sid,version,kind,wid,item)).fetchone()
            due = now if urgent else now+delay
            if prior:
                old = json.loads(prior["payload"])
                if urgent and old.get("amount")==0 and prior["user_id"]!=user["id"]:
                    raise ValueError("该规格已有清零任务，原操作人及回执保持不变。")
                if not urgent and (prior["state"]!="waiting" or prior["user_id"]!=user["id"]
                        or old.get("amount")==0 or any(k.startswith("expected") for k in (*data,*old))
                        or any(k in old and k not in data for k in ("price","discount"))):
                    raise ValueError("编号 {} 已有未完成的修改，请先同步或撤销原操作。".format(item))
                if prior["state"]=="waiting":
                    jobs.add(prior["job_id"])
                    due = min(due,prior["due"])
                    db.execute("UPDATE catalog_queue SET state='cancel',note=? WHERE id=?",
                               ("被后续任务 #{} 替换".format(jid),prior["id"]))
                elif urgent and old.get("amount")==0:
                    raise ValueError("该规格已在清零，请等待回读。")
            db.execute("""INSERT INTO catalog_queue(job_id,at,agent_id,user_id,actor_name,actor_role,store_id,
                store_name,version,kind,warehouse,item,nm,payload,due,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (jid,now,owner,user["id"],name,user["role"],sid,store["name"],version,kind,wid,item,nm,
                 json.dumps(data),due,int(urgent)))
        key = (sid,version,kind,wid)
        if db.execute("""SELECT count(*) FROM catalog_queue WHERE store_id=? AND version=? AND kind=?
                       AND warehouse=? AND state='waiting' AND priority=0""",key).fetchone()[0]>=100:
            immediate = True
            db.execute("""UPDATE catalog_queue SET due=? WHERE store_id=? AND version=? AND kind=? AND warehouse=?
                         AND state='waiting' AND priority=0 AND note=''""",(now,*key))
        _publish(db,jobs)
    if immediate:
        tick()
    return {"jobId":jid,"enqueued":True,"detail":"已加入同步队列，共 {} 项。".format(len(items))}


def attach(db,ref,items):
    batch = _batch.get()
    if not batch:
        return
    for item in items:
        if not db.execute("""UPDATE catalog_queue SET state='checking',ref=?,note='' WHERE batch=? AND item=?
                             AND state='dispatch'""",(ref,batch,item)).rowcount:
            raise ValueError("商品已有清零或下架操作，原批次未发送。")


def dispatching():
    return bool(_batch.get())


def blocked_stocks(db):
    if not dispatching():
        return set()
    # Do not refill an item being withdrawn or involved in an active claim.
    return {r[0] for r in db.execute("""SELECT item FROM catalog_queue q WHERE q.batch=? AND q.nm IS NOT NULL
             AND (EXISTS(SELECT 1 FROM catalog_card_checks v WHERE v.store_id=q.store_id AND v.nm=q.nm
                   AND v.version=q.version AND v.trash=1 AND v.state='pending')
             OR EXISTS(SELECT 1 FROM catalog_cards m WHERE m.store_id=q.store_id AND m.nm=q.nm AND m.trash=1)
             OR EXISTS(SELECT 1 FROM rights_cases c WHERE c.store_id=q.store_id AND c.nm_id=q.nm)
             OR EXISTS(SELECT 1 FROM rights_items i JOIN rights_claims r ON i.store_id=r.store_id AND i.claim=r.claim
                   WHERE i.store_id=q.store_id AND i.nm=q.nm AND (i.archived_intent=1 OR r.phase<>'skipped')))""",
                   (_batch.get(),))}


def reject_item(item, note):
    if not dispatching():
        raise ValueError(note)
    with closing(shared.db()) as db, db:
        db.execute("UPDATE catalog_queue SET state='review',note=? WHERE batch=? AND item=? AND state='dispatch'",
                   (note,_batch.get(),item))


def limited(ref,delay):
    if _batch.get():
        with closing(shared.db()) as db, db:
            db.execute("""UPDATE catalog_queue SET state='waiting',batch='',ref='',due=?,note='WB 限流，等待重试'
                      WHERE ref=? AND batch=? AND state='checking'""",
                      (int(time.time())+max(1,delay or 60),ref,_batch.get()))


def stop_pending(store,nms=(),sizes=()):
    # Called under the seller inventory lock, including rights-related withdrawals.
    with closing(shared.db()) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_queue'").fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        jobs = set()
        for key,values,kind in (("nm",nms,""),("item",sizes,"AND kind='stock'")):
            for item in values:
                test = f"""store_id=? AND version=? AND {key}=? {kind} AND state IN ('waiting','dispatch')"""
                args = (store["id"],store.get("connection_version",1),item)
                jobs.update(r[0] for r in db.execute("SELECT job_id FROM catalog_queue WHERE "+test,args))
                db.execute("UPDATE catalog_queue SET state='cancel',note='下架优先，原修改已取消' WHERE "+test,args)
        _publish(db,jobs)


def _authorized(db,row):
    actor = db.execute("SELECT * FROM users WHERE id=? AND enabled=1",(row["user_id"],)).fetchone()
    if not actor or actor["created"]>row["at"] or not auth._parent_enabled(db,actor):
        return False
    user = auth._public_user(actor)
    return (user["role"]==row["actor_role"] and (user["role"]=="admin" or auth.tenant_id(user)==row["agent_id"])
            and auth.has_feature(user,"products") and auth.can_access_store(user,row["store_id"]))


def _claim(db,group,now):
    sid,version,kind,wid,priority = group
    batch = secrets.token_hex(16)
    rows = db.execute("""SELECT * FROM catalog_queue WHERE store_id=? AND version=? AND kind=? AND warehouse=?
        AND priority=? AND state='waiting' AND (due<=? OR note='') ORDER BY due,id LIMIT ?""",
        (sid,version,kind,wid,priority,now,500 if kind=="price" else 1000)).fetchall()
    ok,allowed = [],{}
    for row in rows:
        if row["user_id"] not in allowed:
            allowed[row["user_id"]] = _authorized(db,row)
        if allowed[row["user_id"]]:
            db.execute("UPDATE catalog_queue SET state='dispatch',batch=? WHERE id=?",(batch,row["id"]))
            ok.append(row)
        else:
            db.execute("UPDATE catalog_queue SET state='cancel',note='操作权限已变更' WHERE id=?",(row["id"],))
    _publish(db,[r["job_id"] for r in rows])
    return batch,ok


def _dispatch(group):
    import wb_catalog
    sid,version,kind,wid,priority = group
    now = int(time.time())
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        batch,rows = _claim(db,group,now)
    if not rows:
        return
    state,note,due = "skip","WB 已是目标值或已有相同任务",0
    token = _batch.set(batch)
    try:
        store = shared.store(sid)
        if (version!=store["connection_version"] or store.get("owner_agent_id")!=rows[0]["agent_id"]
                or store["readonly"] or store["expires"]<=now or store["sandbox"]
                or not store["scopes"] & (1<<shared.CATEGORIES["prices" if kind=="price" else "marketplace"])):
            raise ValueError("店铺接入或权限已变更，未提交。")
        items = [json.loads(r["payload"]) for r in rows]
        with shared.actor_context(None):
            if kind=="price":
                wb_catalog.batch_update_prices(store,items)
            else:
                wb_catalog.batch_update_stocks(store,wid,items)
    except Exception as exc:
        state,note = "review",shared.short_error(exc)
        if getattr(exc,"status",0)==429:
            state,due = "waiting",int(time.time())+max(1,exc.retry_after or 60)
    finally:
        _batch.reset(token)
        with closing(shared.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE catalog_queue SET state=?,note=?,due=?,batch='' WHERE batch=? AND state='dispatch'""",
                       (state,note,due,batch))
            reconcile(db)
            _publish(db,[r["job_id"] for r in rows])


def reconcile(db):
    jobs = set()
    for row in db.execute("""SELECT q.*,p.state ps,p.reason,b.task,t.state ss,t.sent,c.accepted,c.note msg,t.observed
            FROM catalog_queue q LEFT JOIN catalog_price_targets p ON q.kind='price' AND q.ref=p.ref AND q.item=p.nm
            LEFT JOIN catalog_price_batches b ON p.ref=b.ref AND p.part=b.part
            LEFT JOIN catalog_stock_targets t ON q.kind='stock' AND q.ref=t.receipt AND q.item=t.cid
            LEFT JOIN catalog_stock_checks c ON c.receipt=t.receipt WHERE q.state='checking'
            OR (q.state='review' AND q.ref<>'' AND (p.state='applied' OR t.state='ok'))""").fetchall():
        status = row["ps"] or row["ss"]
        if status in ("queued","pending","sending","visible"):
            continue
        ok = status in ("applied","ok")
        stock = row["kind"]=="stock"
        eligible = (row["sent"] and row["accepted"]) if stock else (row["task"] and row["credit"])
        state = ("ok" if eligible else "skip") if ok else "review"
        message = row["reason"] or row["msg"] or ("库存已核实" if ok else "尚未取得一致读数")
        if ok and not eligible:
            message = "已读回目标值，重复任务或写入回执不明，未重复计量"
        db.execute("UPDATE catalog_queue SET state=?,note=? WHERE id=?",(state,message,row["id"]))
        if state=="ok" and row["actor_role"]=="staff":
            snapshot = tuple(row[k] for k in ("at","agent_id","user_id","actor_name","store_id","store_name"))
            key = row["ref"] if stock else "wb-item:"+str(row["task"])
            shared.record_catalog_work(db,snapshot,row["kind"],key+":"+str(row["item"]),1)
        jobs.add(row["job_id"])
    _publish(db,jobs)


def _worker(group):
    try:
        _dispatch(group)
    except Exception as exc:
        shared.event("商品合批",shared.short_error(exc),group[0],level="error")
    finally:
        with _lock:
            _busy.discard((group[0],group[2]))


def tick():
    global _last_cleanup
    now = int(time.time())
    with _lock, closing(shared.db()) as db, db:
        if now-_last_cleanup>=3600:
            db.execute("DELETE FROM catalog_queue WHERE state NOT IN "+OPEN+" AND at<?",(now-60*86400,))
            _last_cleanup = now
        if db.execute("SELECT 1 FROM catalog_queue WHERE state IN ('checking','review') AND ref<>'' LIMIT 1").fetchone():
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            reconcile(db)
        groups = db.execute("""SELECT q.store_id,q.version,q.kind,q.warehouse,q.priority FROM catalog_queue q
            WHERE q.state='waiting' AND q.due<=:now
              AND NOT EXISTS(SELECT 1 FROM direct_listing_backoff x WHERE x.store_id=q.store_id
                  AND x.bucket=CASE q.kind WHEN 'price' THEN 'prices' ELSE 'stocks' END AND x.retry_at>:now)
              AND (q.kind='stock' OR NOT EXISTS(SELECT 1 FROM catalog_sync s WHERE s.store_id=q.store_id AND s.retry_at>:now))
            GROUP BY 1,2,3,4,5 ORDER BY q.priority DESC,min(q.due),min(q.id) LIMIT 40""",{"now":now}).fetchall()
        for group in groups:
            key = (group[0],group[2])
            if key in _busy or len(_busy)>=8:
                continue
            _busy.add(key)
            threading.Thread(target=_worker,args=(tuple(group),),daemon=True,name="wb-catalog-batch").start()


def _scope(store,user):
    where = "store_id=? AND version=? AND agent_id IS ?"
    args = [store["id"],store["connection_version"],store.get("owner_agent_id")]
    if user["role"]=="staff":
        where += " AND user_id=?"
        args.append(user["id"])
    return where,args


def status(store,user,params=None):
    params = params or {}
    where,args = _scope(store,user)
    sid = store["id"]
    owner = store.get("owner_agent_id")
    now = int(time.time())
    page = max(1,int(params.get("page",1)))
    mode = params.get("mode","")
    out = {"price":0,"stock":0,"checking":0,"review":0,"due":0,"initial":0,
           "settings":settings(owner),"serverTime":now,"items":[],"page":page,
           "canSet":user["role"]=="agent" or (owner is None and user["role"]=="admin")}
    with closing(shared.db()) as db:
        db.execute("BEGIN")
        waits = dict(db.execute("SELECT bucket,retry_at FROM direct_listing_backoff WHERE store_id=? AND retry_at>?",(sid,now)))
        retry = db.execute("SELECT retry_at FROM catalog_sync WHERE store_id=?",(sid,)).fetchone()
        limits = {"price":max(waits.get("prices",0),retry[0] if retry else 0),"stock":waits.get("stocks",0)}
        for kind,state,n,due in db.execute("SELECT kind,state,count(*),min(due) FROM catalog_queue WHERE "+
                            where+" AND state IN "+VISIBLE+" GROUP BY 1,2",args):
            if state=="waiting":
                out[kind] += n
                out["due"] = min(out["due"] or float("inf"),max(due,limits[kind]))
            else:
                out["review" if state=="review" else "checking"] += n
        listing_where = """ FROM direct_listings d JOIN listings l ON l.id=d.id WHERE l.store_id=? AND d.revision=?
                AND l.nm IS NOT NULL AND d.phase NOT IN ('done','skip','rejected','prepare')"""
        pair = (sid,store["connection_version"])
        out["initial"] = db.execute("SELECT count(*)"+listing_where,pair).fetchone()[0]
        out["total"] = sum(out[k] for k in ("price","stock","checking","review"))
        if mode=="initial":
            out["total"] = out["initial"]
            for r in db.execute("""SELECT l.id,l.vendor,l.nm,l.detail,l.stage,d.due,d.phase,d.intent""" +
                     listing_where+" ORDER BY l.updated DESC,l.id DESC LIMIT 50 OFFSET ?",(*pair,(page-1)*50)):
                data = json.loads(r["intent"])
                bucket = {"media":"media","price":"prices","stock":"stocks","read_stock":"stocks"}.get(r["phase"],"cards")
                due = max(r["due"],waits.get(bucket,0),waits.get("cards",0)) if r["due"] else 0
                out["items"].append({"id":r["id"],"vendor":r["vendor"],"nm":r["nm"],"state":r["stage"],
                    "note":r["detail"],"warehouse":data["warehouse"],"target":{"amount":data["stock"]},"due":due})
        elif mode in ("items","review","rows"):
            where += " AND state IN "+VISIBLE
            if mode=="rows":
                ids = [int(i) for i in str(params.get("ids","")).split(",")[:100] if i.isdigit()]
                if not ids:
                    return out
                where += " AND nm IN ("+",".join("?" for _ in ids)+")"
                args.extend(ids)
            if mode=="review":
                where += " AND state='review'"
                out["total"] = out["review"]
            for r in db.execute("SELECT * FROM catalog_queue WHERE "+where+
                    " ORDER BY state='review',id DESC LIMIT ? OFFSET ?",(*args,1000 if mode=="rows" else 50,(page-1)*50)):
                out["items"].append({"id":r["id"],"nm":r["nm"],"item":r["item"],"kind":r["kind"],
                    "job":r["job_id"],"name":r["actor_name"],"warehouse":r["warehouse"],"at":r["at"],
                    "state":r["state"],"target":json.loads(r["payload"]),"note":r["note"],
                    "due":max(limits[r["kind"]],r["due"]) if r["state"]=="waiting" else 0})
    return out


def command(store,user,body):
    action = body.get("action")
    owner = store.get("owner_agent_id")
    if action=="settings":
        if user["role"]!="agent" and not (user["role"]=="admin" and owner is None):
            raise PermissionError("仅本主体主账户可设置同步间隔。")
        values = {k:body.get(k) for k in DEFAULTS}
        if any(type(v) is not int or not 5<=v<=600 for v in values.values()):
            raise ValueError("同步间隔须为 5 至 600 秒的整数。")
        shared.set_setting("sync_intervals",json.dumps(values),agent_id=owner)
        return {"detail":"本主体的新操作将使用所设间隔。"}
    where,args = _scope(store,user)
    with closing(shared.db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if action=="cancel":
            row = db.execute("SELECT job_id FROM catalog_queue WHERE "+where+" AND id=? AND state='waiting'",
                             (*args,int(body.get("id",0)))).fetchone()
            if not row:
                raise ValueError("已开始同步、记录已变化或无权撤销。")
            db.execute("UPDATE catalog_queue SET state='cancel',note='已撤销' WHERE id=?",(body["id"],))
            _publish(db,[row[0]])
            return {"detail":"已撤销未发送的操作。"}
        if action=="flush":
            count = db.execute("UPDATE catalog_queue SET due=? WHERE "+where+
                 " AND state='waiting' AND note=''",(int(time.time()),*args)).rowcount
            detail = "已提前安排 {} 项，WB 限流中的操作仍按规定等待。".format(count)
        elif action=="recheck":
            # Only reopen readbacks that were attempted. Never issue a new PUT or POST.
            price = db.execute("UPDATE catalog_price_batches SET due=? WHERE due>0 AND ref IN (SELECT ref FROM catalog_queue WHERE "+
                   where+" AND state IN ('review','checking') AND kind='price')",(int(time.time()),*args)).rowcount
            stock = db.execute("""UPDATE catalog_stock_targets SET state='pending' WHERE state='review' AND sent=1 AND
                  (receipt,cid) IN (SELECT ref,item FROM catalog_queue WHERE """+where+""" AND state='review' AND kind='stock')
                  AND NOT EXISTS(SELECT 1 FROM catalog_stock_checks c JOIN catalog_stock_checks n ON c.store_id=n.store_id
                  AND c.version=n.version AND c.warehouse=n.warehouse AND n.rowid>c.rowid JOIN catalog_stock_targets t
                  ON n.receipt=t.receipt WHERE c.receipt=catalog_stock_targets.receipt AND t.cid=catalog_stock_targets.cid
                  AND t.sent=1 AND t.state<>'refused')""",args).rowcount
            db.execute("UPDATE catalog_stock_checks SET finished=0,due=? WHERE receipt IN (SELECT ref FROM catalog_queue WHERE "+
                where+""" AND kind='stock' AND state IN ('review','checking')) AND EXISTS(SELECT 1 FROM catalog_stock_targets t
                WHERE t.receipt=catalog_stock_checks.receipt AND t.state='pending')""",(int(time.time()),*args))
            detail = "已安排 {} 批调价及 {} 条异常库存重新回读。明确拒绝或无回执可查的操作请刷新后重新确认。".format(price,stock)
        else:
            raise ValueError("不支持的同步操作。")
    tick()
    return {"detail":detail}
